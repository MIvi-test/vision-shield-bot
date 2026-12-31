"""Decode within the media profile in a process without service credentials."""

import io
import json
import resource
import sys
import warnings
from pathlib import Path

from PIL import Image, ImageCms, ImageOps

SIGNATURES = {
    b"\xff\xd8\xff": "jpeg",
    b"\x89PNG\r\n\x1a\n": "png",
    b"GIF87a": "gif",
    b"GIF89a": "gif",
    b"II*\x00": "tiff",
    b"MM\x00*": "tiff",
    b"BM": "bmp",
}


class Rejected(Exception):
    pass


def detected_format(data: bytes) -> str:
    if data.startswith(b"RIFF") and data[8:12] == b"WEBP":
        return "webp"
    if data[4:12] in {b"ftypheic", b"ftypheix", b"ftypmif1"}:
        return "heic"
    return next(
        (kind for prefix, kind in SIGNATURES.items() if data.startswith(prefix)),
        "unknown",
    )


def frame_complete(data: bytes, kind: str) -> bool:
    if kind == "jpeg":
        # Phones append data such as a motion video after the final marker.
        # Pillow itself reports a truncated JPEG while decoding.
        return True
    if kind == "png":
        return data.endswith(b"\x00\x00\x00\x00IEND\xaeB\x60\x82")
    return int.from_bytes(data[4:8], "little") + 8 == len(data)


def srgb_transform(icc: bytes, mode: str) -> ImageCms.ImageCmsTransform | None:
    """Return None when the embedded profile cannot describe these pixels."""
    try:
        return ImageCms.buildTransform(
            ImageCms.ImageCmsProfile(io.BytesIO(icc)),
            ImageCms.createProfile("sRGB"),
            mode,
            "RGB",
        )
    except ImageCms.PyCMSError, OSError:
        return None


def rgb(image: Image.Image) -> Image.Image:
    if image.mode == "I;16":
        # A direct conversion clips 16-bit samples to white.
        image = image.point(lambda sample: sample / 256, "L")
    alpha = (
        image.convert("RGBA").getchannel("A")
        if ("A" in image.getbands() or "transparency" in image.info)
        else None
    )
    icc = image.info.get("icc_profile")
    if icc:
        source = (
            image if image.mode in {"RGB", "CMYK", "L", "LAB"} else image.convert("RGB")
        )
        transform = srgb_transform(icc, source.mode)
        if transform is not None:
            converted = ImageCms.applyTransform(source, transform)
            if converted is None:
                raise Rejected("CORRUPTED_IMAGE")
            image = converted
        elif source.mode in {"RGB", "L"}:
            # Without a usable profile these pixels are treated as sRGB.
            image = source.convert("RGB")
        else:
            raise Rejected("CORRUPTED_IMAGE")
    else:
        image = image.convert("RGB")
    if alpha is not None:
        background = Image.new("RGB", image.size, "white")
        background.paste(image, mask=alpha)
        image = background
    image.info.clear()
    return image


def decode(data: bytes, kind: str, profile: dict, output: Path) -> dict:
    limits = profile["input"]
    if len(data) > limits["max_file_bytes"]:
        raise Rejected("FILE_TOO_LARGE")
    if kind not in limits["formats"]:
        raise Rejected("UNSUPPORTED_FORMAT")
    if not frame_complete(data, kind):
        raise Rejected("CORRUPTED_IMAGE")
    Image.MAX_IMAGE_PIXELS = limits["max_pixels"]
    warnings.simplefilter("error", Image.DecompressionBombWarning)
    try:
        formats = [kind.upper()]
        with Image.open(io.BytesIO(data), formats=formats) as source:
            width, height = source.size
            if max(source.size) > limits["max_side_px"]:
                raise Rejected("IMAGE_TOO_LARGE")
            if min(source.size) < limits["min_side_px"]:
                raise Rejected("IMAGE_TOO_SMALL")
            if getattr(source, "n_frames", 1) != 1:
                raise Rejected("ANIMATED_IMAGE")
            source.verify()
        del source  # The WebP decoder keeps its canvas until it is released.
        with Image.open(io.BytesIO(data), formats=formats) as source:
            orientation = source.getexif().get(274)
            orientation = (
                orientation if type(orientation) is int and 1 <= orientation <= 8 else 1
            )
            # In place: a copy would push large valid files over the memory limit.
            ImageOps.exif_transpose(source, in_place=True)
            clean = rgb(source)
        edge = profile["output"]["max_side_px"]
        clean.thumbnail((edge, edge), Image.Resampling.LANCZOS)
    except Image.DecompressionBombError, Image.DecompressionBombWarning:
        raise Rejected("IMAGE_TOO_LARGE") from None
    except MemoryError:
        raise Rejected("DECODE_LIMIT_EXCEEDED") from None
    except ImageCms.PyCMSError, OSError, SyntaxError, ValueError:
        raise Rejected("CORRUPTED_IMAGE") from None
    clean.save(output, format="JPEG", quality=profile["output"]["quality"])
    return {
        "original": {
            "detected_format": kind,
            "width": width,
            "height": height,
            "frames": 1,
            "exif_orientation": orientation,
        },
        "width": clean.width,
        "height": clean.height,
    }


def main():
    profile_path, original, output = map(Path, sys.argv[1:])
    profile = json.loads(profile_path.read_text(encoding="utf-8"))
    memory = profile["decode"]["max_memory_bytes"]
    resource.setrlimit(resource.RLIMIT_AS, (memory, memory))
    with original.open("rb") as stream:
        data = stream.read(profile["input"]["max_file_bytes"] + 1)
    kind = detected_format(data)
    try:
        result = decode(data, kind, profile, output)
    except Rejected as exc:
        result = {"reason": str(exc), "detected_format": kind}
    print(json.dumps(result))


if __name__ == "__main__":
    main()

"""Synthetic coverage for the decoder's process and media profile."""

import json
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).parents[1]
PROFILE = ROOT / "packages" / "contracts" / "policies" / "media-profile-v0.json"
DECODER = ROOT / "apps" / "media-worker" / "decode.py"
Image = pytest.importorskip("PIL.Image", reason="Run with uv --group media")
ImageCms = pytest.importorskip("PIL.ImageCms", reason="Run with uv --group media")


def decode(source, output):
    result = subprocess.run(  # noqa: S603 - fixed interpreter and local decoder
        [sys.executable, str(DECODER), str(PROFILE), str(source), str(output)],
        capture_output=True,
        check=True,
        timeout=5,
    )
    return json.loads(result.stdout)


def test_orientation_and_metadata_are_removed(tmp_path):
    source, output = tmp_path / "source.bin", tmp_path / "clean.jpg"
    exif = Image.Exif()
    exif[274] = 6
    exif[270] = "Synthetic private metadata"
    Image.new("RGB", (800, 512), "red").save(source, format="JPEG", exif=exif)
    result = decode(source, output)
    assert result["original"]["exif_orientation"] == 6
    with Image.open(output) as clean:
        assert clean.size == (512, 800)
        assert clean.format == "JPEG"
        assert not clean.getexif()
        assert b"Synthetic private metadata" not in output.read_bytes()


def test_png_alpha_is_flattened_and_mime_is_not_needed(tmp_path):
    source, output = tmp_path / "source.jpg", tmp_path / "clean.jpg"
    Image.new("RGBA", (2300, 1300), (0, 0, 0, 0)).save(source, format="PNG")
    result = decode(source, output)
    assert result["original"]["detected_format"] == "png"
    with Image.open(output) as clean:
        assert clean.mode == "RGB"
        assert clean.width == 2048
        assert clean.getpixel((0, 0)) == (255, 255, 255)


@pytest.mark.parametrize(
    "case,reason",
    [
        ("foreign", "UNSUPPORTED_FORMAT"),
        ("truncated", "CORRUPTED_IMAGE"),
        ("small", "IMAGE_TOO_SMALL"),
        ("animated", "ANIMATED_IMAGE"),
        ("large_side", "IMAGE_TOO_LARGE"),
        ("large_bytes", "FILE_TOO_LARGE"),
    ],
)
def test_rejected_input_produces_no_jpeg(tmp_path, case, reason):
    source, output = tmp_path / "original", tmp_path / "clean.jpg"
    if case == "foreign":
        source.write_bytes(b"synthetic text")
    elif case == "truncated":
        source.write_bytes(b"\xff\xd8\xff")
    elif case == "small":
        Image.new("RGB", (512, 511)).save(source, format="JPEG")
    elif case == "animated":
        frames = [Image.new("RGB", (512, 512), color) for color in ("red", "blue")]
        frames[0].save(source, format="PNG", save_all=True, append_images=frames[1:])
    elif case == "large_side":
        Image.new("RGB", (8001, 512)).save(source, format="PNG")
    else:
        with source.open("wb") as stream:
            stream.truncate(10485761)
    assert decode(source, output)["reason"] == reason
    assert not output.exists()


def test_jpeg_with_trailing_data_is_accepted(tmp_path):
    source, output = tmp_path / "source.jpg", tmp_path / "clean.jpg"
    Image.new("RGB", (800, 600), "red").save(source, format="JPEG")
    source.write_bytes(source.read_bytes() + b"synthetic motion video")
    result = decode(source, output)
    assert "reason" not in result
    assert b"synthetic motion video" not in output.read_bytes()


@pytest.mark.parametrize("tail", [b"", b"synthetic motion video"])
def test_truncated_jpeg_is_rejected(tmp_path, tail):
    source, output = tmp_path / "source.jpg", tmp_path / "clean.jpg"
    thumbnail = tmp_path / "thumbnail.jpg"
    Image.new("RGB", (160, 120), "blue").save(thumbnail, format="JPEG")
    # The embedded thumbnail has its own end marker, as in real EXIF data.
    Image.effect_noise((800, 600), 60).save(
        source, format="JPEG", comment=thumbnail.read_bytes()
    )
    data = source.read_bytes()
    source.write_bytes(data[: len(data) // 2] + tail)
    assert decode(source, output)["reason"] == "CORRUPTED_IMAGE"
    assert not output.exists()


@pytest.mark.parametrize("sample,expected", [(0, 0), (20000, 78), (65535, 255)])
def test_16_bit_gray_png_keeps_brightness(tmp_path, sample, expected):
    source, output = tmp_path / "source.png", tmp_path / "clean.jpg"
    Image.new("I;16", (800, 600), sample).save(source, format="PNG")
    decode(source, output)
    with Image.open(output) as clean:
        assert clean.getpixel((0, 0)) == pytest.approx((expected,) * 3, abs=1)


def srgb_profile():
    return ImageCms.ImageCmsProfile(ImageCms.createProfile("sRGB")).tobytes()


@pytest.mark.parametrize("mode", ["RGB", "L"])
def test_unusable_icc_profile_is_ignored(tmp_path, mode):
    source, output = tmp_path / "source.jpg", tmp_path / "clean.jpg"
    # An RGB profile does not describe gray pixels, junk describes nothing.
    icc = srgb_profile() if mode == "L" else b"synthetic junk" * 20
    Image.new(mode, (800, 600), 128 if mode == "L" else (128,) * 3).save(
        source, format="JPEG", icc_profile=icc
    )
    assert "reason" not in decode(source, output)
    with Image.open(output) as clean:
        assert clean.getpixel((0, 0)) == pytest.approx((128,) * 3, abs=1)
        assert "icc_profile" not in clean.info


def test_valid_icc_profile_is_still_converted(tmp_path):
    source, output = tmp_path / "source.jpg", tmp_path / "clean.jpg"
    # Swapping the red and green colorants makes a skipped conversion visible.
    icc = srgb_profile()
    swapped = icc.replace(b"rXYZ", b"tmpX").replace(b"gXYZ", b"rXYZ")
    swapped = swapped.replace(b"tmpX", b"gXYZ")
    Image.new("RGB", (800, 600), "red").save(source, format="JPEG", icc_profile=swapped)
    decode(source, output)
    with Image.open(output) as clean:
        pixel = clean.getpixel((0, 0))
    assert isinstance(pixel, tuple)
    red, green, _ = pixel
    assert green > 200 > 60 > red


def test_cmyk_with_unusable_icc_profile_is_rejected(tmp_path):
    source, output = tmp_path / "source.jpg", tmp_path / "clean.jpg"
    Image.new("CMYK", (800, 600)).save(source, format="JPEG", icc_profile=b"junk" * 50)
    assert decode(source, output)["reason"] == "CORRUPTED_IMAGE"
    assert not output.exists()


@pytest.mark.parametrize("kind", ["JPEG", "PNG", "WEBP"])
def test_largest_allowed_image_fits_memory_limit(tmp_path, kind):
    source, output = tmp_path / "source", tmp_path / "clean.jpg"
    image = Image.linear_gradient("L").resize((5000, 5000)).convert("RGB")
    image.save(source, format=kind, **({"method": 0} if kind == "WEBP" else {}))
    assert "reason" not in decode(source, output)


def test_declared_bomb_is_rejected_before_decoding(tmp_path):
    source, output = tmp_path / "source.png", tmp_path / "clean.jpg"
    Image.new("1", (7999, 7999)).save(source, format="PNG")
    assert source.stat().st_size < 10_000
    assert decode(source, output)["reason"] == "IMAGE_TOO_LARGE"
    assert not output.exists()


def test_gps_is_removed(tmp_path):
    source, output = tmp_path / "source.jpg", tmp_path / "clean.jpg"
    exif = Image.Exif()
    exif.get_ifd(0x8825)[1] = "N"
    exif.get_ifd(0x8825)[2] = (59.0, 56.0, 1.0)
    Image.new("RGB", (800, 600)).save(source, format="JPEG", exif=exif)
    with Image.open(source) as original:
        assert original.getexif().get_ifd(0x8825)
    decode(source, output)
    with Image.open(output) as clean:
        assert not clean.getexif()

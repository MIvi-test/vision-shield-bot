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

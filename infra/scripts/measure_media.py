"""Measure the media worker on real files inside its container limits (S2-04).

prepare: create boundary images in data/media-measure (needs the media group).
run: process every file through the real worker code with a file-backed storage.
See docs/results/s2-media-worker.md for the full commands.
"""

import argparse
import hashlib
import importlib
import json
import os
import statistics
import sys
import tempfile
import threading
import time
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[2]
CGROUP = Path("/sys/fs/cgroup")
IMAGES = {".jpg", ".jpeg", ".png", ".webp"}
MIB = 1024 * 1024

# Runs as process.py: the real module and S3 client, only the network is replaced.
SHIM = """
import os, sys
sys.path.insert(0, os.environ["MEASURE_CODE"])
import process

create = process.boto3.client

class FileStorage:
    def __init__(self, *args, **kwargs):
        self.client = create(*args, **kwargs)
    def get_object(self, **_):
        path = os.environ["MEASURE_SOURCE"]
        return {"Body": open(path, "rb"), "ContentLength": os.path.getsize(path)}
    def put_object(self, *, Body, **_):
        while Body.read(65536):
            pass
    def close(self):
        self.client.close()

process.boto3.client = FileStorage
process.main()
"""


def prepare(target: Path):
    from PIL import Image, ImageCms

    target.mkdir(parents=True, exist_ok=True)
    icc = ImageCms.ImageCmsProfile(ImageCms.createProfile("sRGB")).tobytes()
    rotated = Image.Exif()
    rotated[274] = 6
    smooth = Image.merge(
        "RGB", [Image.effect_noise((625, 400), 90).resize((6250, 4000))] * 3
    )
    square = smooth.resize((5000, 5000))
    # Fine noise compresses badly and approaches the 10 MiB file limit.
    noisy = Image.merge("RGB", [Image.effect_noise((5000, 5000), 30)] * 3)
    files: dict[str, tuple[Image.Image, dict[str, Any]]] = {
        "25mp.jpg": (smooth, {"quality": 90}),
        "25mp-icc-rotated.jpg": (
            smooth,
            {"quality": 90, "icc_profile": icc, "exif": rotated},
        ),
        "25mp-progressive.jpg": (square, {"quality": 90, "progressive": True}),
        "25mp-near-10mib.jpg": (noisy, {"quality": 70}),
        "25mp-side-8000.png": (
            Image.linear_gradient("L").resize((8000, 3125)).convert("RGB"),
            {},
        ),
        "25mp-alpha-icc.png": (
            Image.linear_gradient("L").resize((5000, 5000)).convert("RGBA"),
            {"icc_profile": icc},
        ),
        "25mp.webp": (smooth, {"method": 0}),
        "25mp-alpha-icc-rotated.webp": (
            smooth.convert("RGBA"),
            {"method": 0, "icc_profile": icc, "exif": rotated},
        ),
    }
    for name, (image, options) in files.items():
        path = target / name
        image.save(path, **options)
        while path.stat().st_size > 10 * MIB:
            options["quality"] -= 5
            image.save(path, **options)
        print(f"{name}: {path.stat().st_size / MIB:.1f} МиБ")


def pairs(name: str) -> dict[str, int]:
    try:
        lines = (CGROUP / name).read_text().splitlines()
    except OSError:
        return {}
    return {key: int(value) for key, value in (line.split() for line in lines)}


def number(name: str) -> int | None:
    try:
        value = (CGROUP / name).read_text().strip()
    except OSError:
        return None
    return int(value) if value.isdigit() else None


def occupied() -> int:
    """Memory that cannot be reclaimed: process pages and files in tmpfs."""
    stat = pairs("memory.stat")
    return stat.get("anon", 0) + stat.get("shmem", 0)


class Sampler:
    def __enter__(self):
        self.peak = occupied()
        self.done = threading.Event()
        self.thread = threading.Thread(target=self.watch)
        self.thread.start()
        return self

    def watch(self):
        while not self.done.wait(0.01):
            self.peak = max(self.peak, occupied())

    def __exit__(self, *_):
        self.done.set()
        self.thread.join()


def measure(worker, path: Path, profile: dict) -> dict:
    data = path.read_bytes()
    payload = {
        "source": {
            "bucket": "quarantine",
            "key": path.name,
            "sha256": hashlib.sha256(data).hexdigest(),
            "size_bytes": len(data),
        },
        "target": {"bucket": "sanitized", "key": path.name},
        "media_profile": profile,
    }
    size = len(data)
    del data
    environment = {
        "MEASURE_CODE": str(CODE),
        "MEASURE_SOURCE": str(path),
        "MEDIA_STORAGE_ENDPOINT": "http://127.0.0.1:1",
        "MEDIA_STORAGE_PASSWORD": "synthetic",
        "PYTHONDONTWRITEBYTECODE": "1",
    }
    kills = pairs("memory.events").get("oom_kill", 0)
    start = time.monotonic()
    with Sampler() as sampler:
        result = worker.perform(payload, environment)
    return {
        "file": path.name,
        "size_mib": round(size / MIB, 2),
        "outcome": result.get("reason") or result.get("error") or "completed",
        "width": result.get("original", {}).get("width"),
        "height": result.get("original", {}).get("height"),
        "seconds": round(time.monotonic() - start, 2),
        "peak_mib": round(sampler.peak / MIB),
        "oom_kills": pairs("memory.events").get("oom_kill", 0) - kills,
    }


def summary(name: str, rows: list[dict]):
    failed = [row for row in rows if row["outcome"] != "completed"]
    seconds = sorted(row["seconds"] for row in rows)
    p95 = seconds[max(0, -(-len(seconds) * 95 // 100) - 1)]
    print(f"\n{name}: файлов {len(rows)}, отказов {len(failed)}")
    print(
        f"  время, с: медиана {statistics.median(seconds):.2f}, "
        f"p95 {p95}, максимум {seconds[-1]}"
    )
    print(f"  пик памяти, МиБ: {max(row['peak_mib'] for row in rows)}")
    for row in failed:
        print(f"  ОТКАЗ {row['file']}: {row['outcome']}")


def run(folders: list[Path], repeats: int, output: Path):
    sys.path.insert(0, str(CODE))
    worker: Any = importlib.import_module("worker")

    _, profile = worker.load_contracts()
    report = {
        "memory_max_mib": (number("memory.max") or 0) // MIB or None,
        "events_before": pairs("memory.events"),
        "idle_mib": [round(occupied() / MIB)],
        "sets": {},
    }
    if report["memory_max_mib"] is None or not pairs("memory.stat"):
        raise SystemExit("Нужен контейнер с лимитом памяти и cgroup v2")
    with tempfile.TemporaryDirectory() as shim:
        (Path(shim) / "process.py").write_text(SHIM, encoding="utf-8")
        worker.HERE = Path(shim)
        for folder in folders:
            files = sorted(p for p in folder.iterdir() if p.suffix.lower() in IMAGES)
            if not files:
                raise SystemExit(f"В {folder} нет изображений")
            rows = []
            for turn in range(repeats):
                for index, path in enumerate(files, start=1):
                    row = measure(worker, path, profile) | {"turn": turn + 1}
                    rows.append(row)
                    print(
                        f"[{turn + 1}/{repeats}] {index}/{len(files)} {row['file']}: "
                        f"{row['outcome']}, {row['seconds']} с, {row['peak_mib']} МиБ",
                        flush=True,
                    )
                report["idle_mib"].append(round(occupied() / MIB))
            report["sets"][folder.name] = rows
    report["events_after"] = pairs("memory.events")
    peak = number("memory.peak")
    report["container_peak_mib"] = peak and peak // MIB
    output.write_text(
        json.dumps(report, ensure_ascii=False, indent=1) + "\n", encoding="utf-8"
    )
    for name, rows in report["sets"].items():
        summary(name, rows)
    print(f"\nЛимит контейнера, МиБ: {report['memory_max_mib']}")
    print(f"Память в покое до и после серий, МиБ: {report['idle_mib']}")
    print(f"memory.peak с файловым кешем, МиБ: {report['container_peak_mib']}")
    print(f"memory.events: {report['events_after']}")
    print(f"Подробности: {output}")


if __name__ == "__main__":
    CODE = Path(
        os.environ.get("MEASURE_WORKER", ROOT / "apps" / "media-worker")
    ).resolve()
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("prepare")
    runner = commands.add_parser("run")
    runner.add_argument("folders", type=Path, nargs="+")
    runner.add_argument("--repeats", type=int, default=3)
    runner.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    if args.command == "prepare":
        prepare(ROOT / "data" / "media-measure")
    else:
        run(args.folders, args.repeats, args.output)

"""Run a local workload, optionally with a JSON configuration file."""

import argparse
import asyncio
import json
import sys
from pathlib import Path

import httpx
from pydantic import ValidationError

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "apps/max-emulator"))

from .client import execute  # noqa: E402
from .plan import Config  # noqa: E402


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("config", nargs="?", type=Path)
    args = parser.parse_args()
    try:
        cfg = Config()
        if args.config:
            with args.config.open("rb") as stream:
                raw = stream.read(16385)
            if len(raw) > 16384:
                parser.error("Конфигурация больше 16 КиБ")
            cfg = Config.model_validate_json(raw)
    except OSError, ValidationError:
        parser.error("Проверьте файл и параметры нагрузки")
    try:
        result = asyncio.run(execute(cfg))
    except httpx.HTTPError, OSError, TimeoutError, RuntimeError:
        parser.error("Ошибка локального стенда MAX")
    print(json.dumps(result, indent=2))
    observed = result["observed"]
    return int(
        bool(
            result["errors"]
            or result["unsent"]
            or observed["events"] != result["created"]
            or observed["deliveries"] != result["sent"]
        )
    )


raise SystemExit(main())

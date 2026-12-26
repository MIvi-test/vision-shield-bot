import argparse
import asyncio
import json
import sys
from pathlib import Path

from .engine import run
from .loader import DEFAULT_FILES, Invalid, load


def arguments(argv):
    parser = argparse.ArgumentParser(description="Сценарии локального MAX-эмулятора")
    commands = parser.add_subparsers(dest="command", required=True)
    for name in ("validate", "run", "replay"):
        sub = commands.add_parser(name)
        if name == "replay":
            sub.add_argument("report", type=Path)
        sub.add_argument("source", type=Path, help="YAML или каталог сценариев")
        sub.add_argument("--fixtures", type=Path, default=DEFAULT_FILES)
        if name != "validate":
            sub.add_argument("--output", type=Path, default=Path("tmp/scenario-runs"))
    return parser.parse_args(argv)


def main(argv=None) -> int:
    args = arguments(argv)
    try:
        previous = None
        if args.command == "replay":
            previous = json.loads(args.report.read_text(encoding="utf-8"))
            if not isinstance(previous, dict) or args.source.is_dir():
                raise Invalid("Для replay нужны JSON-отчёт и один YAML")
        sources = [args.source]
        if args.source.is_dir():
            sources = sorted(
                p for p in args.source.iterdir() if p.suffix in {".yaml", ".yml"}
            )
        if not sources:
            raise Invalid("В каталоге нет YAML")
        code = 0
        for path in sources:
            plan = load(path, args.fixtures)
            if args.command == "validate":
                print(f"{plan.scenario['id']} OK")
                continue
            args.output.mkdir(parents=True, exist_ok=True)
            result = asyncio.run(run(plan, previous))
            target = args.output / f"{result['id']}-{result['run_id']}.json"
            target.write_text(
                json.dumps(result, ensure_ascii=False, indent=2) + "\n",
                encoding="utf-8",
            )
            status = "FAIL" if result["exit_code"] else "PASS"
            print(f"{status} {result['id']} {result.get('error', '')} {target}")
            code = code or result["exit_code"]
        return code
    except Invalid as exc:
        print(exc, file=sys.stderr)
        return 2
    except (ValueError, OSError) as exc:
        print(type(exc).__name__, file=sys.stderr)
        return 3 if isinstance(exc, OSError) else 2

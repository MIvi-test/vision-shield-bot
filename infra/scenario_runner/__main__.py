"""Run from the repository root with python -m infra.scenario_runner."""

import sys
from pathlib import Path

# The emulator is an application directory, not an installed package.
sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "apps/max-emulator"))

from .cli import main  # noqa: E402

raise SystemExit(main())

"""Prepare the local mock .env without evaluating shell code or rotating secrets."""

import os
import re
import secrets
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
ASSIGNMENT = re.compile(r"^(?:export\s+)?([A-Za-z_]\w*)\s*=\s*(.*)$")
LOCAL_SECRETS = {
    "POSTGRES_PASSWORD",
    "POSTGRES_GC_PASSWORD",
    "RABBITMQ_PASSWORD",
    "REDIS_PASSWORD",
    "MAX_EMULATOR_TOKEN",
    "MAX_EMULATOR_MANAGEMENT_TOKEN",
    "LOCAL_PANEL_PASSWORD",
}


def generated(key: str) -> bool:
    return key in LOCAL_SECRETS or (
        key.startswith(("RABBITMQ_PIPELINE_", "MINIO_")) and key.endswith("_PASSWORD")
    )


def assignments(lines: list[str]) -> dict[str, tuple[int, str]]:
    result = {}
    for index, line in enumerate(lines):
        match = ASSIGNMENT.fullmatch(line.strip())
        if not match:
            continue
        key, value = match.groups()
        if key in result:
            raise ValueError(f"Повтор переменной {key} в файле окружения")
        result[key] = (index, value)
    return result


def setup_env(root: Path = ROOT) -> None:
    target = root / ".env"
    if target.is_symlink():
        raise ValueError("Ожидался обычный файл .env")
    template = (root / ".env.example").read_text(encoding="utf-8")
    initial = target.read_text(encoding="utf-8") if target.exists() else ""
    lines = (initial or template).splitlines()
    current = assignments(lines)
    for key, (_, default) in assignments(template.splitlines()).items():
        if key not in current:
            current[key] = (len(lines), default)
            lines.append(f"{key}={default}")
        index, value = current[key]
        if generated(key) and re.fullmatch(r"""(?:''|"")?\s*(#.*)?""", value):
            comment = value[value.index("#") :] if "#" in value else ""
            lines[index] = f"{key}={secrets.token_hex(24)}" + (
                " " + comment if comment else ""
            )

    output = "\n".join(lines) + "\n"
    if output == initial:
        target.chmod(0o600)
        return
    # Readers see either the entire old file or the entire new file.
    with tempfile.NamedTemporaryFile(
        mode="w", dir=root, prefix=".env.", encoding="utf-8", delete=False
    ) as temp:
        path = Path(temp.name)
        try:
            temp.write(output)
            temp.close()
            os.replace(path, target)
        finally:
            path.unlink(missing_ok=True)


if __name__ == "__main__":
    try:
        setup_env()
    except (OSError, ValueError) as exc:
        sys.exit(str(exc))
    print("Локальный .env готов. Заполненные значения сохранены.")

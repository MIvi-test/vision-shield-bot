"""Validate the entire plan and freeze its inputs before starting a server."""

import hashlib
import json
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Annotated, Literal

import yaml
from emulator_fault_models import Rule
from emulator_fault_store import Loader
from emulator_fixtures import MAX_FILES, MAX_TOTAL_BYTES
from emulator_uploads import MAX_FILE_BYTES
from jsonschema import Draft202012Validator
from pydantic import BaseModel, ConfigDict, Field, ValidationError
from yaml.events import AliasEvent, CollectionEndEvent, CollectionStartEvent

ROOT = Path(__file__).resolve().parents[2]
SCHEMA = ROOT / "tests/scenarios/max/scenario.v1.schema.json"
DEFAULT_FILES = ROOT / "apps/max-emulator/assets"
MAX_YAML = 256 * 1024
MAX_PARALLEL = 8
Ref = Annotated[str, Field(pattern=r"^[a-z][a-z0-9_]{0,63}$")]


class Invalid(ValueError):
    """Invalid input. Messages never include values supplied by the scenario."""


@dataclass
class Plan:
    scenario: dict
    files: dict[str, bytes]
    snapshot: dict


class Params(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)


class Text(Params):
    text: str = Field(min_length=1, max_length=4000)
    ref: Ref | None = None


class Incoming(Params):
    fixture: str
    ref: Ref | None = None


class Reference(Params):
    ref: Ref


class Upload(Reference):
    fixture: str


class Publish(Reference):
    post: Ref | None = None
    expected_error: (
        Literal["timeout"] | Annotated[int, Field(ge=400, le=599)] | None
    ) = None
    request_timeout_ms: int = Field(default=1000, ge=1, le=60000)
    expect_post: bool | None = None


class Observe(Params):
    observation: str


ACTIONS = {
    "send_text": Text,
    "send_photo": Incoming,
    "replay_event": Reference,
    "upload_photo": Upload,
    "publish_photo": Publish,
    "delete_post": Reference,
    "read_history": Params,
    "install_fault": Rule,
    "observe": Observe,
}
STATE_KEYS = {
    "users",
    "channels",
    "messages",
    "marker",
    "uploads",
    "files",
    "events",
    "pending_deliveries",
    "active_faults",
}


def check_observation(key: str, refs: dict[str, str]) -> None:
    parts = key.split(".")
    if key == "channel.posts_count" or key in {
        f"state.{field}" for field in STATE_KEYS
    }:
        return
    if len(parts) == 3:
        group, ref, attr = parts
        if (
            group == "faults"
            and refs.get(ref) == "fault"
            and attr in {"matched", "triggered"}
        ):
            return
        if group == "events" and refs.get(ref) == "event" and attr == "deliveries":
            return
    raise Invalid("Неизвестное наблюдение или ссылка")


def check_predicate(predicate: dict, refs: dict[str, str]) -> None:
    check_observation(predicate["observation"], refs)
    if type(predicate["value"]) is not int:
        raise Invalid("Для счётчика требуется целое число")


def check_action(step: dict, refs: dict[str, str], names: set[str]) -> dict[str, str]:
    action = step["action"]
    if action not in ACTIONS:
        raise Invalid("Действие недоступно для target=emulator")
    try:
        args = ACTIONS[action].model_validate(step.get("params", {}))
    except ValidationError as exc:
        fields = ".".join(map(str, exc.errors()[0]["loc"]))
        raise Invalid(f"Некорректные параметры {action} ({fields})") from None
    if isinstance(args, (Upload, Incoming)) and args.fixture not in names:
        raise Invalid("Файл не объявлен в setup.fixtures")
    if isinstance(args, Observe):
        check_observation(args.observation, refs)
    if isinstance(args, Rule):
        if not re.fullmatch("[a-z][a-z0-9_]*", args.id):
            raise Invalid("ID правила должен подходить для ключа наблюдения")
        return {args.id: "fault"}
    if isinstance(args, (Text, Incoming)):
        return {args.ref: "event"} if args.ref else {}
    if isinstance(args, Upload):
        return {args.ref: "upload"}
    if isinstance(args, Reference):
        kind = {
            "replay_event": "event",
            "publish_photo": "upload",
            "delete_post": "post",
        }[action]
        if refs.get(args.ref) != kind:
            raise Invalid(f"Для {action} нужна ранее созданная ссылка {kind}")
    if isinstance(args, Publish):
        if (args.expected_error is None) != (args.expect_post is None):
            raise Invalid("expected_error и expect_post задаются вместе")
        if args.expected_error is not None and args.post:
            raise Invalid("После ошибки нет подтверждённого ID поста")
        if args.expected_error is None and "request_timeout_ms" in step["params"]:
            raise Invalid("request_timeout_ms задаётся для проверки ошибки")
        return {args.post: "post"} if args.post else {}
    return {}


def leaves(steps: list):
    for step in steps:
        if "parallel" in step:
            yield from leaves(step["parallel"])
        else:
            yield step


def check_group(group: list, refs: dict[str, str], names: set[str]) -> dict[str, str]:
    # All leaves in a parallel group see the same pre-group references.
    if len(group) > MAX_PARALLEL:
        raise Invalid(f"В parallel допускается до {MAX_PARALLEL} действий")
    actions = {s.get("action") for s in group}
    if "read_history" in actions and actions & {"publish_photo", "delete_post"}:
        raise Invalid("Проверяйте историю SDK после завершения параллельных изменений")
    added = {}
    for step in group:
        if "action" not in step:
            check_predicate(step.get("wait_for") or step["finish_if"], refs)
            continue
        created = check_action(step, refs, names)
        if created.keys() & (refs.keys() | added.keys()):
            raise Invalid("Повторное имя ссылки")
        added.update(created)
    return added


def validate(scenario: dict) -> None:
    validator = Draft202012Validator(json.loads(SCHEMA.read_text(encoding="utf-8")))
    error = next(iter(validator.iter_errors(scenario)), None)
    if error:
        raise Invalid(f"Нарушена схема v1 ({error.json_path}, {error.validator})")
    setup = scenario["setup"]
    if scenario["target"] != "emulator" or "profile" in setup:
        raise Invalid("Профиль Compose требует адаптера S2-10")
    # JSON Schema also considers floats like 1.0 to be integers.
    if any(type(setup[field]) is not int for field in ("channel_id", "user_id")):
        raise Invalid("Для ID требуется целое число")
    if not (1001 < setup["user_id"] < 2**63 and -(2**63) <= setup["channel_id"] < 0):
        raise Invalid("ID вне диапазона MAX")
    names = set(setup["fixtures"])
    if len(names) > MAX_FILES or any(
        len(n) > 255 or not re.fullmatch(r"[a-z0-9][a-z0-9_-]*\.[a-z0-9]+", n)
        for n in names
    ):
        raise Invalid("Недопустимый каталог фикстур")
    # A single Management API history response contains at most 100 messages.
    if sum(s.get("action") == "publish_photo" for s in leaves(scenario["steps"])) > 100:
        raise Invalid("Не более 100 публикаций в сценарии")
    refs = {}
    final_refs = None
    for i, step in enumerate(scenario["steps"], 1):
        try:
            group = list(leaves([step]))
            if final_refs is None and any("finish_if" in s for s in group):
                final_refs = refs.copy()
            refs.update(check_group(group, refs, names))
        except Invalid as exc:
            raise Invalid(f"Шаг {i}. {exc}") from None
    for predicate in scenario["assertions"]:
        check_predicate(predicate, refs if final_refs is None else final_refs)


def parse_yaml(raw: bytes) -> dict:
    if len(raw) > MAX_YAML:
        raise Invalid("Превышен размер YAML")
    depth = 0
    try:
        for event in yaml.parse(raw, Loader=Loader):
            if (
                isinstance(event, AliasEvent)
                or getattr(event, "anchor", None)
                or getattr(event, "tag", None)
            ):
                raise Invalid("Ссылки, якоря и теги YAML запрещены")
            if isinstance(event, CollectionStartEvent):
                depth += 1
                if depth > 16:
                    raise Invalid("Превышена глубина YAML")
            elif isinstance(event, CollectionEndEvent):
                depth -= 1
        data = yaml.load(raw, Loader=Loader)  # noqa: S506 - bounded SafeLoader with duplicate key checks
        json.dumps(data, allow_nan=False, ensure_ascii=False).encode()
    except Invalid:
        raise
    except yaml.YAMLError, ValueError, TypeError, OverflowError:
        raise Invalid("Некорректный YAML или повторяющийся ключ") from None
    validate(data)
    return data


def load(path: Path, fixtures: Path = DEFAULT_FILES) -> Plan:
    with path.open("rb") as stream:
        raw = stream.read(MAX_YAML + 1)
    scenario = parse_yaml(raw)
    files = {}
    remaining = MAX_TOTAL_BYTES
    for name in scenario["setup"]["fixtures"]:
        file = fixtures / name
        if file.is_symlink() or not file.is_file():
            raise Invalid(f"Фикстура отсутствует или недоступна ({name})")
        limit = min(MAX_FILE_BYTES, remaining)
        with file.open("rb") as stream:
            content = stream.read(limit + 1)
        if len(content) > limit:
            raise Invalid("Превышен лимит размера фикстур")
        remaining -= len(content)
        files[name] = content
    return Plan(
        scenario,
        files,
        {
            "scenario_sha256": hashlib.sha256(raw).hexdigest(),
            "fixtures": {k: hashlib.sha256(v).hexdigest() for k, v in files.items()},
        },
    )

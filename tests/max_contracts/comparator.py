"""Check the wire contract independently of the SDK and its coercions."""

import re
from typing import NoReturn

from max_contracts.bindings import Bindings
from max_contracts.registry import Contract
from max_contracts.sources import RecordedSource, Source

URLS = {
    "avatar": r"/avatar\.png",
    "channel": r"/chats/-[1-9][0-9]*",
    "media": r"/(?:fixture-media|uploaded-media)/[A-Za-z0-9_-]+",
    "upload": r"/uploadImage\?r=[A-Za-z0-9_-]+",
}


def valid(kind: str, value, origin: str) -> bool:
    if kind == "timestamp":
        return 10**12 <= value < 10**13
    if kind == "counter":
        return 0 <= value < 2**63
    if kind == "nonempty":
        return bool(value.strip())
    if kind == "locale":
        return bool(re.fullmatch("[a-z]{2}", value))
    return bool(re.fullmatch(re.escape(origin) + URLS[kind], value))


def compare(
    case: Contract,
    source: Source,
    ids: Bindings,
    origin: str,
    *,
    reference: Source = RecordedSource(),
    allow_optional: bool = False,
) -> None:
    expected, actual = reference.read(case), source.read(case)

    def fail(path: str, reason: str) -> NoReturn:
        # Never include bodies, identifiers, dynamic keys, URLs or tokens.
        raise AssertionError(
            f"{case.operation} ({case.fixture}) {path or '/'}: {reason}"
        )

    path_pattern = expected.path.replace("{chat_id}", "-[0-9]+")
    if actual.method != expected.method or not re.fullmatch(path_pattern, actual.path):
        fail("", f"expected {expected.method} {expected.path}, got another route")
    if actual.status != expected.status:
        fail("", f"expected HTTP {expected.status}, got {actual.status}")

    def visit(want, got, path: str, rule: str) -> None:
        if type(want) is not type(got):
            fail(path, f"expected {type(want).__name__}, got {type(got).__name__}")
        domain = case.bindings.get(rule)
        if isinstance(want, dict):
            if domain in ("upload_keys", "user_keys"):
                # S1-04 has exactly one participant / one uploaded image.
                if len(want) != 1 or len(got) != 1:
                    fail(path, f"expected one numeric key, got {len(got)}")
                left, right = next(iter(want)), next(iter(got))
                if not re.fullmatch("[1-9][0-9]{0,18}", right) or not ids.bind(
                    domain.removesuffix("_keys"), int(left), int(right)
                ):
                    fail(path, "expected a consistent numeric key, got an invalid key")
                visit(want[left], got[right], path + "/*", rule + "/*")
                return
            if got.keys() - want.keys():
                fail(path, "expected recorded fields, got an extra field")
            for key, child in want.items():
                target = f"{rule}/{key}"
                if key not in got:
                    if allow_optional and target in case.optional_fields:
                        continue
                    fail(f"{path}/{key}", "expected field, got absence")
                visit(child, got[key], f"{path}/{key}", target)
        elif isinstance(want, list):
            if len(want) != len(got):
                fail(path, f"expected {len(want)} elements, got {len(got)}")
            for i, (left, right) in enumerate(zip(want, got, strict=True)):
                visit(left, right, f"{path}/{i}", rule + "/*")
        elif domain:
            if not ids.bind(domain, want, got):
                fail(path, f"expected consistent {domain} ID, got conflicting ID")
        elif kind := case.dynamic_fields.get(rule):
            if not valid(kind, got, origin):
                fail(path, f"expected {kind}, got invalid value")
        elif got != want:
            fail(path, "expected recorded value, got a different value")

    visit(expected.body, actual.body, "", "")

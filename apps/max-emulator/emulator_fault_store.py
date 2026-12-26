"""Bounded local YAML configuration. No client-controlled filesystem paths."""

import os
from pathlib import Path
from tempfile import NamedTemporaryFile
from typing import Any

import yaml
from emulator_fault_models import Profile
from emulator_models import MaxError
from yaml.events import AliasEvent, CollectionEndEvent, CollectionStartEvent
from yaml.nodes import MappingNode

MAX_BYTES = 256 * 1024


class Loader(yaml.SafeLoader):
    def construct_mapping(
        self, node: MappingNode, deep: bool = False
    ) -> dict[str, Any]:
        mapping = super().construct_mapping(node, deep=deep)
        if len(node.value) != len(mapping) or any(
            not isinstance(key, str) for key in mapping
        ):
            raise ValueError("Invalid mapping keys")
        return mapping


def load_profile(path: Path) -> Profile:
    try:
        with path.open("rb") as source:
            raw = source.read(MAX_BYTES + 1)
        if len(raw) > MAX_BYTES:
            raise ValueError("Profile too large")
        depth = 0
        for event in yaml.parse(raw, Loader=Loader):
            if (
                isinstance(event, AliasEvent)
                or getattr(event, "anchor", None)
                or getattr(event, "tag", None)
            ):
                raise ValueError("Unsupported YAML features")
            if isinstance(event, CollectionStartEvent):
                depth += 1
                if depth > 12:
                    raise ValueError("Profile nesting too deep")
            elif isinstance(event, CollectionEndEvent):
                depth -= 1
        # Loader extends SafeLoader to reject duplicate keys.
        return Profile.model_validate(yaml.load(raw, Loader=Loader))  # noqa: S506
    except yaml.YAMLError, ValueError, TypeError, OverflowError, OSError:
        raise MaxError(422, "profile.invalid", "Cannot read server profile") from None


def encode_profile(profile: Profile) -> bytes:
    raw = yaml.safe_dump(
        profile.model_dump(mode="json", exclude_none=True), sort_keys=False
    ).encode()
    if len(raw) > MAX_BYTES:
        raise MaxError(422, "profile.size", "Profile exceeds size limit")
    return raw


def save_profile(path: Path, profile: Profile) -> None:
    raw = encode_profile(profile)
    try:
        with NamedTemporaryFile(dir=path.parent, delete_on_close=False) as target:
            target.write(raw)
            target.flush()
            os.fsync(target.fileno())
            target.close()
            os.replace(target.name, path)
    except OSError:
        raise MaxError(503, "profile.write", "Cannot save server profile") from None

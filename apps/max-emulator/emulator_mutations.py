"""Opt-in synthetic changes to a copy of a successful JSON response."""

import json
import re
from functools import cached_property
from typing import Literal, Self

from fastapi import Response
from fastapi.responses import JSONResponse
from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    JsonValue,
    SerializerFunctionWrapHandler,
    model_serializer,
    model_validator,
)


class Mutation(BaseModel):
    model_config = ConfigDict(
        extra="forbid", strict=True, frozen=True, allow_inf_nan=False
    )
    type: Literal["mutate_response"]
    op: Literal["add", "remove", "replace", "corrupt_json"]
    path: str | None = Field(None, max_length=512)
    value: JsonValue = None

    @model_serializer(mode="wrap")
    def serialize(self, handler: SerializerFunctionWrapHandler) -> dict:
        # The YAML writer excludes None globally. JSON null is a real edit.
        fields = handler(self)
        if self.op in ("add", "replace") and self.value is None:
            fields["value"] = None
        return fields

    @cached_property
    def parts(self) -> tuple[str, ...]:
        if not self.path:
            return ()
        return tuple(
            part.replace("~1", "/").replace("~0", "~")
            for part in self.path.split("/")[1:]
        )

    @model_validator(mode="after")
    def validate_edit(self) -> Self:
        if self.op == "corrupt_json":
            if self.path is not None or self.value is not None:
                raise ValueError("corrupt_json takes no path or value")
            return self
        if (
            not self.path
            or not self.path.startswith("/")
            or re.search(r"~(?![01])", self.path)
        ):
            raise ValueError("Expected a non-root JSON Pointer")
        if len(self.parts) > 16:
            raise ValueError("Pointer is too deep")
        if self.op == "remove" and self.value is not None:
            raise ValueError("remove takes no value")
        if self.op in ("add", "replace") and "value" not in self.model_fields_set:
            raise ValueError("An explicit value is required")

        # A saved YAML profile has a depth limit of 12, including the rule.
        def check(value: JsonValue, depth: int) -> None:
            if isinstance(value, (list, dict)):
                if depth >= 8:
                    raise ValueError("Mutation value is too deep")
                for child in value.values() if isinstance(value, dict) else value:
                    check(child, depth + 1)

        check(self.value, 0)
        return self

    def target(self, data: object) -> tuple[dict | list, str | int] | None:
        """Resolve without side effects so misses don't consume a rule's quota."""
        for i, part in enumerate(self.parts):
            last = i == len(self.parts) - 1
            if isinstance(data, dict):
                if last and self.op == "add":
                    return None if part in data else (data, part)
                if part not in data:
                    return None
                if last:
                    return data, part
                data = data[part]
            elif isinstance(data, list):
                insert = last and self.op == "add"
                if insert and part == "-":
                    return data, len(data)
                if not re.fullmatch(r"0|[1-9][0-9]*", part):
                    return None
                index = int(part)
                if index > len(data) or (index == len(data) and not insert):
                    return None
                if last:
                    return data, index
                data = data[index]
            else:
                return None
        return None

    def applies(self, result: object) -> bool:
        return isinstance(result, dict) and (
            self.op == "corrupt_json" or self.target(result) is not None
        )

    def response(self, result: object) -> Response:
        raw = bytes(JSONResponse(result).body)
        if self.op == "corrupt_json":
            return Response(raw[:-1], media_type="application/json")
        # A replay can place the same object at two indices. deepcopy would
        # retain its alias and mutate both deliveries through a single pointer.
        data = json.loads(raw)
        target = self.target(data)
        if target is None:
            raise ValueError("Mutation target vanished")
        parent, key = target
        if isinstance(parent, list):
            if not isinstance(key, int):
                raise ValueError("Invalid array index")
            if self.op == "add":
                parent.insert(key, self.value)
            elif self.op == "remove":
                del parent[key]
            else:
                parent[key] = self.value
        elif self.op == "remove":
            del parent[key]
        else:
            parent[key] = self.value
        return JSONResponse(data)

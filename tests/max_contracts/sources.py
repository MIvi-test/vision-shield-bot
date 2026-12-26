"""Inputs for the same comparator. No recorded body is fed to the emulator."""

import json
from dataclasses import dataclass
from pathlib import Path
from typing import Protocol

import httpx

from max_contracts.registry import RECORDED_SDK, Contract

FIXTURES = Path(__file__).resolve().parents[2] / "packages/contracts/max/fixtures"


@dataclass(frozen=True)
class Sample:
    method: str
    path: str
    status: int
    body: dict


class Source(Protocol):
    def read(self, case: Contract) -> Sample: ...


@dataclass(frozen=True)
class RecordedSource:
    directory: Path = FIXTURES

    def read(self, case: Contract) -> Sample:
        data = json.loads((self.directory / f"{case.fixture}.json").read_text())
        if (
            data["provenance"]["sdk"] != RECORDED_SDK
            or not data["provenance"]["anonymized"]
        ):
            raise ValueError(f"{case.fixture}: invalid recording metadata")
        request = data["request"]
        return Sample(request["method"], request["path"], data["status"], data["body"])


@dataclass(frozen=True)
class EmulatorSource:
    response: httpx.Response

    def read(self, case: Contract) -> Sample:
        request = self.response.request
        try:
            body = self.response.json()
        except ValueError, UnicodeError:
            raise AssertionError(
                f"{case.fixture} /: expected JSON, got malformed body"
            ) from None
        return Sample(request.method, request.url.path, self.response.status_code, body)

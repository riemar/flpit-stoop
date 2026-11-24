"""Scenarios are data (TOML, stdlib-readable): a request, client actions and what to observe."""
from __future__ import annotations

import json
import tomllib
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

SCENARIOS = Path(__file__).resolve().parent.parent / "scenarios"


@dataclass(frozen=True)
class Scenario:
    id: str
    method: str
    path: str
    body: bytes
    chunk: int | None
    pace: tuple[int, float] | None  # (bytes per piece, seconds between pieces): a slow client
    observe: tuple[str, ...]
    references: tuple[str, ...]
    expect: dict[str, Any] = field(default_factory=dict)  # RFC-level expectations (see rfc.py)
    regression: str | None = None

    @property
    def headers(self) -> dict[str, str]:
        headers = {"x-scenario": self.id}
        if self.body:
            headers["Content-Type"] = "application/json"
        return headers


def json_body_of_size(size: int) -> bytes:
    """A JSON object of exactly ``size`` bytes: ``{"d":"xxx..."}``."""
    overhead = len(b'{"d":""}')
    if size < overhead:
        raise ValueError(f"a JSON body needs at least {overhead} bytes")
    return json.dumps({"d": "x" * (size - overhead)}, separators=(",", ":")).encode()


def load(name: str = "*.toml") -> list[Scenario]:
    scenarios = []
    for file in sorted(SCENARIOS.glob(name)):
        for raw in tomllib.loads(file.read_text())["scenario"]:
            request = raw["request"]
            size = request.get("json_size")
            pace = request.get("pace")
            scenarios.append(Scenario(
                id=raw["id"], method=request["method"], path=request["path"],
                body=json_body_of_size(size) if size is not None else b"", chunk=request.get("chunk"),
                pace=(pace["piece"], float(pace["every"])) if pace else None,
                observe=tuple(raw["observe"]), references=tuple(raw.get("references", ("rfc", "aspnet"))),
                expect=raw.get("expect", {}), regression=raw.get("regression"),
            ))
    return scenarios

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
    observe: tuple[str, ...]
    references: tuple[str, ...]
    expect: dict[str, Any] = field(default_factory=dict)  # RFC-level expectations (see rfc.py)
    regression: str | None = None

    @property
    def headers(self) -> dict[str, str]:
        return {"Content-Type": "application/json", "x-scenario": self.id}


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
            scenarios.append(Scenario(
                id=raw["id"], method=request["method"], path=request["path"],
                body=json_body_of_size(request["json_size"]), chunk=request.get("chunk"),
                observe=tuple(raw["observe"]), references=tuple(raw.get("references", ("rfc", "aspnet"))),
                expect=raw.get("expect", {}), regression=raw.get("regression"),
            ))
    return scenarios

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
    content_type: str | None = "application/json"  # sent with a body; None sends no Content-Type at all

    @property
    def headers(self) -> dict[str, str]:
        headers = {"x-scenario": self.id}
        if self.body and self.content_type is not None:
            headers["Content-Type"] = self.content_type
        return headers


def json_body_of_size(size: int) -> bytes:
    """A JSON object of exactly ``size`` bytes: ``{"d":"xxx..."}``."""
    overhead = len(b'{"d":""}')
    if size < overhead:
        raise ValueError(f"a JSON body needs at least {overhead} bytes")
    return json.dumps({"d": "x" * (size - overhead)}, separators=(",", ":")).encode()


def urlencoded_body(fields: int, value_size: int = 1) -> bytes:
    """``f0=x&f1=x&...``: ``fields`` fields, each value ``value_size`` bytes."""
    value = "x" * value_size
    return "&".join(f"f{i}={value}" for i in range(fields)).encode()


def _body(request: dict[str, Any]) -> bytes:
    if "json_size" in request:
        return json_body_of_size(request["json_size"])
    if "form_fields" in request:
        return urlencoded_body(request["form_fields"], request.get("form_value_size", 1))
    return request.get("text", "").encode()


def _content_type(request: dict[str, Any]) -> str | None:
    if "content_type" in request:
        return request["content_type"] or None  # "" in TOML: send no Content-Type
    return "application/x-www-form-urlencoded" if "form_fields" in request else "application/json"


def load(name: str = "*.toml") -> list[Scenario]:
    scenarios = []
    for file in sorted(SCENARIOS.glob(name)):
        for raw in tomllib.loads(file.read_text())["scenario"]:
            request = raw["request"]
            pace = request.get("pace")
            scenarios.append(Scenario(
                id=raw["id"], method=request["method"], path=request["path"],
                body=_body(request), chunk=request.get("chunk"), content_type=_content_type(request),
                pace=(pace["piece"], float(pace["every"])) if pace else None,
                observe=tuple(raw["observe"]), references=tuple(raw.get("references", ("rfc", "aspnet"))),
                expect=raw.get("expect", {}), regression=raw.get("regression"),
            ))
    return scenarios

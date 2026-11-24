"""Turn an observation into the comparable facts a scenario asks for (documented header allowlist)."""
from __future__ import annotations

import json
from typing import Any

from .observe import Observation

#: Headers that may be compared. Everything else (date, server, ...) never is.
HEADER_ALLOWLIST = frozenset({"content-type", "connection", "allow", "location", "cache-control"})


def fact(observation: Observation, key: str) -> Any:
    """One observed fact: ``status``, ``closed``, ``header:<name>``, ``json:<field>``, ``jsonkeys:<field>`` (the
    sorted keys of a JSON object field, e.g. which parameters have validation errors), ``invoked`` (set later)."""
    if key == "status":
        return observation.status
    if key == "closed":
        return observation.closed_after
    if key.startswith("header:"):
        name = key[7:]
        if name not in HEADER_ALLOWLIST:
            raise ValueError(f"header {name!r} is not in the comparison allowlist")
        value = observation.headers.get(name)
        if value is None:
            return None
        if name == "content-type":
            return value.split(";")[0].strip().lower()  # media type; parameters (charset) are not compared
        if name == "connection":
            return value.strip().lower()
        if name == "allow":
            return ", ".join(sorted({token.strip().upper() for token in value.split(",") if token.strip()}))
        return value
    if key.startswith("json:"):
        try:
            return json.loads(observation.body).get(key[5:])
        except (ValueError, AttributeError):
            return "<not a JSON object>"
    if key.startswith("jsonkeys:"):
        try:
            value = json.loads(observation.body).get(key[9:])
        except (ValueError, AttributeError):
            return "<not a JSON object>"
        return sorted(value) if isinstance(value, dict) else value
    raise ValueError(f"unknown observation key {key!r}")

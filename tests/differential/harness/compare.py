"""Run a scenario against every server, compare the facts, classify mismatches (testplan §10)."""
from __future__ import annotations

import json
import urllib.request
from dataclasses import dataclass, field
from typing import Any

from . import rfc
from .normalize import fact
from .observe import Observation, build_request, exchange
from .scenario import Scenario
from .servers import Server

#: Documented deviations from the gold standard: (scenario id prefix, fact) -> reason (testplan §10).
DEVIATIONS: dict[tuple[str, str], str] = {
    ("routing-wrong-method", "header:allow"): (
        "stoop serves HEAD on every GET route (RFC 9110 §9.1: general-purpose servers MUST support GET and HEAD) "
        "and lists it in Allow; ASP.NET's MapGet doesn't serve HEAD (routing-head-on-get-route)."),
    **{("content-form-1001-fields", key): (
        "stoop allows 1,000 form fields and files (Starlette's limit), ASP.NET Core's FormOptions 1,024 values; "
        "both reject 1,025 (content-form-1025-fields).")
       for key in ("status", "header:content-type", "json:fields", "json:status", "invoked")},
    **{(scenario, key): (
        "Past a FormOptions limit, ReadFormAsync throws InvalidDataException, and an endpoint that reads the form "
        "itself ends in a 500. stoop answers 413, as for its other request-content limits.")
       for scenario in ("content-form-1025-fields", "content-form-value-over-limit")
       for key in ("status", "json:status", "json:type", "json:title")},
}


@dataclass
class Result:
    scenario: Scenario
    observations: dict[str, Observation] = field(default_factory=dict)
    facts: dict[str, dict[str, Any]] = field(default_factory=dict)
    rfc: dict[str, list[rfc.Finding]] = field(default_factory=dict)
    mismatches: list[tuple[str, str, dict[str, Any]]] = field(default_factory=list)  # (class, fact, per-server)

    @property
    def failed(self) -> bool:
        must = any(f.level == "MUST" for name, found in self.rfc.items() if name.startswith("stoop")
                   for f in found)
        return must or any(kind in ("BUG", "HOST_MISMATCH", "UNEXPLAINED") for kind, _, _ in self.mismatches)


def _invoked(server: Server, scenario: Scenario) -> int:
    with urllib.request.urlopen(f"http://{server.host}:{server.port}/_trace/{scenario.id}", timeout=5) as response:
        return json.loads(response.read())["invoked"]


def run(scenario: Scenario, servers: list[Server]) -> Result:
    result = Result(scenario)
    piece, every = scenario.pace or (None, None)
    pieces = build_request(scenario.method, scenario.path, scenario.headers, scenario.body, scenario.chunk, piece)
    for server in servers:
        observation = exchange(server.host, server.port, pieces, every=every, method=scenario.method)
        result.observations[server.name] = observation
        facts = {key: fact(observation, key) for key in scenario.observe if key != "invoked"}
        if "invoked" in scenario.observe:
            facts["invoked"] = _invoked(server, scenario)
        result.facts[server.name] = facts
        result.rfc[server.name] = rfc.check(scenario, observation)
    for key in scenario.observe:
        values = {name: facts[key] for name, facts in result.facts.items()}
        if "stoop-direct" in values and "stoop-rsgi" in values and values["stoop-direct"] != values["stoop-rsgi"]:
            result.mismatches.append(("HOST_MISMATCH", key, values))
        if "aspnet" in values and "aspnet" in scenario.references and values.get("stoop-direct") != values["aspnet"]:
            reason = next((why for (prefix, name), why in DEVIATIONS.items()
                           if scenario.id.startswith(prefix) and name == key), None)
            if reason is not None:
                result.mismatches.append(("DEVIATION", key, values))
            elif any(f.level == "MUST" for f in result.rfc["aspnet"]) and not any(
                    f.level == "MUST" for f in result.rfc["stoop-direct"]):
                result.mismatches.append(("RFC_ORACLE", key, values))
            else:
                result.mismatches.append(("UNEXPLAINED", key, values))
    return result

"""Mismatch report (testplan §9): scenario, versions, raw and normalized observations per server."""
from __future__ import annotations

import importlib.metadata
import sys

from .compare import DEVIATIONS, Result
from .servers import Server


def versions(servers: list[Server]) -> str:
    parts = [f"python {sys.version.split()[0]}"]
    for package in ("flpit-stoop", "flpit", "granian"):
        try:
            parts.append(f"{package} {importlib.metadata.version(package)}")
        except importlib.metadata.PackageNotFoundError:
            pass
    parts += [server.version for server in servers if server.version]
    return ", ".join(parts)


def render(result: Result, servers: list[Server]) -> str:
    scenario = result.scenario
    if scenario.pace:
        sending = f"Content-Length, {scenario.pace[0]} bytes every {scenario.pace[1]} s"
    else:
        sending = f"chunked {scenario.chunk}" if scenario.chunk else "Content-Length"
    body = f", {len(scenario.body)} bytes, {sending}" if scenario.body else ""
    lines = [f"scenario {scenario.id} ({scenario.method} {scenario.path}{body})", versions(servers)]
    for name, facts in result.facts.items():
        observation = result.observations[name]
        lines.append(f"  {name:13} {facts}")
        lines.append(f"  {'':13} raw: {observation.status} {observation.headers} body={observation.body[:160]!r}"
                     f" closed={observation.closed_after}" + (f" error={observation.error}" if observation.error else ""))
        for finding in result.rfc[name]:
            lines.append(f"  {'':13} {finding.level} {finding.rule}: {finding.message}")
    for kind, key, values in result.mismatches:
        lines.append(f"  {kind}: {key} {values}")
        if kind == "DEVIATION":
            reason = next(why for (prefix, name), why in DEVIATIONS.items()
                          if scenario.id.startswith(prefix) and name == key)
            lines.append(f"    documented: {reason}")
        elif kind == "RFC_ORACLE":
            lines.append("    the gold standard fails an RFC MUST that stoop meets: the RFC decides")
    return "\n".join(lines)

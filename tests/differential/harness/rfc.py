"""RFC requirements as assertions on observations. Applied to every server, the gold standard included."""
from __future__ import annotations

from dataclasses import dataclass

from .observe import Observation
from .scenario import Scenario


@dataclass(frozen=True)
class Finding:
    rule: str
    level: str  # "MUST" (a failure) or "SHOULD" (reported)
    message: str


def check(scenario: Scenario, observation: Observation) -> list[Finding]:
    findings: list[Finding] = []
    if observation.status is None:
        return [Finding("RFC 9112 §4", "MUST", f"no response ({observation.error})")]
    if not observation.framing_ok:
        findings.append(Finding("RFC 9112 §7.1", "MUST", "malformed chunked framing"))
    expected = scenario.expect.get("status_class")
    if expected == "success" and not 200 <= observation.status < 300:
        findings.append(Finding("RFC 9110 §15.3", "MUST", f"a body within the limit got {observation.status}"))
    if expected == "content_too_large" and observation.status != 413:
        # RFC 9110 §15.5.14: 413 is the status for a request content larger than the server is willing to process.
        findings.append(Finding("RFC 9110 §15.5.14", "MUST", f"an over-limit body got {observation.status}"))
    if observation.closed_after and "close" not in observation.headers.get("connection", "").lower():
        # RFC 9112 §9.6: a server that intends to close the connection SHOULD send "Connection: close".
        findings.append(Finding("RFC 9112 §9.6", "SHOULD", "closed the connection without Connection: close"))
    return findings

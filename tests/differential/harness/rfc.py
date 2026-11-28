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
    if expected == "head_supported" and not 200 <= observation.status < 300:
        # RFC 9110 §9.1: all general-purpose servers MUST support the methods GET and HEAD.
        findings.append(Finding("RFC 9110 §9.1", "MUST", f"HEAD on a GET resource got {observation.status}"))
    if expected == "unsupported_media_type" and observation.status != 415:
        # RFC 9110 §15.5.16: 415 is the status for content in a format the target resource doesn't support.
        findings.append(Finding("RFC 9110 §15.5.16", "MUST", f"content in an unsupported format got {observation.status}"))
    if expected == "not_found" and observation.status != 404:
        findings.append(Finding("RFC 9110 §15.5.5", "MUST", f"no matching resource got {observation.status}"))
    if expected == "bad_request" and observation.status != 400:
        findings.append(Finding("RFC 9110 §15.5.1", "MUST", f"an invalid request got {observation.status}"))
    if expected == "method_not_allowed":
        if observation.status != 405:
            findings.append(Finding("RFC 9110 §15.5.6", "MUST", f"an unsupported method got {observation.status}"))
        elif "allow" not in observation.headers:
            # RFC 9110 §15.5.6: the origin server MUST generate an Allow header field in a 405 response.
            findings.append(Finding("RFC 9110 §15.5.6", "MUST", "405 without an Allow header"))
    if expected == "request_timeout":
        if observation.status != 408:
            findings.append(Finding("RFC 9110 §15.5.9", "MUST", f"a too-slow request body got {observation.status}"))
        elif "close" not in observation.headers.get("connection", "").lower():
            # RFC 9110 §15.5.9: a server SHOULD send the "close" connection option in a 408 response.
            findings.append(Finding("RFC 9110 §15.5.9", "SHOULD", "408 without Connection: close"))
    if observation.closed_after and "close" not in observation.headers.get("connection", "").lower():
        # RFC 9112 §9.6: a server that intends to close the connection SHOULD send "Connection: close".
        findings.append(Finding("RFC 9112 §9.6", "SHOULD", "closed the connection without Connection: close"))
    return findings

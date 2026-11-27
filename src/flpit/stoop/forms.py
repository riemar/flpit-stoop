"""HTML form bodies: ``application/x-www-form-urlencoded`` and ``multipart/form-data``.

The body is read once (bounded by the route's ``max_body_size``) and parsed in
memory with ``bytes.find``. Uploaded files therefore live in memory too; the
body size limit is what bounds them.
"""
from __future__ import annotations

import io
import os
from collections.abc import Iterator
from typing import Any
from urllib.parse import parse_qsl

from .http import HTTPException

__all__ = [
    "UploadFile",
    "FormData",
    "parse_form",
    "parse_urlencoded",
    "parse_multipart",
    "encode_multipart",
    "MAX_FORM_PARTS",
    "MAX_FORM_VALUE_LENGTH",
]

MAX_FORM_PARTS = 1000
"""Upper bound on fields + files in one form (protects against bodies made of tiny parts)."""

MAX_FORM_VALUE_LENGTH = 4 * 1024 * 1024
"""Upper bound on one text field (not a file), as ASP.NET Core's ``FormOptions.ValueLengthLimit``. Files are bounded
by the body size limit only."""

_MAX_PART_HEADER = 16 * 1024


class UploadFile:
    """A file sent in a ``multipart/form-data`` body."""

    __slots__ = ("filename", "content_type", "headers", "data")

    def __init__(self, filename: str, data: bytes, content_type: str = "application/octet-stream",
                 headers: dict[str, str] | None = None) -> None:
        self.filename = filename
        self.data = data
        self.content_type = content_type
        self.headers = headers or {}

    @property
    def size(self) -> int:
        return len(self.data)

    def read(self) -> bytes:
        return self.data

    @property
    def file(self) -> io.BytesIO:
        """A fresh file object over the content (for APIs that want one)."""
        return io.BytesIO(self.data)

    def text(self, encoding: str = "utf-8") -> str:
        return self.data.decode(encoding)

    def save(self, path: str | os.PathLike[str]) -> None:
        with open(path, "wb") as handle:
            handle.write(self.data)

    def __repr__(self) -> str:
        return f"<UploadFile {self.filename!r} {self.content_type} {self.size} bytes>"


class FormData:
    """Ordered multi-dict of form fields (``str``) and files (``UploadFile``)."""

    __slots__ = ("_items",)

    def __init__(self, items: list[tuple[str, str | UploadFile]] | None = None) -> None:
        self._items = items or []

    def get(self, name: str, default: Any = None) -> Any:
        for key, value in reversed(self._items):
            if key == name:
                return value
        return default

    def getlist(self, name: str) -> list[str | UploadFile]:
        return [value for key, value in self._items if key == name]

    def __getitem__(self, name: str) -> str | UploadFile:
        value = self.get(name, _MISSING)
        if value is _MISSING:
            raise KeyError(name)
        return value

    def __contains__(self, name: object) -> bool:
        return any(key == name for key, _ in self._items)

    def keys(self) -> list[str]:
        return list(dict.fromkeys(key for key, _ in self._items))

    def items(self) -> list[tuple[str, str | UploadFile]]:
        return list(self._items)

    def __iter__(self) -> Iterator[str]:
        return iter(self.keys())

    def __len__(self) -> int:
        return len(self._items)

    def __repr__(self) -> str:
        return f"FormData({self._items!r})"


_MISSING: Any = object()


def _bad(detail: str) -> HTTPException:
    return HTTPException(400, f"Malformed form body: {detail}")


def _params(header_value: str) -> tuple[str, dict[str, str]]:
    """Split ``value; a=1; b="x;y"`` into ('value', {'a': '1', 'b': 'x;y'})."""
    parts: list[str] = []
    current: list[str] = []
    quoted = False
    escaped = False
    for char in header_value:
        if escaped:
            current.append(char)
            escaped = False
        elif char == "\\" and quoted:
            escaped = True
        elif char == '"':
            quoted = not quoted
            current.append(char)
        elif char == ";" and not quoted:
            parts.append("".join(current))
            current = []
        else:
            current.append(char)
    parts.append("".join(current))
    main = parts[0].strip().lower()
    params: dict[str, str] = {}
    for part in parts[1:]:
        key, sep, value = part.strip().partition("=")
        if not sep:
            continue
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] == '"':
            value = value[1:-1]
        params[key.strip().lower()] = value
    return main, params


def parse_urlencoded(body: bytes, encoding: str = "utf-8") -> FormData:
    try:
        text = body.decode(encoding)
    except UnicodeDecodeError as error:
        raise _bad("not valid text") from error
    except LookupError as error:  # charset=... names no codec Python knows
        raise _bad(f"unknown charset {encoding[:40]!r}") from error
    try:
        items = parse_qsl(text, keep_blank_values=True, max_num_fields=MAX_FORM_PARTS, encoding=encoding)
    except ValueError as error:  # more than MAX_FORM_PARTS fields
        raise _too_many_parts() from error
    for name, value in items:
        _check_value_length(name, value)
    return FormData(list(items))


def _too_many_parts() -> HTTPException:
    return HTTPException(413, f"Form has more than {MAX_FORM_PARTS} parts")


def _check_value_length(name: str, value: str) -> None:
    if len(value) > MAX_FORM_VALUE_LENGTH:
        raise HTTPException(413, f"Form field {name[:100]!r} is longer than {MAX_FORM_VALUE_LENGTH} characters")


# RFC 2046 §5.1.1: 1 to 70 of these, not ending in a space. Longer ones are accepted, up to 200, as before.
_BOUNDARY_CHARS = frozenset("0123456789abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ'()+_,-./:=? ")


def parse_multipart(body: bytes, boundary: str) -> FormData:
    if not boundary or len(boundary) > 200 or not _BOUNDARY_CHARS.issuperset(boundary) or boundary.endswith(" "):
        raise _bad("missing or invalid multipart boundary")
    delimiter = b"--" + boundary.encode("latin-1")
    separator = b"\r\n" + delimiter
    position = body.find(delimiter)
    if position < 0:
        raise _bad("boundary not found")
    position += len(delimiter)
    items: list[tuple[str, str | UploadFile]] = []
    while True:
        if body.startswith(b"--", position):
            break  # closing delimiter
        if not body.startswith(b"\r\n", position):
            raise _bad("expected CRLF after boundary")
        position += 2
        header_end = body.find(b"\r\n\r\n", position, position + _MAX_PART_HEADER)
        if header_end < 0:
            raise _bad("part headers too large or unterminated")
        headers: dict[str, str] = {}
        for line in body[position:header_end].split(b"\r\n"):
            if not line:
                continue
            name, sep, value = line.partition(b":")
            if not sep:
                raise _bad("invalid part header")
            headers[name.decode("latin-1").strip().lower()] = value.decode("utf-8", "replace").strip()
        content_start = header_end + 4
        content_end = body.find(separator, content_start)
        if content_end < 0:
            raise _bad("unterminated part")
        content = body[content_start:content_end]
        position = content_end + len(separator)

        disposition, params = _params(headers.get("content-disposition", ""))
        if disposition != "form-data" or "name" not in params:
            raise _bad("part without 'Content-Disposition: form-data; name=...'")
        name = params["name"]
        # RFC 7578 §4.2: no filename* (RFC 5987) in form data; browsers send UTF-8 in filename itself. Decoding it
        # would let a proxy or WAF that follows the RFC see a different filename than the app (CVE-2026-53537).
        filename = params.get("filename")
        content_type = headers.get("content-type")
        if filename is not None:
            items.append((name, UploadFile(filename, content, content_type or "application/octet-stream", headers)))
        else:
            charset = "utf-8"
            if content_type:
                charset = _params(content_type)[1].get("charset", "utf-8")
            if len(content) > MAX_FORM_VALUE_LENGTH:  # checked before decoding, which would copy it
                raise HTTPException(413, f"Form field {name[:100]!r} is longer than {MAX_FORM_VALUE_LENGTH} bytes")
            try:
                items.append((name, content.decode(charset)))
            except (UnicodeDecodeError, LookupError) as error:
                raise _bad(f"field {name!r} is not valid {charset}") from error
        if len(items) > MAX_FORM_PARTS:
            raise _too_many_parts()
    return FormData(items)


def parse_form(body: bytes, content_type: str | None) -> FormData:
    """Parse a form body according to its Content-Type (415 for anything else)."""
    media_type, params = _params(content_type or "")
    if media_type == "multipart/form-data":
        return parse_multipart(body, params.get("boundary", ""))
    if media_type == "application/x-www-form-urlencoded":
        return parse_urlencoded(body, params.get("charset", "utf-8"))
    raise HTTPException(
        415, "Expected 'multipart/form-data' or 'application/x-www-form-urlencoded'",
    )


def _quoted(value: str) -> str:
    """A name or filename for a quoted Content-Disposition parameter. Backslash and quote are escaped as in a
    quoted-string (which ``_params`` undoes); CR and LF can't be escaped there, so they're percent-encoded as
    browsers do (HTML's multipart/form-data encoding algorithm)."""
    return value.replace("\\", "\\\\").replace('"', '\\"').replace("\r", "%0D").replace("\n", "%0A")


def encode_multipart(
        fields: dict[str, Any] | None = None, files: dict[str, Any] | None = None, boundary: str | None = None,
) -> tuple[bytes, str]:
    """Build a ``multipart/form-data`` body; returns ``(body, content_type)``.

    ``fields`` maps names to a value or a list of values; ``files`` maps names
    to ``(filename, data)``, ``(filename, data, content_type)`` or a list of those.
    """
    boundary = boundary or os.urandom(16).hex()
    out = io.BytesIO()

    def part(headers: str, data: bytes) -> None:
        out.write(f"--{boundary}\r\n{headers}\r\n\r\n".encode())
        out.write(data)
        out.write(b"\r\n")

    for name, value in (fields or {}).items():
        for item in value if isinstance(value, (list, tuple)) else [value]:
            data = item if isinstance(item, bytes) else str(item).encode()
            part(f'Content-Disposition: form-data; name="{_quoted(name)}"', data)
    for name, value in (files or {}).items():
        for item in value if isinstance(value, list) else [value]:
            filename, data, *rest = item
            content_type = rest[0] if rest else "application/octet-stream"
            data = data.encode() if isinstance(data, str) else data
            part(f'Content-Disposition: form-data; name="{_quoted(name)}"; filename="{_quoted(filename)}"\r\n'
                 f"Content-Type: {content_type}", data)
    out.write(f"--{boundary}--\r\n".encode())
    return out.getvalue(), f"multipart/form-data; boundary={boundary}"

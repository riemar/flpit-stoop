"""Static files from a directory (ASP.NET Core's ``UseStaticFiles``).

    app.static_files("/static", "wwwroot")   # GET /static/css/site.css -> wwwroot/css/site.css

Served by Granian straight from disk. Safe by default, like ASP.NET Core:

- Only files inside the directory: ``..``, encoded or not, absolute paths, backslashes, drive letters and
  symlinks that lead outside are a 404 (Starlette's CVE-2023-29159 was this check on Windows).
- No dotfiles or dot-directories (``.env``, ``.git/``), no directory listings.
- Only file types in a fixed table of web content types; anything else (``.py``, ``.toml``, a backup file)
  is a 404 (ASP.NET Core's ``ServeUnknownFileTypes = false``). The table doesn't depend on the machine.
- ``ETag`` and ``Last-Modified``, answered with 304 to ``If-None-Match``/``If-Modified-Since``.
- A single byte range (``Range: bytes=...``, honouring ``If-Range``) for video and audio seeking. Several ranges
  get the whole file, as in ASP.NET Core.

The files are served from the app's own origin, ``.html``, ``.svg`` and ``.js`` included, so whatever can write into
the directory can run script on the site. Don't point it at a directory that takes uploads.
"""
from __future__ import annotations

import os
import re
import stat
from email.utils import formatdate, parsedate_to_datetime
from typing import Any

from .http import HTTPException, Request, Response

__all__ = ["CONTENT_TYPES", "StaticFiles"]

# Web content types by extension, in the spirit of ASP.NET Core's FileExtensionContentTypeProvider: only what a
# browser fetches from a site. Python's mimetypes differs by version and machine (/etc/mime.types).
CONTENT_TYPES: dict[str, str] = {
    ".html": "text/html; charset=utf-8", ".htm": "text/html; charset=utf-8",
    ".css": "text/css; charset=utf-8", ".js": "text/javascript; charset=utf-8", ".mjs": "text/javascript; charset=utf-8",
    ".json": "application/json", ".map": "application/json", ".webmanifest": "application/manifest+json",
    ".txt": "text/plain; charset=utf-8", ".md": "text/markdown; charset=utf-8", ".csv": "text/csv; charset=utf-8",
    ".xml": "application/xml", ".pdf": "application/pdf", ".wasm": "application/wasm",
    ".png": "image/png", ".jpg": "image/jpeg", ".jpeg": "image/jpeg", ".gif": "image/gif", ".webp": "image/webp",
    ".avif": "image/avif", ".svg": "image/svg+xml", ".ico": "image/x-icon", ".bmp": "image/bmp",
    ".woff": "font/woff", ".woff2": "font/woff2", ".ttf": "font/ttf", ".otf": "font/otf",
    ".mp4": "video/mp4", ".webm": "video/webm", ".ogv": "video/ogg",
    ".mp3": "audio/mpeg", ".ogg": "audio/ogg", ".oga": "audio/ogg", ".wav": "audio/wav", ".m4a": "audio/mp4",
    ".zip": "application/zip", ".gz": "application/gzip",
}

# ASCII digits only: str.isdigit() also accepts "²" or "١", which int() then rejects or reads differently.
_DIGITS = re.compile(r"[0-9]*")

_FORBIDDEN_CHARS = frozenset("\\:\0") | frozenset(map(chr, range(32)))


class StaticFiles:
    """The endpoint behind ``static_files``: ``GET``/``HEAD`` of ``{path:path}`` below ``directory``."""

    def __init__(self, directory: str | os.PathLike[str]) -> None:
        self.directory = os.path.realpath(os.fspath(directory))
        if not os.path.isdir(self.directory):
            raise ValueError(f"static files directory {os.fspath(directory)!r} does not exist")

    def resolve(self, path: str) -> str | None:
        """The file for a request path below the directory, or None if there is none to serve."""
        segments = path.split("/")
        for segment in segments:
            # Empty segments (//, a trailing /) and dot segments, including dotfiles. Backslash, ':' and control
            # characters have no business in a web path and mean something else on Windows.
            if not segment or segment.startswith(".") or not _FORBIDDEN_CHARS.isdisjoint(segment):
                return None
        if os.path.splitext(segments[-1])[1].lower() not in CONTENT_TYPES:
            return None
        target = os.path.realpath(os.path.join(self.directory, *segments))
        # realpath follows symlinks, so a link that leads out of the directory ends up outside it here.
        try:
            common = os.path.commonpath([self.directory, target])
        except ValueError:  # Windows: a link to another drive has no common path with the directory
            return None
        if os.path.normcase(common) != os.path.normcase(self.directory):
            return None
        return target

    def __call__(self, request: Request, path: str) -> Response:
        target = self.resolve(path)
        try:
            info = os.stat(target) if target is not None else None
        except OSError:
            info = None
        if info is None or not stat.S_ISREG(info.st_mode):
            raise HTTPException(404)
        etag = f'"{info.st_mtime_ns:x}-{info.st_size:x}"'
        headers = [
            ("content-type", CONTENT_TYPES[os.path.splitext(target)[1].lower()]),
            ("etag", etag),
            ("last-modified", formatdate(info.st_mtime, usegmt=True)),
            ("accept-ranges", "bytes"),
        ]
        if _not_modified(request, etag, info.st_mtime):
            return Response(None, 304, headers)
        size = info.st_size
        byte_range = _byte_range(request, etag, info.st_mtime, size)
        if byte_range == "unsatisfiable":
            return Response(None, 416, [("content-range", f"bytes */{size}")])
        if byte_range is not None:
            start, end = byte_range
            headers += [("content-range", f"bytes {start}-{end - 1}/{size}"), ("content-length", str(end - start))]
            return _FileRange(target, headers, start, end)
        headers.append(("content-length", str(size)))
        return _File(target, headers)


class _File(Response):
    __slots__ = ("path",)

    def __init__(self, path: str, headers: list[tuple[str, str]]) -> None:
        super().__init__(None, 200, headers)
        self.path = path

    def send(self, request: Request) -> Any:
        request.proto.response_file(self.status_code, self.headers, self.path)


class _FileRange(Response):
    __slots__ = ("end", "path", "start")

    def __init__(self, path: str, headers: list[tuple[str, str]], start: int, end: int) -> None:
        super().__init__(None, 206, headers)
        self.path, self.start, self.end = path, start, end

    def send(self, request: Request) -> Any:
        request.proto.response_file_range(self.status_code, self.headers, self.path, self.start, self.end)


def _not_modified(request: Request, etag: str, mtime: float) -> bool:
    # RFC 9110 §13.1.2/§13.1.3: If-None-Match wins; If-Modified-Since only counts without it.
    if_none_match = request.header("if-none-match")
    if if_none_match is not None:
        tags = [tag.strip().removeprefix("W/") for tag in if_none_match.split(",")]
        return "*" in tags or etag in tags
    return _not_newer_than(request.header("if-modified-since"), mtime)


def _not_newer_than(http_date: str | None, mtime: float) -> bool:
    if not http_date:
        return False
    try:
        return int(mtime) <= parsedate_to_datetime(http_date).timestamp()
    except (TypeError, ValueError, IndexError, OverflowError):
        return False  # not a date: ignore the header


def _byte_range(request: Request, etag: str, mtime: float, size: int) -> tuple[int, int] | str | None:
    """``(start, end)`` with ``end`` exclusive for one satisfiable range, "unsatisfiable", or None (whole file)."""
    header = request.header("range")
    if not header or request.method != "GET":
        return None
    if_range = request.header("if-range")
    if if_range is not None:  # RFC 9110 §13.1.5: the range only applies if the file is still that version
        still_valid = if_range == etag if if_range.startswith('"') else _not_newer_than(if_range, mtime)
        if not still_valid:
            return None
    unit, _, spec = header.partition("=")
    if unit.strip().lower() != "bytes" or "," in spec:  # other units, or several ranges: the whole file
        return None
    first, dash, last = spec.strip().partition("-")
    if not dash or not _DIGITS.fullmatch(first) or not _DIGITS.fullmatch(last) or first == last == "":
        return None  # malformed: RFC 9110 §14.2 says ignore it
    if first == "":  # suffix: the last N bytes
        length = int(last)
        if length == 0:
            return "unsatisfiable"
        return max(size - length, 0), size
    start = int(first)
    if start >= size:
        return "unsatisfiable"
    end = min(int(last) + 1, size) if last else size
    if end <= start:
        return None
    return start, end

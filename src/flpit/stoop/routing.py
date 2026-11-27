"""Routes, route groups (routers) and the path matcher.

Matching is split in two: a dict lookup for templates without parameters (the
common case, O(1)), and a segment trie for templates with ``{param}``
segments. Templates support ASP.NET-style constraints::

    /items/{item_id:int}     digits only
    /users/{user_id:uuid}    a UUID
    /files/{path:path}       catch-all, may contain '/'
"""
from __future__ import annotations

import os
import re
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

from .http import _UNSET, Request

if TYPE_CHECKING:
    from .binding import EndpointPlan

__all__ = ["Route", "WebSocketRoute", "Router", "RouteTable"]

HTTP_METHODS = ("GET", "POST", "PUT", "PATCH", "DELETE", "HEAD", "OPTIONS")

_PARAM = re.compile(r"^\{([A-Za-z_][A-Za-z0-9_]*)(?::([a-z]+))?\}$")
_UUID = re.compile(r"^[0-9a-fA-F]{8}-?[0-9a-fA-F]{4}-?[0-9a-fA-F]{4}-?[0-9a-fA-F]{4}-?[0-9a-fA-F]{12}$")

_CONSTRAINTS: dict[str, Callable[[str], bool]] = {
    "str": lambda s: True,
    "int": lambda s: s.isdigit() or (s[:1] == "-" and s[1:].isdigit()),
    "uuid": lambda s: _UUID.match(s) is not None,
    "alpha": str.isalpha,
}


@dataclass(eq=False)
class Route:
    path: str
    methods: tuple[str, ...]
    endpoint: Callable[..., Any]
    name: str | None = None
    status_code: int | None = None
    tags: list[str] = field(default_factory=list)
    summary: str | None = None
    description: str | None = None
    response_model: Any = None
    timeout: float | None = None
    middleware: list[Any] = field(default_factory=list)
    include_in_schema: bool = True
    deprecated: bool = False
    operation_id: str | None = None
    responses: dict[int, Any] = field(default_factory=dict)
    # bytes; UNSET inherits from the group/app, None (UNLIMITED) turns the limit off
    max_body_size: Any = _UNSET
    # MinDataRate; UNSET inherits from the group/app, None turns rate enforcement off
    min_body_rate: Any = _UNSET
    # compiled at startup
    plan: EndpointPlan | None = None
    pipeline: Any = None
    fast: bool = False
    body_limit: Any = _UNSET  # effective limit after startup (UNSET: use the app's)
    body_rate: Any = _UNSET   # effective minimum body rate after startup (UNSET: use the app's)

    @property
    def param_names(self) -> list[str]:
        names = []
        for segment in self.path.strip("/").split("/"):
            match = _PARAM.match(segment)
            if match:
                names.append(match.group(1))
        return names

    def __repr__(self) -> str:
        return f"<Route {'|'.join(self.methods)} {self.path}>"


@dataclass(eq=False)
class WebSocketRoute:
    path: str
    endpoint: Callable[..., Any]
    name: str | None = None
    middleware: list[Any] = field(default_factory=list)
    plan: EndpointPlan | None = None

    @property
    def methods(self) -> tuple[str, ...]:
        return ("WS",)

    @property
    def param_names(self) -> list[str]:
        return Route.param_names.fget(self)  # type: ignore[attr-defined]


class Router:
    """A group of routes with a shared prefix, tags and middleware (.NET ``MapGroup``)."""

    def __init__(
            self, prefix: str = "", *, tags: Sequence[str] | None = None,
            middleware: Sequence[Any] | None = None, timeout: float | None = None,
            max_body_size: Any = _UNSET, min_body_rate: Any = _UNSET,
    ) -> None:
        if prefix and (not prefix.startswith("/") or prefix.endswith("/")):
            raise ValueError("prefix must start with '/' and not end with '/'")
        self.prefix = prefix
        self.tags = list(tags or [])
        self.group_middleware = list(middleware or [])
        self.timeout = timeout
        # A group's own limit; kept apart from Stoop.max_body_size (the app-wide default).
        self.group_max_body_size = max_body_size
        self.group_min_body_rate = min_body_rate
        self.routes: list[Route | WebSocketRoute] = []

    # -- registration -------------------------------------------------------

    def add_route(
            self, path: str, endpoint: Callable[..., Any], methods: Sequence[str] = ("GET",), **options: Any,
    ) -> Route:
        if not path.startswith("/"):
            raise ValueError(f"route path must start with '/': {path!r}")
        methods = tuple(m.upper() for m in methods)
        for method in methods:
            if method not in HTTP_METHODS:
                raise ValueError(f"unsupported HTTP method {method!r}")
        options.setdefault("timeout", self.timeout)
        options.setdefault("max_body_size", self.group_max_body_size)
        options.setdefault("min_body_rate", self.group_min_body_rate)
        route = Route(self.prefix + path if path != "/" or not self.prefix else self.prefix, methods, endpoint,
                      **options)
        route.tags = [*self.tags, *route.tags]
        route.middleware = [*self.group_middleware, *route.middleware]
        route.name = route.name or getattr(endpoint, "__name__", None)
        self.routes.append(route)
        return route

    def route(self, path: str, methods: Sequence[str] = ("GET",), **options: Any) -> Callable[[Any], Any]:
        def decorator(endpoint: Callable[..., Any]) -> Callable[..., Any]:
            self.add_route(path, endpoint, methods, **options)
            return endpoint
        return decorator

    def get(self, path: str, **options: Any) -> Callable[[Any], Any]:
        return self.route(path, ("GET",), **options)

    def post(self, path: str, **options: Any) -> Callable[[Any], Any]:
        return self.route(path, ("POST",), **options)

    def put(self, path: str, **options: Any) -> Callable[[Any], Any]:
        return self.route(path, ("PUT",), **options)

    def patch(self, path: str, **options: Any) -> Callable[[Any], Any]:
        return self.route(path, ("PATCH",), **options)

    def delete(self, path: str, **options: Any) -> Callable[[Any], Any]:
        return self.route(path, ("DELETE",), **options)

    def head(self, path: str, **options: Any) -> Callable[[Any], Any]:
        return self.route(path, ("HEAD",), **options)

    def options(self, path: str, **options: Any) -> Callable[[Any], Any]:
        return self.route(path, ("OPTIONS",), **options)

    def static_files(self, path: str, directory: str | os.PathLike[str], **options: Any) -> Route:
        """Serve the files below ``directory`` at ``path`` (ASP.NET Core's ``UseStaticFiles``), e.g.
        ``app.static_files("/static", "wwwroot")``. See ``flpit.stoop.static`` for what is and isn't served.

        ``options`` are route options such as ``name=``; the route is left out of the OpenAPI document.
        """
        from .static import StaticFiles

        if not path.startswith("/") or path.endswith("/"):
            raise ValueError("static files path must start with '/' and not end with '/'")
        files = StaticFiles(directory)

        def static_file(request: Request, path: str) -> Any:
            return files(request, path)

        options.setdefault("include_in_schema", False)
        options.setdefault("name", f"static:{path}")
        return self.add_route(f"{path}/{{path:path}}", static_file, ("GET",), **options)

    def websocket(self, path: str, *, name: str | None = None) -> Callable[[Any], Any]:
        def decorator(endpoint: Callable[..., Any]) -> Callable[..., Any]:
            full = self.prefix + path if path != "/" or not self.prefix else self.prefix
            self.routes.append(WebSocketRoute(full, endpoint, name or endpoint.__name__, list(self.group_middleware)))
            return endpoint
        return decorator

    def include_router(
            self, router: Router, *, prefix: str = "", tags: Sequence[str] | None = None,
            middleware: Sequence[Any] | None = None,
    ) -> None:
        """Copy ``router``'s routes into this one under ``prefix``."""
        if prefix and (not prefix.startswith("/") or prefix.endswith("/")):
            raise ValueError("prefix must start with '/' and not end with '/'")
        for route in router.routes:
            if isinstance(route, WebSocketRoute):
                self.routes.append(WebSocketRoute(
                    self.prefix + prefix + route.path, route.endpoint, route.name,
                    [*self.group_middleware, *(middleware or []), *route.middleware],
                ))
                continue
            copy = Route(**{f: getattr(route, f) for f in (
                "path", "methods", "endpoint", "name", "status_code", "tags", "summary", "description",
                "response_model", "timeout", "middleware", "include_in_schema", "deprecated", "operation_id",
                "responses", "max_body_size", "min_body_rate",
            )})
            copy.path = (self.prefix + prefix + route.path).rstrip("/") or "/"
            copy.tags = [*self.tags, *(tags or []), *route.tags]
            copy.middleware = [*self.group_middleware, *(middleware or []), *route.middleware]
            if copy.timeout is None:
                copy.timeout = self.timeout
            if copy.max_body_size is _UNSET:
                copy.max_body_size = self.group_max_body_size
            if copy.min_body_rate is _UNSET:
                copy.min_body_rate = self.group_min_body_rate
            self.routes.append(copy)


# ---------------------------------------------------------------------------
# Matching
# ---------------------------------------------------------------------------

class _Node:
    __slots__ = ("static", "params", "catch_all", "endpoints")

    def __init__(self) -> None:
        self.static: dict[str, _Node] = {}
        self.params: list[tuple[str, Callable[[str], bool], _Node]] = []
        self.catch_all: tuple[str, dict[str, Any]] | None = None
        self.endpoints: dict[str, Any] | None = None


def _split(path: str) -> list[str]:
    stripped = path.strip("/")
    return stripped.split("/") if stripped else []


class RouteTable:
    """Compiled lookup structure for a set of routes."""

    def __init__(self, routes: Sequence[Route | WebSocketRoute]) -> None:
        self._static: dict[str, dict[str, Any]] = {}
        self._root = _Node()
        self._has_dynamic = False
        for route in routes:
            self._add(route)

    def _add(self, route: Route | WebSocketRoute) -> None:
        segments = _split(route.path)
        dynamic = any(_PARAM.match(s) for s in segments)
        methods = route.methods
        if not dynamic:
            table = self._static.setdefault("/" + "/".join(segments), {})
            self._register(table, methods, route)
            return
        self._has_dynamic = True
        node = self._root
        for index, segment in enumerate(segments):
            match = _PARAM.match(segment)
            if match is None:
                node = node.static.setdefault(segment, _Node())
                continue
            name, constraint = match.group(1), match.group(2) or "str"
            if constraint == "path":
                if index != len(segments) - 1:
                    raise ValueError(f"{{{name}:path}} must be the last segment in {route.path!r}")
                if node.catch_all is None:
                    node.catch_all = (name, {})
                elif node.catch_all[0] != name:
                    raise ValueError(f"conflicting catch-all names in {route.path!r}")
                self._register(node.catch_all[1], methods, route)
                return
            check = _CONSTRAINTS.get(constraint)
            if check is None:
                raise ValueError(f"unknown route constraint {constraint!r} in {route.path!r}")
            for existing_name, existing_check, child in node.params:
                if existing_name == name and existing_check is check:
                    node = child
                    break
            else:
                child = _Node()
                node.params.append((name, check, child))
                node = child
        if node.endpoints is None:
            node.endpoints = {}
        self._register(node.endpoints, methods, route)

    @staticmethod
    def _register(table: dict[str, Any], methods: Sequence[str], route: Any) -> None:
        for method in methods:
            if method in table:
                raise ValueError(f"duplicate route {method} {route.path}")
            table[method] = route
        if "GET" in methods and "HEAD" not in table:
            table.setdefault("_HEAD", route)

    def match(self, path: str) -> tuple[dict[str, Any] | None, dict[str, str]]:
        """Return the method table for ``path`` and the captured parameters."""
        table = self._static.get(path)
        if table is not None:
            return table, {}
        if len(path) > 1 and path.endswith("/"):
            table = self._static.get(path.rstrip("/"))
            if table is not None:
                return table, {}
        if not self._has_dynamic:
            return None, {}
        segments = _split(path)
        # Fast path: walk straight down, preferring static segments, then the first matching parameter.
        # That is the same order the backtracking search tries first, so when it succeeds the result is
        # identical; only a dead end needs the full search.
        params: dict[str, str] = {}
        node = self._root
        for segment in segments:
            child = node.static.get(segment)
            if child is None:
                if segment:
                    for name, check, candidate in node.params:
                        if check(segment):
                            params[name] = segment
                            child = candidate
                            break
                if child is None:
                    break
            node = child
        else:
            if node.endpoints is not None:
                return node.endpoints, params
        params = {}
        found = self._walk(self._root, segments, 0, params)
        return found, params

    def _walk(self, node: _Node, segments: list[str], index: int, params: dict[str, str]) -> dict[str, Any] | None:
        if index == len(segments):
            if node.endpoints is not None:
                return node.endpoints
            return None
        segment = segments[index]
        child = node.static.get(segment)
        if child is not None:
            found = self._walk(child, segments, index + 1, params)
            if found is not None:
                return found
        if segment:
            for name, check, child in node.params:
                if check(segment):
                    params[name] = segment
                    found = self._walk(child, segments, index + 1, params)
                    if found is not None:
                        return found
                    del params[name]
        if node.catch_all is not None:
            name, table = node.catch_all
            params[name] = "/".join(segments[index:])
            return table
        return None


def allowed_methods(table: dict[str, Any]) -> list[str]:
    methods = [m for m in table if not m.startswith("_") and m != "WS"]
    if "_HEAD" in table and "HEAD" not in methods:
        methods.append("HEAD")
    return sorted(methods)

"""Compiles an endpoint's signature into a binding plan, once, at startup.

Parameter sources (first match wins, explicit markers override inference):

* ``Path()/Query()/Header()/Cookie()/Body()/FromServices()`` markers, as a
  default value or in ``Annotated``.
* name appears in the route template               -> path parameter
* ``Request`` / ``WebSocket``                      -> the current request / socket
* ``CancellationToken``                            -> request aborted/timeout token
* ``ServiceScope`` / ``ServiceProvider``           -> the request's DI scope
* a type registered in the container               -> resolved from the request scope
* dataclass / msgspec Struct / dict / other models -> JSON body
* scalars, enums, ``list[scalar]``, ``X | None``   -> query string

Values from the path, query string and headers are converted with
``msgspec.convert(..., strict=False)``; every failure is collected and reported
together as one 400 validation problem response (ASP.NET Core's ``ValidationProblemDetails`` shape).
"""
from __future__ import annotations

import dataclasses
import inspect
import types
import typing
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Annotated, Any, get_args, get_origin

import msgspec
from flpit.task import CancellationToken

from .di import FromKeyedServices, ServiceProvider, ServiceScope
from .forms import UploadFile
from .http import HTTPException, ProblemDetails, Request
from .json import DecodeError, JsonCodec, is_scalar, warm_type_info
from .params import Param, Required

__all__ = ["EndpointPlan", "compile_endpoint", "RequestValidationError", "Binder"]

_MISSING: Any = object()
_CONVERSION_ERRORS = (ValueError, TypeError, msgspec.ValidationError)


VALIDATION_PROBLEM_TYPE = "https://tools.ietf.org/html/rfc9110#section-15.5.1"
VALIDATION_PROBLEM_TITLE = "One or more validation errors occurred."


class RequestValidationError(HTTPException):
    """Binding failed. Rendered like ASP.NET Core's ``ValidationProblemDetails``:

    400, ``errors`` maps each parameter name to its messages. The individual
    errors (with source location and kind) stay available as ``details``.
    """

    def __init__(self, details: list[dict[str, Any]]) -> None:
        self.details = details
        self.errors: dict[str, list[str]] = {}
        for item in details:
            self.errors.setdefault(str(item["loc"][-1]), []).append(item["msg"])
        super().__init__(400, None, errors=self.errors)

    def to_problem(self) -> ProblemDetails:
        return ProblemDetails(400, VALIDATION_PROBLEM_TITLE, type=VALIDATION_PROBLEM_TYPE, errors=self.errors)


@dataclass(slots=True)
class Binder:
    name: str
    source: str               # path|query|header|cookie|body|services|request|token|websocket|scope
    annotation: Any
    alias: str
    default: Any = Required
    description: str | None = None
    example: Any = None
    deprecated: bool = False
    is_list: bool = False
    optional: bool = False
    get: Callable[..., Any] | None = None  # (request, errors) -> value


@dataclass(slots=True)
class EndpointPlan:
    endpoint: Callable[..., Any]
    is_async: bool
    binders: list[Binder]
    needs_body: bool
    needs_token: bool
    needs_form: bool
    body_binder: Binder | None
    return_annotation: Any
    encode: Callable[[Any], bytes]
    bind: Callable[[Request], dict[str, Any]] = field(default=None)  # type: ignore[assignment]


def _unwrap(annotation: Any) -> tuple[Any, list[Any]]:
    extras: list[Any] = []
    while get_origin(annotation) is Annotated:
        args = get_args(annotation)
        annotation = args[0]
        extras.extend(args[1:])
    return annotation, extras


def _optional_inner(annotation: Any) -> Any:
    if get_origin(annotation) in (types.UnionType, typing.Union):
        members = [a for a in get_args(annotation) if a is not type(None)]
        if len(members) == 1 and len(get_args(annotation)) == 2:
            return members[0]
    return None


def _list_item(annotation: Any) -> Any:
    if get_origin(annotation) in (list, tuple, set, frozenset, list) and get_args(annotation):
        return get_args(annotation)[0]
    return None


def _is_model(annotation: Any) -> bool:
    if isinstance(annotation, type):
        if dataclasses.is_dataclass(annotation) or issubclass(annotation, msgspec.Struct):
            return True
        if annotation in (dict, list):
            return True
    origin = get_origin(annotation)
    if origin in (dict, dict):
        return True
    item = _list_item(annotation)
    if item is not None and not is_scalar(item):
        return True
    return False


def _converter(annotation: Any) -> Callable[[Any], Any] | None:
    """The string -> value conversion for ``annotation``; None when the raw string is used as is."""
    if annotation is str or annotation is Any or annotation is inspect.Parameter.empty:
        return None
    if annotation is bool:
        def to_bool(value: str) -> bool:
            lowered = value.lower()
            if lowered in ("true", "1", "yes", "on"):
                return True
            if lowered in ("false", "0", "no", "off", ""):
                return False
            raise ValueError("Input should be a valid boolean")
        return to_bool
    if annotation is int:
        return int
    warm_type_info(annotation)  # before concurrent first use (see warm_type_info)
    return lambda value: msgspec.convert(value, annotation, strict=False)


def _type_name(annotation: Any) -> str:
    return getattr(annotation, "__name__", None) or str(annotation)


def compile_endpoint(
        endpoint: Callable[..., Any],
        path_params: list[str],
        services: ServiceProvider,
        codec: JsonCodec,
        *,
        response_model: Any = None,
        websocket: bool = False,
) -> EndpointPlan:
    target = endpoint
    is_async = inspect.iscoroutinefunction(target) or (
        not inspect.isfunction(target) and inspect.iscoroutinefunction(type(target).__call__)
    )
    signature = inspect.signature(target)
    try:
        hints = typing.get_type_hints(target, include_extras=True)
    except Exception:
        hints = {}
    binders: list[Binder] = []
    body_binders: list[Binder] = []
    for param in signature.parameters.values():
        if param.kind in (param.VAR_POSITIONAL, param.VAR_KEYWORD):
            continue
        raw = hints.get(param.name, param.annotation)
        annotation, extras = _unwrap(raw)
        marker: Param | None = next((e for e in extras if isinstance(e, Param)), None)
        keyed = next((e for e in extras if isinstance(e, FromKeyedServices)), None)
        default = param.default
        if isinstance(default, Param):
            marker = marker or default
            default = default.default
        elif default is inspect.Parameter.empty:
            default = marker.default if marker is not None else Required
        binder = _classify(param.name, annotation, marker, keyed, default, path_params, services, websocket)
        binders.append(binder)
        if binder.source == "body":
            body_binders.append(binder)

    needs_form = any(b.source in ("form", "file") for b in binders)
    if needs_form and body_binders:
        raise TypeError(f"{_type_name(endpoint)}: a JSON body parameter ({body_binders[0].name}) cannot be "
                        "combined with form fields or files")
    if len(body_binders) > 1:
        names = ", ".join(b.name for b in body_binders)
        raise TypeError(f"{_type_name(endpoint)}: only one body parameter is supported (got {names})")
    for name in path_params:
        if not any(b.source == "path" and b.alias == name for b in binders):
            # Captured but not declared: still available through request.path_params.
            pass

    body_binder = body_binders[0] if body_binders else None
    for binder in binders:
        binder.get = _make_getter(binder, codec, services)

    return_annotation = response_model if response_model is not None else hints.get("return", inspect.Parameter.empty)
    plan = EndpointPlan(
        endpoint=endpoint,
        is_async=is_async,
        binders=binders,
        needs_body=body_binder is not None or needs_form,
        needs_token=any(b.source == "token" for b in binders),
        needs_form=needs_form,
        body_binder=body_binder,
        return_annotation=return_annotation,
        encode=codec.encoder_for(None if return_annotation is inspect.Parameter.empty else return_annotation),
    )
    plan.bind = _make_bind(binders)
    return plan


def _classify(
        name: str, annotation: Any, marker: Param | None, keyed: FromKeyedServices | None, default: Any,
        path_params: list[str], services: ServiceProvider, websocket: bool,
) -> Binder:
    from .websocket import WebSocket  # circular at import time

    def make(source: str, alias: str | None = None) -> Binder:
        inner = _optional_inner(annotation)
        optional = inner is not None
        base = inner if optional else annotation
        item = _list_item(base)
        return Binder(
            name=name, source=source, annotation=annotation, alias=alias or name, default=default,
            description=marker.description if marker else None, example=marker.example if marker else None,
            deprecated=marker.deprecated if marker else False,
            is_list=item is not None and source in ("query", "header", "form", "file"), optional=optional,
        )

    if keyed is not None:
        binder = make("services")
        binder.alias = repr(keyed.key)
        binder.example = keyed
        return binder
    if marker is not None:
        source = marker.source
        alias = marker.alias
        if source == "header" and alias is None:
            alias = name.replace("_", "-")
        if source == "services" and marker.key is not None:
            binder = make("services")
            binder.example = FromKeyedServices(marker.key)
            return binder
        return make(source, alias.lower() if source == "header" and alias else alias)
    if name in path_params:
        return make("path")
    if annotation is Request:
        return make("request")
    if annotation is WebSocket:
        if not websocket:
            raise TypeError(f"parameter {name!r}: WebSocket is only available on websocket routes")
        return make("websocket")
    if annotation is CancellationToken:
        return make("token")
    file_base = _optional_inner(annotation) or annotation
    if file_base is UploadFile or _list_item(file_base) is UploadFile:
        return make("file")
    if annotation is ServiceScope or annotation is ServiceProvider:
        return make("scope")
    if services.is_registered(annotation):
        return make("services")
    inner = _optional_inner(annotation)
    if inner is not None and services.is_registered(inner):
        return make("services")
    base = inner if inner is not None else annotation
    if _is_model(base):
        return make("body")
    if base is inspect.Parameter.empty or is_scalar(base) or (
            _list_item(base) is not None and is_scalar(_list_item(base))):
        return make("query")
    return make("body")


def is_json_media_type(content_type: str | None) -> bool:
    """``application/json`` or a ``+json`` type (``application/problem+json``), parameters ignored."""
    if not content_type:
        return False
    media_type = content_type.partition(";")[0].strip().lower()
    return media_type == "application/json" or (media_type.startswith("application/") and media_type.endswith("+json"))


def _make_getter(binder: Binder, codec: JsonCodec, services: ServiceProvider) -> Callable[..., Any]:
    source = binder.source
    name = binder.alias
    default = binder.default
    required = default is Required and not binder.optional
    if default is Required:
        default = None
    annotation = binder.annotation
    inner = _optional_inner(annotation)
    base = inner if inner is not None else annotation

    if source == "request":
        return lambda request, errors: request
    if source == "websocket":
        return lambda request, errors: request.state["websocket"]
    if source == "token":
        return lambda request, errors: request.cancellation_token
    if source == "scope":
        return lambda request, errors: request.services
    if source == "services":
        key = binder.example.key if isinstance(binder.example, FromKeyedServices) else None
        if not services.is_registered(base, key):
            if binder.optional:
                return lambda request, errors: None
            target = base

            def unregistered(request: Request, errors: list[Any]) -> Any:
                raise LookupError(f"no service registered for {_type_name(target)}")
            return unregistered
        site = services.call_site(base, key)
        return lambda request, errors: site(request.services)

    if source == "body":
        decode = codec.decoder_for(base)
        loc = ["body", binder.name]

        def get_body(request: Request, errors: list[Any]) -> Any:
            body = request._body
            if not body:
                if required:
                    errors.append({"loc": loc, "msg": "Field required", "type": "missing"})
                return default
            if not is_json_media_type(request.header("content-type")):
                # Like ASP.NET Core. Reading JSON from text/plain would let a cross-site form or fetch post it
                # without a CORS preflight, so cookie-authenticated endpoints would be open to CSRF (CVE-2021-32677).
                raise HTTPException(415, "Expected a JSON body ('application/json' or '+json')")
            try:
                return decode(body)
            except DecodeError as error:
                errors.append({"loc": loc, "msg": str(error), "type": "json_invalid"})
                return None
        return get_body

    item = _list_item(base)
    convert = _converter(item if (binder.is_list and item is not None) else base)
    loc_source = source

    def conversion_failed(raw: Any, error: Exception, errors: list[Any]) -> None:
        message = str(error) or f"Input should be a valid {_type_name(base)}"
        if isinstance(error, ValueError) and "invalid literal for int" in message:
            message = "Input should be a valid integer"
        errors.append({"loc": [loc_source, name], "msg": message, "type": "type_error", "input": raw})
        return None

    def convert_value(raw: Any, errors: list[Any]) -> Any:
        if convert is None:
            return raw
        try:
            return convert(raw)
        except _CONVERSION_ERRORS as error:
            return conversion_failed(raw, error, errors)

    if source == "file":
        def get_file(request: Request, errors: list[Any]) -> Any:
            values = request.state["_form"].getlist(name)
            files = [v for v in values if isinstance(v, UploadFile)]
            if len(files) != len(values):
                errors.append({"loc": ["form", name], "msg": "Expected a file upload", "type": "type_error"})
                return None
            if not files:
                if required:
                    errors.append({"loc": ["form", name], "msg": "Field required", "type": "missing"})
                return default
            return files if binder.is_list else files[-1]
        return get_file

    if source == "form":
        def get_form(request: Request, errors: list[Any]) -> Any:
            values = request.state["_form"].getlist(name)
            if any(isinstance(v, UploadFile) for v in values):
                errors.append({"loc": ["form", name], "msg": "Expected a text field, got a file",
                               "type": "type_error"})
                return None
            if not values:
                if required:
                    errors.append({"loc": ["form", name], "msg": "Field required", "type": "missing"})
                return default
            if binder.is_list:
                return [convert_value(v, errors) for v in values]
            return convert_value(values[-1], errors)
        return get_form

    if source == "path":
        if convert is None:
            def get_path_text(request: Request, errors: list[Any]) -> Any:
                raw = request.path_params.get(name)
                if raw is None:
                    errors.append({"loc": ["path", name], "msg": "Field required", "type": "missing"})
                return raw
            return get_path_text

        def get_path(request: Request, errors: list[Any]) -> Any:
            raw = request.path_params.get(name)
            if raw is None:
                errors.append({"loc": ["path", name], "msg": "Field required", "type": "missing"})
                return None
            try:
                return convert(raw)
            except _CONVERSION_ERRORS as error:
                return conversion_failed(raw, error, errors)
        return get_path

    if source == "query":
        if binder.is_list:
            def get_query_list(request: Request, errors: list[Any]) -> Any:
                values = request.query.get(name)
                if not values:
                    if required:
                        errors.append({"loc": ["query", name], "msg": "Field required", "type": "missing"})
                    return default
                return [convert_value(v, errors) for v in values]
            return get_query_list

        def get_query(request: Request, errors: list[Any]) -> Any:
            query = request._query
            if query is None:
                query = request.query
            values = query.get(name)
            if not values:
                if required:
                    errors.append({"loc": ["query", name], "msg": "Field required", "type": "missing"})
                return default
            raw = values[-1]
            if convert is None:
                return raw
            try:
                return convert(raw)
            except _CONVERSION_ERRORS as error:
                return conversion_failed(raw, error, errors)
        return get_query

    if source == "header":
        header = name.lower()

        def get_header(request: Request, errors: list[Any]) -> Any:
            raw = request.scope.headers.get(header)
            if raw is None:
                if required:
                    errors.append({"loc": ["header", header], "msg": "Field required", "type": "missing"})
                return default
            if binder.is_list:
                return [convert_value(v.strip(), errors) for v in raw.split(",")]
            return convert_value(raw, errors)
        return get_header

    if source == "cookie":
        def get_cookie(request: Request, errors: list[Any]) -> Any:
            raw = request.scope.headers.get("cookie")
            value = None
            if raw:
                for part in raw.split(";"):
                    key, _, val = part.strip().partition("=")
                    if key == name:
                        value = val
                        break
            if value is None:
                if required:
                    errors.append({"loc": ["cookie", name], "msg": "Field required", "type": "missing"})
                return default
            return convert_value(value, errors)
        return get_cookie

    raise TypeError(f"unknown parameter source {source!r}")


def _make_bind(binders: list[Binder]) -> Callable[[Request], dict[str, Any]]:
    getters = [(b.name, b.get) for b in binders]

    if not getters:
        def bind_nothing(request: Request) -> dict[str, Any]:
            return {}
        return bind_nothing

    def bind(request: Request) -> dict[str, Any]:
        errors: list[dict[str, Any]] = []
        values = {name: get(request, errors) for name, get in getters}  # type: ignore[misc]
        if errors:
            raise RequestValidationError(errors)
        return values
    return bind

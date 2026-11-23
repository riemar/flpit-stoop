"""OpenAPI 3.1 document generated from the compiled routes, plus a Swagger UI page.

Schemas come from msgspec's JSON-schema generator applied to the *wire types*
of ``flpit.json`` (so dataclass property names follow the configured naming
policy, camelCase by default).
"""
from __future__ import annotations

import inspect
import re
from typing import TYPE_CHECKING, Any

import msgspec

from .http import HTMLResponse, Response

if TYPE_CHECKING:
    from .app import Stoop

__all__ = ["build_openapi", "add_openapi_routes", "swagger_ui_html"]

_TEMPLATE_PARAM = re.compile(r"\{([A-Za-z_][A-Za-z0-9_]*)(?::[a-z]+)?\}")
_REF = "#/components/schemas/{name}"


def _schemaable(annotation: Any) -> bool:
    if annotation is None or annotation is inspect.Parameter.empty or annotation is Any:
        return False
    if isinstance(annotation, type) and issubclass(annotation, Response):
        return False
    return True


def build_openapi(app: Stoop) -> dict[str, Any]:
    from .routing import Route

    codec = app.json
    pending: list[tuple[Any, Any]] = []  # (wire type, callback(schema))

    def schema_later(annotation: Any, assign: Any) -> None:
        pending.append((codec.wire_type(annotation), assign))

    paths: dict[str, dict[str, Any]] = {}
    for route in app.routes:
        if not isinstance(route, Route) or not route.include_in_schema or route.plan is None:
            continue
        plan = route.plan
        path = _TEMPLATE_PARAM.sub(lambda m: "{" + m.group(1) + "}", route.path)
        for method in route.methods:
            operation: dict[str, Any] = {
                "operationId": route.operation_id or f"{route.name}_{method.lower()}",
                "summary": route.summary or (route.name or "").replace("_", " ").title(),
                "responses": {},
            }
            doc = route.description or inspect.getdoc(route.endpoint)
            if doc:
                operation["description"] = doc
            if route.tags:
                operation["tags"] = list(route.tags)
            if route.deprecated:
                operation["deprecated"] = True
            parameters: list[dict[str, Any]] = []
            validates = False
            for binder in plan.binders:
                if binder.source in ("path", "query", "header", "cookie"):
                    validates = True
                    param: dict[str, Any] = {
                        "name": binder.alias,
                        "in": binder.source,
                        "required": binder.source == "path" or (
                            binder.default is _required() and not binder.optional),
                    }
                    if binder.description:
                        param["description"] = binder.description
                    if binder.example is not None:
                        param["example"] = binder.example
                    if binder.deprecated:
                        param["deprecated"] = True
                    parameters.append(param)
                    schema_later(binder.annotation, lambda s, p=param, b=binder: p.__setitem__(
                        "schema", _with_default(s, b.default)))
                elif binder.source == "body":
                    validates = True
                    body: dict[str, Any] = {
                        "required": binder.default is _required(),
                        "content": {"application/json": {}},
                    }
                    if binder.description:
                        body["description"] = binder.description
                    operation["requestBody"] = body
                    schema_later(binder.annotation,
                                 lambda s, b=body: b["content"]["application/json"].__setitem__("schema", s))
            form_binders = [b for b in plan.binders if b.source in ("form", "file")]
            if form_binders:
                validates = True
                has_file = any(b.source == "file" for b in form_binders)
                form_schema: dict[str, Any] = {"type": "object", "properties": {}}
                required = [b.alias for b in form_binders if b.default is _required() and not b.optional]
                if required:
                    form_schema["required"] = required
                for binder in form_binders:
                    if binder.source == "file":
                        one = {"type": "string", "format": "binary"}
                        prop = {"type": "array", "items": one} if binder.is_list else one
                        if binder.description:
                            prop = {**prop, "description": binder.description}
                        form_schema["properties"][binder.alias] = prop
                    else:
                        holder: dict[str, Any] = {}
                        form_schema["properties"][binder.alias] = holder
                        schema_later(binder.annotation, lambda s, h=holder, b=binder: h.update(
                            _with_default({**s, **({"description": b.description} if b.description else {})},
                                          b.default)))
                media = "multipart/form-data" if has_file else "application/x-www-form-urlencoded"
                operation["requestBody"] = {"required": bool(required), "content": {media: {"schema": form_schema}}}
            if parameters:
                operation["parameters"] = parameters
            status = str(route.status_code or 200)
            response: dict[str, Any] = {"description": "Successful Response"}
            if _schemaable(plan.return_annotation) and status != "204":
                response["content"] = {"application/json": {}}
                schema_later(plan.return_annotation,
                             lambda s, r=response: r["content"]["application/json"].__setitem__("schema", s))
            operation["responses"][status] = response
            if validates:
                operation["responses"]["400"] = {
                    "description": "Validation Error",
                    "content": {"application/problem+json": {
                        "schema": {"$ref": _REF.format(name="ValidationProblemDetails")}}},
                }
            for code, extra in route.responses.items():
                operation["responses"][str(code)] = extra
            paths.setdefault(path, {})[method.lower()] = operation

    types = [t for t, _ in pending]
    components: dict[str, Any] = {}
    if types:
        try:
            schemas, components = msgspec.json.schema_components(types, ref_template=_REF)
        except Exception:  # an unsupported type somewhere: fall back to one at a time
            schemas = []
            for t in types:
                try:
                    (one,), extra = msgspec.json.schema_components([t], ref_template=_REF)
                    components.update(extra)
                except Exception:  # noqa: BLE001
                    one = {}
                schemas.append(one)
        for (_, assign), schema in zip(pending, schemas, strict=True):
            assign(schema)
    components.setdefault("ValidationProblemDetails", {
        "type": "object",
        "properties": {
            "type": {"type": "string"},
            "title": {"type": "string"},
            "status": {"type": "integer"},
            "errors": {
                "type": "object",
                "additionalProperties": {"type": "array", "items": {"type": "string"}},
            },
        },
    })
    # flpit's generated structs carry a module-qualified name; keep the dataclass name readable.
    document: dict[str, Any] = {
        "openapi": "3.1.0",
        "info": {"title": app.title, "version": app.version},
        "paths": paths,
        "components": {"schemas": components},
    }
    if app.description:
        document["info"]["description"] = app.description
    return document


def _required() -> Any:
    from .params import Required
    return Required


def _with_default(schema: dict[str, Any], default: Any) -> dict[str, Any]:
    if default is _required() or default is None:
        return schema
    try:
        msgspec.json.encode(default)
    except Exception:  # noqa: BLE001
        return schema
    return {**schema, "default": default}


def swagger_ui_html(title: str, openapi_url: str) -> str:
    return f"""<!DOCTYPE html>
<html lang="en">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width, initial-scale=1">
  <title>{title} - Swagger UI</title>
  <link rel="stylesheet" href="https://cdn.jsdelivr.net/npm/swagger-ui-dist@5/swagger-ui.css">
</head>
<body>
  <div id="swagger-ui"></div>
  <script src="https://cdn.jsdelivr.net/npm/swagger-ui-dist@5/swagger-ui-bundle.js"></script>
  <script>
    window.ui = SwaggerUIBundle({{
      url: {msgspec.json.encode(openapi_url).decode()},
      dom_id: "#swagger-ui",
      deepLinking: true,
      presets: [SwaggerUIBundle.presets.apis, SwaggerUIBundle.SwaggerUIStandalonePreset],
      layout: "BaseLayout"
    }});
  </script>
</body>
</html>"""


def add_openapi_routes(app: Stoop) -> None:
    cache: list[bytes] = []
    openapi_url = app.openapi_url
    assert openapi_url is not None

    def openapi() -> Response:
        if not cache:
            cache.append(msgspec.json.encode(build_openapi(app)))
        return Response(cache[0], 200, media_type="application/json")

    app.add_route(openapi_url, openapi, ("GET",), include_in_schema=False, name="openapi")
    if app.docs_url:
        page = swagger_ui_html(app.title, openapi_url)

        def docs() -> Response:
            return HTMLResponse(page)

        app.add_route(app.docs_url, docs, ("GET",), include_in_schema=False, name="swagger_ui")

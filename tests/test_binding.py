import datetime
import enum
import uuid
from dataclasses import dataclass, field
from typing import Annotated

import msgspec
import pytest
from flpit.json import JsonDefaultHandling, JsonNamingPolicy, JsonSerializerOptions

from flpit.stoop import (
    Body,
    CancellationToken,
    Cookie,
    FromKeyedServices,
    FromServices,
    Header,
    JSONResponse,
    Query,
    Request,
    RequestValidationError,
    ServiceCollection,
    ServiceScope,
    Stoop,
)
from flpit.stoop.testing import TestServer


class Color(enum.Enum):
    RED = "red"
    BLUE = "blue"


@dataclass
class Address:
    street_name: str
    zip_code: str


@dataclass
class Person:
    first_name: str
    age: int
    tags: list[str] = field(default_factory=list)
    address: Address | None = None


class Point(msgspec.Struct):
    x: int
    y: int


class Greeter:
    def greet(self, name: str) -> str:
        return f"hi {name}"


@pytest.fixture
def client():
    services = ServiceCollection()
    services.add_singleton(Greeter)
    services.add_instance(str, "primary", key="db")
    app = Stoop(services=services)

    @app.get("/path/{item_id:int}/{name}")
    def path_params(item_id: int, name: str) -> dict:
        return {"item_id": item_id, "name": name}

    @app.get("/typed/{when}/{uid}/{color}")
    def typed(when: datetime.date, uid: uuid.UUID, color: Color) -> dict:
        return {"when": when.isoformat(), "uid": str(uid), "color": color.value}

    @app.get("/query")
    def query(
            q: str, limit: int = 10, flag: bool = False, ratio: float | None = None,
            ids: list[int] | None = None, color: Color = Color.RED,
            renamed: Annotated[str | None, Query(alias="other-name")] = None,
    ) -> dict:
        return {"q": q, "limit": limit, "flag": flag, "ratio": ratio, "ids": ids, "color": color.value,
                "renamed": renamed}

    @app.get("/headers")
    def headers(user_agent: str = Header(), x_trace: Annotated[list[int] | None, Header()] = None,
                session: str | None = Cookie(None)) -> dict:
        return {"ua": user_agent, "trace": x_trace, "session": session}

    @app.post("/person")
    async def create_person(person: Person) -> Person:
        person.age += 1
        return person

    @app.post("/people")
    def create_people(people: list[Person]) -> list[Person]:
        return people

    @app.post("/point")
    def point(p: Point) -> dict:
        return {"sum": p.x + p.y}

    @app.post("/raw")
    def raw(payload: dict) -> dict:
        return {"keys": sorted(payload)}

    @app.post("/explicit")
    def explicit(value: Annotated[int, Body()]) -> int:
        return value * 2

    @app.post("/optional-body")
    def optional_body(person: Person | None = None) -> dict:
        return {"present": person is not None}

    @app.get("/services")
    def services_endpoint(greeter: Greeter, scope: ServiceScope, db: Annotated[str, FromKeyedServices("db")],
                          explicit: Annotated[Greeter, FromServices()]) -> dict:
        return {"greeting": greeter.greet("bob"), "same": explicit is greeter,
                "scope": isinstance(scope, ServiceScope), "db": db}

    @app.get("/request")
    def with_request(request: Request, token: CancellationToken) -> dict:
        return {"method": request.method, "path": request.path, "cancellable": token.can_be_cancelled,
                "query": request.query}

    with TestServer(app) as test_server:
        c = test_server.create_client()
        yield c


def test_path_params_are_converted(client):
    assert client.get("/path/12/bob").json() == {"item_id": 12, "name": "bob"}


def test_path_types_date_uuid_enum(client):
    uid = uuid.uuid4()
    body = client.get(f"/typed/2026-11-23/{uid}/blue").json()
    assert body == {"when": "2026-11-23", "uid": str(uid), "color": "blue"}
    response = client.get(f"/typed/not-a-date/{uid}/green")
    assert response.status_code == 400
    assert list(response.json()["errors"]) == ["when", "color"]


def test_query_defaults_conversion_and_lists(client):
    body = client.get("/query?q=x").json()
    assert body == {"q": "x", "limit": 10, "flag": False, "ratio": None, "ids": None, "color": "red",
                    "renamed": None}
    body = client.get("/query", params={"q": "y", "limit": "5", "flag": "true", "ratio": "0.5",
                                         "ids": [1, 2, 3], "color": "blue", "other-name": "n"}).json()
    assert body == {"q": "y", "limit": 5, "flag": True, "ratio": 0.5, "ids": [1, 2, 3], "color": "blue",
                    "renamed": "n"}


def test_query_errors_are_collected(client):
    response = client.get("/query?limit=abc&flag=maybe&ids=1&ids=x")
    assert response.status_code == 400
    problem = response.json()
    assert response.headers["content-type"] == "application/problem+json"
    # ASP.NET Core ValidationProblemDetails shape: field name -> list of messages
    assert problem == {
        "type": "https://tools.ietf.org/html/rfc9110#section-15.5.1",
        "title": "One or more validation errors occurred.",
        "status": 400,
        "errors": {
            "q": ["Field required"],
            "limit": ["Input should be a valid integer"],
            "flag": ["Input should be a valid boolean"],
            "ids": ["Input should be a valid integer"],
        },
    }


def test_headers_and_cookies(client):
    body = client.get("/headers", headers={"User-Agent": "pytest", "X-Trace": "1, 2", "Cookie": "a=1; session=abc"}).json()
    assert body == {"ua": "pytest", "trace": [1, 2], "session": "abc"}
    response = client.get("/headers")
    assert response.status_code == 400
    assert list(response.json()["errors"]) == ["user-agent"]


def test_dataclass_body_uses_flpit_json_naming(client):
    response = client.post("/person", json={"firstName": "Ada", "age": 36, "address": {"streetName": "Main", "zipCode": "1"}})
    assert response.status_code == 200
    # flpit.json omits default-valued fields by default (JsonDefaultHandling.exclude)
    assert response.json() == {"firstName": "Ada", "age": 37, "address": {"streetName": "Main", "zipCode": "1"}}


def test_list_of_dataclasses_body(client):
    payload = [{"firstName": "A", "age": 1}, {"firstName": "B", "age": 2, "tags": ["x"]}]
    assert client.post("/people", json=payload).json() == [
        {"firstName": "A", "age": 1}, {"firstName": "B", "age": 2, "tags": ["x"]}]


def test_invalid_and_missing_body(client):
    response = client.post("/person", json={"firstName": "Ada", "age": "old"})
    assert response.status_code == 400
    assert list(response.json()["errors"]) == ["person"]
    response = client.post("/person", content=b"{not json", headers={"content-type": "application/json"})
    assert response.status_code == 400
    response = client.post("/person")
    assert response.status_code == 400
    assert response.json()["errors"] == {"person": ["Field required"]}
    assert client.post("/optional-body").json() == {"present": False}


@pytest.mark.parametrize("content_type", [None, "text/plain", "application/x-www-form-urlencoded", "multipart/form-data",
                                          "application/jsonp", "text/json"])
def test_json_body_needs_a_json_content_type(client, content_type):
    # CVE-2021-32677 (FastAPI): JSON read from text/plain skips the CORS preflight, so cookie auth becomes CSRF-able.
    headers = {"content-type": content_type} if content_type else {}
    response = client.post("/point", content=b'{"x": 2, "y": 3}', headers=headers)
    assert response.status_code == 415


@pytest.mark.parametrize("content_type", ["application/json", "Application/JSON; charset=utf-8",
                                          "application/merge-patch+json"])
def test_json_media_types_are_accepted(client, content_type):
    response = client.post("/point", content=b'{"x": 2, "y": 3}', headers={"content-type": content_type})
    assert response.json() == {"sum": 5}


@pytest.mark.parametrize("path", ["/raw", "/people", "/point"])
def test_json_nested_too_deeply_is_400_not_500(client, path):
    # The decoders run out of stack long before the body limit: 100,000 levels fit in 200 KB.
    nested = b"[" * 100_000 + b"]" * 100_000
    deep = {"/raw": b'{"a":' * 100_000 + b"1" + b"}" * 100_000, "/people": nested,
            "/point": b'{"x":' + nested + b',"y":1}'}[path]
    response = client.post(path, content=deep, headers={"content-type": "application/json"})
    assert response.status_code == 400


def test_struct_dict_and_explicit_scalar_body(client):
    assert client.post("/point", json={"x": 2, "y": 3}).json() == {"sum": 5}
    assert client.post("/raw", json={"b": 1, "a": 2}).json() == {"keys": ["a", "b"]}
    assert client.post("/explicit", content=b"21", headers={"content-type": "application/json"}).json() == 42


def test_services_are_injected(client):
    assert client.get("/services").json() == {"greeting": "hi bob", "same": True, "scope": True, "db": "primary"}


def test_request_and_token_injection(client):
    assert client.get("/request?a=1&a=2").json() == {
        "method": "GET", "path": "/request", "cancellable": True, "query": {"a": ["1", "2"]}}


def test_json_options_are_configurable():
    app = Stoop(json_options=JsonSerializerOptions(
        naming_policy=JsonNamingPolicy.none, default_handling=JsonDefaultHandling.include))

    @app.post("/p")
    def echo(person: Person) -> Person:
        return person

    with TestServer(app) as test_server:
        client = test_server.create_client()
        assert client.post("/p", json={"first_name": "x", "age": 1}).json() == {
            "first_name": "x", "age": 1, "tags": [], "address": None}


def test_two_body_parameters_rejected():
    app = Stoop()

    @app.post("/x")
    def bad(a: Person, b: Point):
        return None

    with pytest.raises(TypeError, match="only one body"):
        app.startup()


def test_validation_details_stay_available_for_custom_handlers():
    app = Stoop()

    @app.exception_handler(RequestValidationError)
    def custom(request, error):
        return JSONResponse({"details": [{"loc": d["loc"], "type": d["type"]} for d in error.details]}, 400)

    @app.get("/n")
    def n(count: int, page: int = 1) -> dict:
        return {}

    with TestServer(app) as test_server:
        client = test_server.create_client()
        assert client.get("/n?page=x").json() == {"details": [
            {"loc": ["query", "count"], "type": "missing"},
            {"loc": ["query", "page"], "type": "type_error"},
        ]}

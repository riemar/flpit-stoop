import pytest

from flpit.stoop import (
    DEFAULT_MAX_BODY_SIZE,
    UNLIMITED,
    PayloadTooLargeError,
    Request,
    Router,
    Stoop,
)
from flpit.stoop.testing import TestServer


def build(**app_options) -> Stoop:
    app = Stoop(**app_options)

    @app.post("/echo")
    async def echo(request: Request) -> dict:
        return {"size": len(await request.body())}

    @app.post("/json")
    def json_body(payload: dict) -> dict:
        return {"keys": len(payload)}

    @app.post("/small", max_body_size=10)
    async def small(request: Request) -> dict:
        return {"size": len(await request.body())}

    @app.post("/unlimited", max_body_size=UNLIMITED)
    async def unlimited(request: Request) -> dict:
        return {"size": len(await request.body())}

    @app.post("/stream")
    async def stream(request: Request) -> dict:
        total = 0
        async for chunk in request.stream():
            total += len(chunk)
        return {"size": total}

    uploads = Router("/uploads", max_body_size=100)

    @uploads.post("/")
    async def upload(request: Request) -> dict:
        return {"size": len(await request.body())}

    @uploads.post("/big", max_body_size=1000)
    async def upload_big(request: Request) -> dict:
        return {"size": len(await request.body())}

    app.include_router(uploads)
    return app


def test_default_is_30_mb():
    assert DEFAULT_MAX_BODY_SIZE == 30 * 1024 * 1024
    assert Stoop().max_body_size == DEFAULT_MAX_BODY_SIZE


@pytest.mark.parametrize("chunked", [False, True], ids=["content-length", "chunked"])
def test_app_limit(chunked):
    with TestServer(build(max_body_size=1000)) as test_server:
        client = test_server.create_client()
        assert client.post("/echo", content=b"x" * 1000, chunked=chunked).json() == {"size": 1000}
        response = client.post("/echo", content=b"x" * 1001, chunked=chunked)
        assert response.status_code == 413
        problem = response.json()
        assert problem["status"] == 413 and problem["limit"] == 1000
        assert response.headers["content-type"] == "application/problem+json"
        assert response.headers["connection"] == "close"


@pytest.mark.parametrize("chunked", [False, True], ids=["content-length", "chunked"])
def test_limit_applies_to_bound_bodies_and_streams(chunked):
    with TestServer(build(max_body_size=1000)) as test_server:
        client = test_server.create_client()
        big_json = b'{"a":"' + b"x" * 2000 + b'"}'
        assert client.post("/json", content=big_json, chunked=chunked).status_code == 413
        assert client.post("/stream", content=b"x" * 900, chunked=chunked).json() == {"size": 900}
        assert client.post("/stream", content=b"x" * 9000, chunked=chunked).status_code == 413


def test_route_and_group_overrides():
    with TestServer(build(max_body_size=1000)) as test_server:
        client = test_server.create_client()
        assert client.post("/small", content=b"x" * 10).status_code == 200
        assert client.post("/small", content=b"x" * 11).status_code == 413
        assert client.post("/unlimited", content=b"x" * 5000).json() == {"size": 5000}
        assert client.post("/uploads", content=b"x" * 100).status_code == 200
        assert client.post("/uploads", content=b"x" * 101).status_code == 413
        assert client.post("/uploads/big", content=b"x" * 1000).status_code == 200  # route beats group


def test_app_can_disable_the_limit():
    with TestServer(build(max_body_size=UNLIMITED)) as test_server:
        client = test_server.create_client()
        assert client.post("/echo", content=b"x" * 5000, chunked=True).json() == {"size": 5000}
        assert client.post("/small", content=b"x" * 11).status_code == 413  # routes still apply their own


def test_limit_is_changeable_before_startup():
    app = build()
    app.max_body_size = 5
    with TestServer(app) as test_server:
        client = test_server.create_client()
        assert client.post("/echo", content=b"123456").status_code == 413


def test_invalid_content_length_is_400():
    with TestServer(build()) as test_server:
        client = test_server.create_client()
        assert client.post("/echo", headers={"content-length": "abc"}).status_code == 400


def test_payload_too_large_error_is_an_http_exception():
    error = PayloadTooLargeError(5)
    assert error.status_code == 413 and error.limit == 5

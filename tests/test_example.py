import importlib
import sys
import time
from pathlib import Path

import pytest

from flpit.stoop.testing import TestServer

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))


@pytest.fixture
def example():
    module = importlib.import_module("examples.todo_app")
    module = importlib.reload(module)  # fresh app and container per test
    with TestServer(module.app) as test_server:
        client = test_server.create_client()
        yield module, client


def test_todo_crud_through_decorated_and_intercepted_repository(example):
    module, client = example
    created = client.post("/todos", json={"title": "write tests", "tags": ["dev"]})
    assert created.status_code == 201
    assert created.json() == {"todoId": 1, "title": "write tests", "tags": ["dev"]}
    client.post("/todos", json={"title": "ship it"})
    assert client.post("/todos/1/complete").json()["done"] is True
    assert client.post("/todos/99/complete").status_code == 404
    assert [t["todoId"] for t in client.get("/todos?done=false").json()] == [2]
    assert [t["todoId"] for t in client.get("/todos", params={"tag": "dev"}).json()] == [1]
    assert client.get("/todos/2").json()["title"] == "ship it"
    assert client.get("/todos/3").status_code == 404
    assert client.post("/todos", json={"title": "  "}).status_code == 400
    assert client.get("/audit").json() == ["added 1", "added 2", "completed 1", "completed 99"]

    repo = module.app.services.get(module.TodoRepository)
    assert type(repo).__name__ == "TodoRepositoryProxy"
    assert isinstance(repo, module.TodoRepository)
    assert isinstance(repo._target, module.AuditingTodoRepository)
    assert isinstance(repo._target.inner, module.InMemoryTodoRepository)


def test_report_is_cancelled_by_disconnect(example, monkeypatch):
    module, client = example
    for i in range(50):
        client.post("/todos", json={"title": f"t{i}"})
    # The report reads the todos once to walk them and once more for its result. Count the reads: a report that
    # stopped at the disconnect never gets to the second one.
    reads = []
    real_all = module.InMemoryTodoRepository.all
    monkeypatch.setattr(module.InMemoryTodoRepository, "all", lambda self: reads.append(1) or real_all(self))
    call = client.start("GET", "/todos/report")
    time.sleep(0.05)
    call.disconnect()
    assert client.server.wait_idle()
    assert len(reads) == 1


def test_events_health_openapi(example):
    module, client = example
    client.post("/todos", json={"title": "a"})
    events = client.get("/todos/events")
    assert events.text == 'event: todo\nid: 1\ndata: {"todoId":1,"title":"a"}\n\n'
    assert client.get("/healthz").json()["status"] == "Healthy"
    doc = client.get("/openapi.json").json()
    assert "/todos/{todo_id}" in doc["paths"] and doc["info"]["title"] == "Todo API"
    assert client.get("/todos", headers={"Origin": "https://x"}).headers["access-control-allow-origin"] == "*"


def test_side_by_side_stoop_app_passes_the_shared_check():
    # examples/side_by_side/check.py is the contract all three versions (ASP.NET Core, FastAPI, stoop) pass.
    from flpit.stoop.server import Server

    app = importlib.reload(importlib.import_module("examples.side_by_side.stoop_app")).app
    check = importlib.import_module("examples.side_by_side.check")
    host = Server(app, port=0, runtime_threads=1).start()
    try:
        check.main(f"http://127.0.0.1:{host.port}")
    finally:
        host.stop()

"""A small but complete stoop application.

Run it (loop-free Granian host):

    uv run stoop run examples.todo_app:app --port 8000
    # Swagger UI: http://127.0.0.1:8000/docs

or through the stock Granian CLI (standard RSGI):

    uv run granian --interface rsgi examples.todo_app:app
"""
import abc
import itertools
import logging
import time
from dataclasses import dataclass, field
from typing import Annotated

from flpit import flp
from flpit.stoop import (
    BackgroundService,
    CancellationToken,
    ConcurrencyLimiter,
    CORSMiddleware,
    EventStreamResponse,
    HealthCheckResult,
    HTTPException,
    Invocation,
    OperationCanceledError,
    Query,
    Request,
    Results,
    Router,
    ServerSentEvent,
    ServiceCollection,
    Stoop,
    Task,
    WebSocket,
)

log = logging.getLogger("todo")


# -- domain -----------------------------------------------------------------------

@dataclass
class Todo:
    todo_id: int
    title: str
    done: bool = False
    tags: list[str] = field(default_factory=list)


@dataclass
class NewTodo:
    title: str
    tags: list[str] = field(default_factory=list)


class TodoRepository(abc.ABC):
    @abc.abstractmethod
    def all(self) -> list[Todo]: ...

    @abc.abstractmethod
    def get(self, todo_id: int) -> Todo | None: ...

    @abc.abstractmethod
    def add(self, new: NewTodo) -> Todo: ...

    @abc.abstractmethod
    def complete(self, todo_id: int) -> Todo | None: ...


class InMemoryTodoRepository(TodoRepository):
    def __init__(self) -> None:
        self._ids = itertools.count(1)
        self._items: dict[int, Todo] = {}

    def all(self) -> list[Todo]:
        return list(self._items.values())

    def get(self, todo_id: int) -> Todo | None:
        return self._items.get(todo_id)

    def add(self, new: NewTodo) -> Todo:
        todo = Todo(next(self._ids), new.title, tags=list(new.tags))
        self._items[todo.todo_id] = todo
        return todo

    def complete(self, todo_id: int) -> Todo | None:
        todo = self._items.get(todo_id)
        if todo is not None:
            todo.done = True
        return todo


class AuditingTodoRepository(TodoRepository):
    """Decorator: same interface, wraps whatever implementation is registered."""

    def __init__(self, inner: TodoRepository, audit: "AuditLog") -> None:
        self.inner = inner
        self.audit = audit

    def all(self) -> list[Todo]:
        return self.inner.all()

    def get(self, todo_id: int) -> Todo | None:
        return self.inner.get(todo_id)

    def add(self, new: NewTodo) -> Todo:
        todo = self.inner.add(new)
        self.audit.entries.append(f"added {todo.todo_id}")
        return todo

    def complete(self, todo_id: int) -> Todo | None:
        self.audit.entries.append(f"completed {todo_id}")
        return self.inner.complete(todo_id)


class AuditLog:
    def __init__(self) -> None:
        self.entries: list[str] = []


class TimingInterceptor:
    """Dispatch-proxy interceptor: wraps every repository call."""

    def __init__(self, audit: AuditLog) -> None:
        self.audit = audit

    def intercept(self, invocation: Invocation):
        started = time.perf_counter()
        try:
            return invocation.proceed()
        finally:
            log.debug("%s took %.3fms", invocation.method_name, (time.perf_counter() - started) * 1000)


class RequestInfo:
    """Scoped: one per request, disposed after the response."""

    def __init__(self) -> None:
        self.started = time.perf_counter()


class Janitor(BackgroundService):
    """Hosted service: runs for the lifetime of the app on the flpit runtime."""

    def __init__(self, audit: AuditLog) -> None:
        super().__init__()
        self.audit = audit
        self.ticks = 0

    async def execute(self, stopping_token: CancellationToken) -> None:
        try:
            while True:
                await Task.delay(60, token=stopping_token)
                self.ticks += 1
        except OperationCanceledError:
            pass


# -- composition --------------------------------------------------------------------

services = ServiceCollection()
services.add_singleton(AuditLog)
services.add_singleton(TodoRepository, InMemoryTodoRepository)
services.decorate(TodoRepository, AuditingTodoRepository)
services.intercept(TodoRepository, TimingInterceptor)
services.add_scoped(RequestInfo)

app = Stoop(title="Todo API", version="1.0.0", services=services)
app.add_middleware(CORSMiddleware, allow_origins=["*"])
app.add_middleware(ConcurrencyLimiter, max_concurrent=256, queue_timeout=1.0)
app.add_hosted_service(Janitor)
app.add_health_check("repository", lambda: HealthCheckResult.healthy())
app.map_health_checks("/healthz")

todos = Router("/todos", tags=["todos"])


@todos.get("/")
def list_todos(
        done: bool | None = None,
        tag: Annotated[str | None, Query(description="only todos with this tag")] = None,
        limit: int = 50,
        repo: TodoRepository = None,  # injected: the type is registered
) -> list[Todo]:
    query = flp.it(repo.all())
    if done is not None:
        query = query.where(lambda t: t.done == done)
    if tag is not None:
        query = query.where(lambda t: tag in t.tags)
    return query.order_by(lambda t: t.todo_id).take(limit).to_list()


@todos.get("/{todo_id:int}")
def get_todo(todo_id: int, repo: TodoRepository) -> Todo:
    todo = repo.get(todo_id)
    if todo is None:
        raise HTTPException(404, f"todo {todo_id} not found")
    return todo


@todos.post("/", status_code=201)
async def create_todo(new: NewTodo, repo: TodoRepository, info: RequestInfo) -> Todo:
    if not new.title.strip():
        raise HTTPException(400, "title must not be empty")
    return repo.add(new)


@todos.post("/{todo_id:int}/complete")
def complete_todo(todo_id: int, repo: TodoRepository):
    todo = repo.complete(todo_id)
    return todo if todo is not None else Results.not_found(f"todo {todo_id} not found")


@todos.get("/report", timeout=5.0)
async def slow_report(token: CancellationToken, repo: TodoRepository) -> dict:
    """Cooperatively cancelled when the client disconnects or after 5 seconds (504)."""
    total = 0
    for todo in repo.all():
        await Task.delay(0.01, token=token)  # pretend each item is expensive
        total += len(todo.title)
    return {"items": len(repo.all()), "characters": total}


@todos.get("/events")
def todo_events(repo: TodoRepository, request: Request):
    async def events():
        for todo in repo.all():
            yield ServerSentEvent(todo, event="todo", id=str(todo.todo_id))
            await Task.delay(0.01, token=request.cancellation_token)
    return EventStreamResponse(events())


app.include_router(todos)


@app.get("/audit", tags=["admin"])
def audit(log: AuditLog) -> list[str]:
    return log.entries


@app.websocket("/ws/echo")
async def echo(socket: WebSocket):
    await socket.accept()
    async for message in socket:
        await socket.send_json({"echo": message})

"""Per-loop services: asyncio clients one per bridge loop, PerLoop[T] in singletons, Loop[T] in functions."""
from __future__ import annotations

import asyncio
import select
import time
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor

import pytest
from flpit.asyncio_bridge import Loop, PerLoop, injected
from flpit.task import CancellationToken, Task, asyncio_task

from flpit import asyncio_bridge
from flpit.stoop import ServiceCollection, Stoop
from flpit.stoop.di import Lifetime, ScopeValidationError
from flpit.stoop.testing import TestServer

BACKENDS = ["strands", "threads"] if hasattr(select, "epoll") else ["threads"]


@pytest.fixture(params=BACKENDS, autouse=True)
def backend(request: pytest.FixtureRequest) -> Iterator[str]:
    asyncio_bridge.shutdown()
    asyncio_bridge.configure(loops=2, backend=request.param)
    AsyncClient.created = []
    yield str(request.param)
    asyncio_bridge.shutdown()
    asyncio_bridge.configure(loops=None, backend=asyncio_bridge._DEFAULT_BACKEND)
    asyncio_bridge._providers.clear()
    for leftover in list(asyncio_bridge._warm_per_loops):  # providers a test did not close
        leftover.close()


class Settings:
    base = "https://api.example"


class AsyncClient:
    """Stands in for httpx.AsyncClient: bound to the loop it was created on."""

    created: list[AsyncClient] = []

    def __init__(self, settings: Settings) -> None:
        self.settings = settings
        self.loop = asyncio.get_running_loop()
        self.closed = False
        AsyncClient.created.append(self)

    async def get(self, path: str) -> str:
        assert asyncio.get_running_loop() is self.loop, "used on a foreign loop"
        await asyncio.sleep(0.001)
        return f"{self.settings.base}{path}"

    async def aclose(self) -> None:
        assert asyncio.get_running_loop() is self.loop
        self.closed = True


class GitHubApi:  # singleton
    def __init__(self, clients: PerLoop[AsyncClient]) -> None:
        self._clients = clients

    @asyncio_task
    async def repo(self, name: str) -> str:
        return await self._clients.current.get(f"/repos/{name}")


class Captive:  # singleton holding a per-loop client: rejected
    def __init__(self, client: AsyncClient) -> None:
        self.client = client


class RepoService:  # per loop: may hold the instance itself
    def __init__(self, client: AsyncClient, settings: Settings) -> None:
        self.client = client

    async def repo(self, name: str) -> str:
        return await self.client.get(f"/repos/{name}")


def services(*, warm: bool = False) -> ServiceCollection:
    return (ServiceCollection()
            .add_singleton(Settings)
            .add_per_loop(AsyncClient, warm=warm)
            .add_singleton(GitHubApi))


def test_a_singleton_reads_the_current_loops_instance() -> None:
    provider = services().build_provider()
    api = provider.get(GitHubApi)
    assert provider.get(GitHubApi) is api
    results = Task.when_all(*[api.repo(str(i)) for i in range(40)]).result()
    assert results == [f"https://api.example/repos/{i}" for i in range(40)]
    assert 1 <= len(AsyncClient.created) <= 2  # one per loop, not per call
    provider.close()
    assert all(c.closed for c in AsyncClient.created)  # closed on their loops with the provider


def test_a_singleton_taking_the_instance_itself_is_rejected() -> None:
    collection = services().add_singleton(Captive)
    with pytest.raises(ScopeValidationError, match=r"PerLoop\[AsyncClient\]"):
        collection.build_provider()


@pytest.mark.parametrize("lifetime", ["scoped", "transient"])
def test_scoped_and_transient_services_taking_the_instance_are_rejected(lifetime: str) -> None:
    collection = services()
    getattr(collection, f"add_{lifetime}")(Captive)
    with pytest.raises(ScopeValidationError, match="per-loop"):
        collection.build_provider()


def test_perloop_of_a_type_not_registered_per_loop_is_rejected() -> None:
    collection = ServiceCollection().add_singleton(Settings).add_singleton(AsyncClient).add_singleton(GitHubApi)
    with pytest.raises(ScopeValidationError, match="add_per_loop"):
        collection.build_provider()


def test_a_per_loop_service_may_take_per_loop_instances_and_singletons() -> None:
    provider = services().add_per_loop(RepoService).build_provider()

    @asyncio_task
    async def call() -> tuple[str, bool]:
        service = provider.get(RepoService)
        return await service.repo("x"), service.client is provider.get(AsyncClient)

    assert Task.when_all(*[call() for _ in range(20)]).result() == [("https://api.example/repos/x", True)] * 20


class Request:
    pass


class Holder:
    def __init__(self, request: Request) -> None:
        pass


def test_a_per_loop_service_taking_a_scoped_one_is_rejected() -> None:
    collection = ServiceCollection().add_scoped(Request).add_per_loop(Holder)
    with pytest.raises(ScopeValidationError, match="captive"):
        collection.build_provider()


def test_resolving_the_instance_outside_asyncio_code_says_why() -> None:
    provider = services().build_provider()
    with pytest.raises(RuntimeError, match="asyncio event loop"):
        provider.get(AsyncClient)


def test_the_lifetime_is_reported() -> None:
    collection = services()
    assert [d.lifetime for d in collection] == [Lifetime.SINGLETON, Lifetime.PER_LOOP, Lifetime.SINGLETON]


def test_warm_instances_exist_before_the_first_call() -> None:
    async def make(settings: Settings) -> AsyncClient:  # an async factory: .current needs warm loops
        await asyncio.sleep(0.01)
        return AsyncClient(settings)

    provider = (ServiceCollection().add_singleton(Settings)
                .add_per_loop(AsyncClient, factory=lambda scope: make(scope.get(Settings)), warm=True)
                .add_singleton(GitHubApi)
                .build_provider())
    api = provider.get(GitHubApi)
    assert Task.when_all(*[api.repo("w") for _ in range(20)]).result() == ["https://api.example/repos/w"] * 20


def test_handlers_under_parallel_load_and_loop_parameters() -> None:
    app = Stoop(services=services(warm=True))

    @asyncio_task
    async def direct(name: str, client: Loop[AsyncClient] = injected) -> str:
        return await client.get(f"/direct/{name}")

    @app.get("/repo/{name}")
    async def repo(name: str, api: GitHubApi) -> dict[str, str]:
        return {"url": await api.repo(name)}

    @app.get("/direct/{name}")
    async def direct_route(name: str) -> dict[str, str]:
        return {"url": await direct(name)}

    with TestServer(app) as test_server, ThreadPoolExecutor(16) as pool:
        client = test_server.create_client()
        urls = list(pool.map(lambda i: client.get(f"/repo/{i}").json()["url"], range(200)))
        assert urls == [f"https://api.example/repos/{i}" for i in range(200)]
        assert client.get("/direct/d").json() == {"url": "https://api.example/direct/d"}
        made = list(AsyncClient.created)
        assert 1 <= len(made) <= 2
    assert all(c.closed for c in made)  # the app's shutdown closed them
    assert AsyncClient not in asyncio_bridge._providers  # and withdrew them from Loop[T] parameters


class SlowApi:  # singleton
    def __init__(self, clients: PerLoop[AsyncClient]) -> None:
        self._clients = clients
        self.events: list[str] = []

    @asyncio_task
    async def slow(self, token: CancellationToken) -> str:
        client = self._clients.current
        try:
            await asyncio.sleep(30)
            return await client.get("/never")
        except asyncio.CancelledError:
            self.events.append("asyncio side cancelled")
            raise


def test_a_client_disconnect_cancels_the_asyncio_side() -> None:
    app = Stoop(services=services(warm=True).add_singleton(SlowApi))

    @app.get("/slow")
    async def slow(api: SlowApi, token: CancellationToken) -> dict[str, str]:
        return {"result": await api.slow(token)}

    with TestServer(app) as test_server:
        client = test_server.create_client()
        call = client.start("GET", "/slow")
        time.sleep(0.05)
        assert not call.done
        call.disconnect()
        assert call.wait().status_code == 499
        api = app.services.get(SlowApi)
        deadline = time.monotonic() + 5
        while not api.events and time.monotonic() < deadline:
            time.sleep(0.01)
        assert api.events == ["asyncio side cancelled"]


class CountingClient(AsyncClient):  # decorator: wraps the per-loop client, keeps its lifetime
    def __init__(self, inner: AsyncClient) -> None:
        self.inner = inner
        self.loop = inner.loop
        self.calls = 0

    async def get(self, path: str) -> str:
        self.calls += 1
        return await self.inner.get(path)


def test_a_decorated_per_loop_service_stays_per_loop() -> None:
    provider = services().decorate(AsyncClient, CountingClient).build_provider()
    api = provider.get(GitHubApi)
    assert Task.when_all(*[api.repo("d") for _ in range(20)]).result() == ["https://api.example/repos/d"] * 20

    @asyncio_task
    async def current() -> AsyncClient:
        return provider.get(AsyncClient)

    wrappers = {id(w): w for w in Task.when_all(*[current() for _ in range(20)]).result()}.values()
    assert all(isinstance(w, CountingClient) and w.loop is w.inner.loop for w in wrappers)
    assert sum(w.calls for w in wrappers) == 20
    provider.close()

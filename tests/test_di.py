import abc
import threading
import time
from typing import Annotated, Protocol, runtime_checkable

import pytest
from flpit.task import Task

from flpit.stoop.di import (
    CircularDependencyError,
    FromKeyedServices,
    Invocation,
    Lifetime,
    ScopeValidationError,
    ServiceCollection,
    ServiceDescriptor,
    ServiceNotFoundError,
    ServiceProvider,
    ServiceScope,
    create_proxy,
)


class Clock(abc.ABC):
    @abc.abstractmethod
    def now(self) -> int: ...


class FixedClock(Clock):
    def now(self) -> int:
        return 42


class Repo(abc.ABC):
    @abc.abstractmethod
    def get(self, key: str) -> str: ...

    @abc.abstractmethod
    async def get_async(self, key: str) -> str: ...


class MemoryRepo(Repo):
    created = 0

    def __init__(self, clock: Clock) -> None:
        MemoryRepo.created += 1
        self.clock = clock
        self.calls: list[str] = []

    def get(self, key: str) -> str:
        self.calls.append(key)
        return f"{key}@{self.clock.now()}"

    async def get_async(self, key: str) -> str:
        return self.get(key)


class CachingRepo(Repo):
    def __init__(self, inner: Repo, clock: Clock) -> None:
        self.inner = inner
        self.cache: dict[str, str] = {}

    def get(self, key: str) -> str:
        if key not in self.cache:
            self.cache[key] = self.inner.get(key)
        return self.cache[key]

    async def get_async(self, key: str) -> str:
        return self.get(key)


class UpperRepo(Repo):
    def __init__(self, inner: Repo) -> None:
        self.inner = inner

    def get(self, key: str) -> str:
        return self.inner.get(key).upper()

    async def get_async(self, key: str) -> str:
        return (await self.inner.get_async(key)).upper()


def provider_with(*register) -> ServiceProvider:
    services = ServiceCollection()
    for fn in register:
        fn(services)
    return services.build_provider()


# -- lifetimes --------------------------------------------------------------

def test_singleton_is_shared_across_scopes():
    sp = provider_with(lambda s: s.add_singleton(Clock, FixedClock))
    with sp.create_scope() as a, sp.create_scope() as b:
        assert a.get(Clock) is b.get(Clock) is sp.get(Clock)


def test_scoped_is_per_scope():
    sp = provider_with(lambda s: s.add_singleton(Clock, FixedClock), lambda s: s.add_scoped(Repo, MemoryRepo))
    with sp.create_scope() as a, sp.create_scope() as b:
        assert a.get(Repo) is a.get(Repo)
        assert a.get(Repo) is not b.get(Repo)
        assert a.get(Repo).clock is b.get(Repo).clock


def test_transient_is_new_every_time():
    sp = provider_with(lambda s: s.add_transient(Clock, FixedClock))
    assert sp.get(Clock) is not sp.get(Clock)


def test_scoped_from_root_is_rejected():
    sp = provider_with(lambda s: s.add_singleton(Clock, FixedClock), lambda s: s.add_scoped(Repo, MemoryRepo))
    with pytest.raises(ScopeValidationError):
        sp.get(Repo)


def test_factory_and_instance_registrations():
    clock = FixedClock()
    sp = provider_with(
        lambda s: s.add_instance(Clock, clock),
        lambda s: s.add_singleton(str, factory=lambda scope: f"now={scope.get(Clock).now()}"),
        lambda s: s.add_transient(int, factory=lambda: 7),
    )
    assert sp.get(Clock) is clock
    assert sp.get(str) == "now=42"
    assert sp.get(int) == 7


def test_last_registration_wins_and_get_all_returns_all():
    class A(FixedClock): ...
    class B(FixedClock): ...
    sp = provider_with(lambda s: s.add_singleton(Clock, A), lambda s: s.add_singleton(Clock, B))
    assert type(sp.get(Clock)) is B
    assert [type(c) for c in sp.get_all(Clock)] == [A, B]


def test_list_dependency_and_optional_dependency():
    class Plugin: ...
    class P1(Plugin): ...
    class P2(Plugin): ...

    class Host:
        def __init__(self, plugins: list[Plugin], clock: Clock | None = None, name: str = "host") -> None:
            self.plugins, self.clock, self.name = plugins, clock, name

    sp = provider_with(
        lambda s: s.add_transient(Plugin, P1), lambda s: s.add_transient(Plugin, P2), lambda s: s.add_singleton(Host)
    )
    host = sp.get(Host)
    assert [type(p) for p in host.plugins] == [P1, P2]
    assert host.clock is None
    assert host.name == "host"


def test_keyed_services():
    class Cache:
        def __init__(self, name: str) -> None:
            self.name = name

    class Consumer:
        def __init__(self, fast: Annotated[Cache, FromKeyedServices("fast")],
                     slow: Annotated[Cache, FromKeyedServices("slow")]) -> None:
            self.fast, self.slow = fast, slow

    sp = provider_with(
        lambda s: s.add_singleton(Cache, factory=lambda: Cache("fast"), key="fast"),
        lambda s: s.add_singleton(Cache, factory=lambda: Cache("slow"), key="slow"),
        lambda s: s.add_transient(Consumer),
    )
    consumer = sp.get(Consumer)
    assert (consumer.fast.name, consumer.slow.name) == ("fast", "slow")
    assert sp.get(Cache, "fast") is consumer.fast
    with pytest.raises(ServiceNotFoundError):
        sp.get(Cache)


def test_provider_and_scope_are_injectable():
    class NeedsScope:
        def __init__(self, scope: ServiceScope) -> None:
            self.scope = scope

    sp = provider_with(lambda s: s.add_scoped(NeedsScope))
    with sp.create_scope() as scope:
        assert scope.get(NeedsScope).scope is scope


def test_try_add_replace_remove():
    services = ServiceCollection()
    services.add_singleton(Clock, FixedClock)
    assert not services.try_add(ServiceDescriptor(Clock, Lifetime.SINGLETON, implementation_type=FixedClock))
    assert services.try_add(ServiceDescriptor(int, Lifetime.SINGLETON, factory=lambda: 1))

    class Other(FixedClock):
        def now(self) -> int:
            return 1

    services.replace(ServiceDescriptor(Clock, Lifetime.SINGLETON, implementation_type=Other))
    assert services.build_provider().get(Clock).now() == 1
    services.remove_all(Clock)
    assert Clock not in services


# -- validation -------------------------------------------------------------

def test_missing_dependency_fails_on_build():
    services = ServiceCollection().add_singleton(Repo, MemoryRepo)
    with pytest.raises(ServiceNotFoundError, match="Clock"):
        services.build_provider()


def test_cycle_detection():
    class A:
        def __init__(self, b: "B") -> None: ...

    class B:
        def __init__(self, a: "A") -> None: ...

    globals()["A"], globals()["B"] = A, B
    try:
        with pytest.raises(CircularDependencyError):
            ServiceCollection().add_transient(A).add_transient(B).build_provider()
    finally:
        del globals()["A"], globals()["B"]


def test_captive_dependency_detection():
    class Single:
        def __init__(self, repo: Repo) -> None: ...

    services = (ServiceCollection().add_singleton(Clock, FixedClock).add_scoped(Repo, MemoryRepo)
                .add_singleton(Single))
    with pytest.raises(ScopeValidationError, match="captive"):
        services.build_provider()
    # validation can be turned off
    services.build_provider(validate=False)


# -- decorate (proxying by wrapping) ------------------------------------------

def test_decorate_wraps_registered_implementation():
    MemoryRepo.created = 0
    sp = provider_with(
        lambda s: s.add_singleton(Clock, FixedClock),
        lambda s: s.add_scoped(Repo, MemoryRepo),
        lambda s: s.decorate(Repo, CachingRepo),
    )
    with sp.create_scope() as scope:
        repo = scope.get(Repo)
        assert isinstance(repo, CachingRepo)
        assert isinstance(repo.inner, MemoryRepo)
        assert repo.get("a") == "a@42"
        assert repo.get("a") == "a@42"
        assert repo.inner.calls == ["a"]
        assert scope.get(Repo) is repo  # keeps the scoped lifetime
    assert MemoryRepo.created == 1


def test_decorations_stack_in_order():
    sp = provider_with(
        lambda s: s.add_singleton(Clock, FixedClock),
        lambda s: s.add_singleton(Repo, MemoryRepo),
        lambda s: s.decorate(Repo, CachingRepo),
        lambda s: s.decorate(Repo, UpperRepo),
    )
    repo = sp.get(Repo)
    assert isinstance(repo, UpperRepo) and isinstance(repo.inner, CachingRepo)
    assert isinstance(repo.inner.inner, MemoryRepo)
    assert repo.get("k") == "K@42"


def test_decorate_with_factory_function():
    sp = provider_with(
        lambda s: s.add_singleton(Clock, FixedClock),
        lambda s: s.add_transient(Repo, MemoryRepo),
        lambda s: s.decorate(Repo, lambda inner, scope: UpperRepo(inner)),
    )
    assert sp.get(Repo).get("x") == "X@42"


def test_decorate_unregistered_or_without_inner_parameter_fails():
    with pytest.raises(ServiceNotFoundError):
        ServiceCollection().decorate(Repo, CachingRepo)

    class NotADecorator(Repo):
        def __init__(self, clock: Clock) -> None: ...

        def get(self, key: str) -> str:
            return key

        async def get_async(self, key: str) -> str:
            return key

    services = (ServiceCollection().add_singleton(Clock, FixedClock).add_singleton(Repo, MemoryRepo)
                .decorate(Repo, NotADecorator))
    with pytest.raises(Exception, match="decorator"):
        services.build_provider()


# -- intercept (dispatch proxy) -----------------------------------------------

class RecordingInterceptor:
    def __init__(self) -> None:
        self.seen: list[tuple[str, tuple]] = []

    def intercept(self, invocation: Invocation):
        self.seen.append((invocation.method_name, invocation.args))
        return invocation.proceed()


def test_intercept_creates_proxy_of_the_service_type():
    recorder = RecordingInterceptor()
    sp = provider_with(
        lambda s: s.add_singleton(Clock, FixedClock),
        lambda s: s.add_singleton(Repo, MemoryRepo),
        lambda s: s.intercept(Repo, recorder),
    )
    repo = sp.get(Repo)
    assert isinstance(repo, Repo)
    assert type(repo).__name__ == "RepoProxy"
    assert repo.get("a") == "a@42"
    assert recorder.seen == [("get", ("a",))]
    assert repo.clock.now() == 42  # non-method attributes are forwarded


def test_interceptors_chain_and_can_short_circuit_and_wrap_async():
    order: list[str] = []

    def outer(invocation: Invocation):
        order.append("outer")
        if invocation.args == ("blocked",):
            return "nope"
        return invocation.proceed()

    async def timing(invocation: Invocation):
        order.append("async-before")
        result = await invocation.proceed()
        order.append("async-after")
        return f"<{result}>"

    def inner(invocation: Invocation):
        order.append("inner")
        if invocation.is_async:
            return timing(invocation)
        return invocation.proceed()

    sp = provider_with(
        lambda s: s.add_singleton(Clock, FixedClock),
        lambda s: s.add_singleton(Repo, MemoryRepo),
        lambda s: s.intercept(Repo, outer, inner),
    )
    repo = sp.get(Repo)
    assert repo.get("blocked") == "nope"
    assert order == ["outer"]
    order.clear()
    assert repo.get("a") == "a@42"
    assert order == ["outer", "inner"]
    order.clear()
    assert Task.run(repo.get_async, "b").result() == "<b@42>"
    assert order == ["outer", "inner", "async-before", "async-after"]


def test_interceptor_types_are_built_through_the_container():
    class AuditInterceptor:
        def __init__(self, clock: Clock) -> None:
            self.clock = clock

        def intercept(self, invocation: Invocation):
            return f"{invocation.proceed()}|audited@{self.clock.now()}"

    sp = provider_with(
        lambda s: s.add_singleton(Clock, FixedClock),
        lambda s: s.add_singleton(Repo, MemoryRepo),
        lambda s: s.intercept(Repo, AuditInterceptor),
    )
    assert sp.get(Repo).get("z") == "z@42|audited@42"


def test_decorate_and_intercept_compose():
    recorder = RecordingInterceptor()
    sp = provider_with(
        lambda s: s.add_singleton(Clock, FixedClock),
        lambda s: s.add_singleton(Repo, MemoryRepo),
        lambda s: s.decorate(Repo, CachingRepo),
        lambda s: s.intercept(Repo, recorder),
    )
    repo = sp.get(Repo)
    repo.get("a")
    repo.get("a")
    assert len(recorder.seen) == 2
    assert repo._target.inner.calls == ["a"]


def test_proxy_for_protocol_service():
    @runtime_checkable
    class Greeter(Protocol):
        def greet(self, name: str) -> str: ...

    class Hello:
        def greet(self, name: str) -> str:
            return f"hello {name}"

    proxy = create_proxy(Greeter, Hello(), [lambda inv: inv.proceed().upper()])
    assert isinstance(proxy, Greeter)
    assert proxy.greet("bob") == "HELLO BOB"


def test_async_interceptor_on_sync_method_is_rejected():
    async def bad(invocation):
        return invocation.proceed()

    proxy = create_proxy(Clock, FixedClock(), [bad])
    with pytest.raises(TypeError, match="awaitable"):
        proxy.now()


# -- disposal -----------------------------------------------------------------

class Resource:
    log: list[str] = []

    def __init__(self) -> None:
        self.name = f"r{len(Resource.log)}"

    def close(self) -> None:
        Resource.log.append(f"close {type(self).__name__}")


class First(Resource): ...


class Second(Resource):
    def __init__(self, first: First) -> None:
        super().__init__()


class AsyncResource:
    closed = False

    async def aclose(self) -> None:
        AsyncResource.closed = True


def test_scope_disposes_in_reverse_creation_order():
    Resource.log = []
    sp = provider_with(lambda s: s.add_scoped(First), lambda s: s.add_scoped(Second))
    with sp.create_scope() as scope:
        scope.get(Second)
    assert Resource.log == ["close Second", "close First"]


def test_instances_are_not_disposed_but_singletons_are_on_provider_close():
    Resource.log = []
    given = First()
    sp = provider_with(lambda s: s.add_instance(First, given), lambda s: s.add_singleton(Second, factory=lambda: Second(given)))
    sp.get(Second)
    sp.close()
    assert Resource.log == ["close Second"]


def test_async_disposal():
    AsyncResource.closed = False
    sp = provider_with(lambda s: s.add_scoped(AsyncResource))
    scope = sp.create_scope()
    scope.get(AsyncResource)
    Task.run(scope.aclose).result()
    assert AsyncResource.closed


def test_sync_close_disposes_async_only_resources_in_background():
    AsyncResource.closed = False
    sp = provider_with(lambda s: s.add_scoped(AsyncResource))
    with sp.create_scope() as scope:
        scope.get(AsyncResource)
    for _ in range(200):
        if AsyncResource.closed:
            break
        Task.delay(0.005).result()
    assert AsyncResource.closed


def test_create_instance_with_overrides():
    class Handler:
        def __init__(self, clock: Clock, label, retries: int = 3) -> None:
            self.clock, self.label, self.retries = clock, label, retries

    sp = provider_with(lambda s: s.add_singleton(Clock, FixedClock))
    handler = sp.create_instance(Handler, label="x")
    assert handler.clock.now() == 42 and handler.label == "x" and handler.retries == 3


def test_singleton_created_once_under_concurrency():
    created = []

    class Slow:
        def __init__(self) -> None:
            created.append(self)
            # Stay in the constructor long enough that all 16 threads are inside resolution together: without the
            # lock (or without its re-check) every one of them creates its own instance, every run.
            time.sleep(0.05)

    sp = provider_with(lambda s: s.add_singleton(Slow))
    barrier = threading.Barrier(16)
    results = []

    def resolve():
        barrier.wait()
        results.append(sp.get(Slow))

    threads = [threading.Thread(target=resolve) for _ in range(16)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert len(created) == 1
    assert all(r is results[0] for r in results)

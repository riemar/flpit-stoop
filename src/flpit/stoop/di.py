"""Dependency injection modelled on ``Microsoft.Extensions.DependencyInjection``.

* ``ServiceCollection`` collects registrations (singleton / scoped / transient /
  per loop, by type, factory or instance, optionally keyed).
* ``build_provider()`` compiles every registration into a *call site*: a plain
  function that produces the instance. Resolution at request time is a dict
  lookup plus a call; no signature inspection happens after build.
* ``decorate()`` wraps the implementation registered for a service with another
  implementation of the same service (Scrutor's ``Decorate``). The decorator
  receives the previous implementation through its constructor parameter that
  is annotated with the service type. Decorations stack.
* ``intercept()`` wraps the resolved instance in a generated *dispatch proxy*
  (.NET ``DispatchProxy``) that is an instance of the service type and routes
  every public method call through interceptors.
* The provider validates on build: unknown dependencies, cycles and captive
  dependencies (a singleton depending on a scoped service, anything but a per-loop
  service depending on a per-loop one) fail fast.

Per-loop services are for asyncio clients, which belong to one event loop
(``flpit.asyncio_bridge``): the container keeps one instance per loop. A service
that lives longer than a call takes ``PerLoop[T]`` and reads ``.current`` in the
call; an ``@asyncio_task`` function can take ``Loop[T]``.
"""
from __future__ import annotations

import inspect
import sys
import threading
import types
import typing
from collections.abc import Callable, Hashable, Iterable, Sequence
from dataclasses import dataclass, field
from enum import Enum
from typing import Annotated, Any, get_args, get_origin, overload

__all__ = [
    "Lifetime",
    "ServiceDescriptor",
    "ServiceCollection",
    "ServiceProvider",
    "ServiceScope",
    "FromKeyedServices",
    "Invocation",
    "Interceptor",
    "create_proxy",
    "DependencyError",
    "CircularDependencyError",
    "ScopeValidationError",
    "ServiceNotFoundError",
]

_MISSING: Any = object()


class Lifetime(Enum):
    SINGLETON = "singleton"
    SCOPED = "scoped"
    TRANSIENT = "transient"
    PER_LOOP = "per loop"


class DependencyError(Exception):
    """Base class for container errors."""


class ServiceNotFoundError(DependencyError, LookupError):
    pass


class CircularDependencyError(DependencyError):
    pass


class ScopeValidationError(DependencyError):
    """A captive dependency (a singleton holding a scoped service, a service holding a per-loop
    one), or a scoped service resolved from the root."""


@dataclass(frozen=True, slots=True)
class FromKeyedServices:
    """``Annotated[T, FromKeyedServices("key")]`` resolves the keyed registration of ``T``."""

    key: Hashable


@dataclass(slots=True)
class ServiceDescriptor:
    service_type: Any
    lifetime: Lifetime
    implementation_type: Any = None
    factory: Callable[..., Any] | None = None
    instance: Any = _MISSING
    key: Hashable | None = None
    # Set by decorate(): the descriptor this one wraps and how to build the wrapper.
    inner: ServiceDescriptor | None = None
    decorator: Any = None
    interceptors: tuple[Any, ...] = ()
    # Per-loop services: create the instance on every bridge loop before it takes work.
    warm: bool = False

    @property
    def describes(self) -> str:
        if self.instance is not _MISSING:
            return f"instance of {type(self.instance).__name__}"
        if self.decorator is not None:
            name = getattr(self.decorator, "__name__", repr(self.decorator))
            return f"{name}({self.inner.describes if self.inner else '?'})"
        if self.interceptors:
            return f"proxy({self.inner.describes if self.inner else '?'})"
        if self.implementation_type is not None:
            return self.implementation_type.__name__
        return f"factory {getattr(self.factory, '__name__', self.factory)!r}"


def _name(t: Any) -> str:
    return getattr(t, "__qualname__", None) or getattr(t, "__name__", None) or repr(t)


class ServiceCollection:
    """Mutable list of service registrations (.NET ``IServiceCollection``)."""

    def __init__(self) -> None:
        self._descriptors: list[ServiceDescriptor] = []

    def __iter__(self):
        return iter(self._descriptors)

    def __len__(self) -> int:
        return len(self._descriptors)

    def __contains__(self, service_type: Any) -> bool:
        return any(d.service_type is service_type and d.key is None for d in self._descriptors)

    # -- registration -------------------------------------------------------

    def add(self, descriptor: ServiceDescriptor) -> ServiceCollection:
        self._descriptors.append(descriptor)
        return self

    def _add(
            self, lifetime: Lifetime, service_type: Any, implementation: Any, factory: Any, key: Hashable | None
    ) -> ServiceCollection:
        if factory is not None and implementation is not None:
            raise TypeError("pass either an implementation type or a factory, not both")
        if factory is None and implementation is None:
            implementation = service_type
        if implementation is not None and not isinstance(implementation, type):
            raise TypeError(f"implementation must be a class, got {implementation!r}; use factory=")
        return self.add(ServiceDescriptor(service_type, lifetime, implementation, factory, key=key))

    def add_singleton(
            self, service_type: Any, implementation: type | None = None, *,
            factory: Callable[..., Any] | None = None, key: Hashable | None = None,
    ) -> ServiceCollection:
        return self._add(Lifetime.SINGLETON, service_type, implementation, factory, key)

    def add_scoped(
            self, service_type: Any, implementation: type | None = None, *,
            factory: Callable[..., Any] | None = None, key: Hashable | None = None,
    ) -> ServiceCollection:
        return self._add(Lifetime.SCOPED, service_type, implementation, factory, key)

    def add_transient(
            self, service_type: Any, implementation: type | None = None, *,
            factory: Callable[..., Any] | None = None, key: Hashable | None = None,
    ) -> ServiceCollection:
        return self._add(Lifetime.TRANSIENT, service_type, implementation, factory, key)

    def add_per_loop(
            self, service_type: Any, implementation: type | None = None, *,
            factory: Callable[..., Any] | None = None, key: Hashable | None = None, warm: bool = False,
    ) -> ServiceCollection:
        """One instance per asyncio event loop, for asyncio clients (``httpx.AsyncClient``, asyncpg pools).

        Only asyncio code running on a loop (``@asyncio_task``) can resolve the instance itself, and
        only per-loop services may take it in their constructor. Everything else takes
        ``PerLoop[T]`` (``flpit.asyncio_bridge``) and reads ``.current`` on the loop. ``factory`` may
        be an ``async def``; with ``warm=True`` every loop creates its instance before it takes work.
        Instances are closed with their loop, and all of them when the provider closes.
        """
        self._add(Lifetime.PER_LOOP, service_type, implementation, factory, key)
        self._descriptors[-1].warm = warm
        return self

    def add_instance(self, service_type: Any, instance: Any, *, key: Hashable | None = None) -> ServiceCollection:
        """Register an existing object as a singleton. It is never disposed by the container."""
        return self.add(ServiceDescriptor(service_type, Lifetime.SINGLETON, instance=instance, key=key))

    def try_add(self, descriptor: ServiceDescriptor) -> bool:
        """Add only if nothing is registered for the service type and key yet (.NET ``TryAdd``)."""
        if any(d.service_type is descriptor.service_type and d.key == descriptor.key for d in self._descriptors):
            return False
        self._descriptors.append(descriptor)
        return True

    def replace(self, descriptor: ServiceDescriptor) -> ServiceCollection:
        """Remove every registration of the service type and key, then add ``descriptor``."""
        self.remove_all(descriptor.service_type, key=descriptor.key)
        return self.add(descriptor)

    def remove_all(self, service_type: Any, *, key: Hashable | None = None) -> ServiceCollection:
        self._descriptors = [
            d for d in self._descriptors if not (d.service_type is service_type and d.key == key)
        ]
        return self

    # -- proxying -----------------------------------------------------------

    def decorate(
            self, service_type: Any, decorator: type | Callable[..., Any], *, key: Hashable | None = None
    ) -> ServiceCollection:
        """Wrap every registration of ``service_type`` with ``decorator``.

        ``decorator`` is either a class whose constructor has exactly one
        parameter annotated with ``service_type`` (that parameter receives the
        wrapped implementation; every other parameter is injected as usual), or
        a callable ``(inner, provider) -> service``. The wrapper keeps the
        lifetime of what it wraps. Calling ``decorate`` again wraps the wrapper.
        """
        found = False
        for index, descriptor in enumerate(self._descriptors):
            if descriptor.service_type is service_type and descriptor.key == key:
                found = True
                self._descriptors[index] = ServiceDescriptor(
                    service_type, descriptor.lifetime, key=key, inner=descriptor, decorator=decorator
                )
        if not found:
            raise ServiceNotFoundError(f"cannot decorate {_name(service_type)}: it is not registered")
        return self

    def intercept(self, service_type: Any, *interceptors: Any, key: Hashable | None = None) -> ServiceCollection:
        """Wrap ``service_type`` in a dispatch proxy that runs ``interceptors`` around each call.

        An interceptor is a callable ``(invocation) -> result`` or an object with
        ``intercept(invocation)``; it may also be a *type*, which is constructed
        through the container (so interceptors can have dependencies).
        """
        if not interceptors:
            raise TypeError("intercept() needs at least one interceptor")
        found = False
        for index, descriptor in enumerate(self._descriptors):
            if descriptor.service_type is service_type and descriptor.key == key:
                found = True
                self._descriptors[index] = ServiceDescriptor(
                    service_type, descriptor.lifetime, key=key, inner=descriptor, interceptors=tuple(interceptors)
                )
        if not found:
            raise ServiceNotFoundError(f"cannot intercept {_name(service_type)}: it is not registered")
        return self

    def build_provider(self, *, validate: bool = True) -> ServiceProvider:
        return ServiceProvider(list(self._descriptors), validate=validate)


# ---------------------------------------------------------------------------
# Call sites
# ---------------------------------------------------------------------------

type CallSite = Callable[["ServiceScope"], Any]


@dataclass(slots=True)
class _Dependency:
    name: str
    kind: str  # "service" | "all" | "optional" | "provider" | "default" | "inner" | "per_loop"
    service_type: Any = None
    key: Hashable | None = None
    default: Any = _MISSING


def _per_loop_type(annotation: Any) -> Any:
    """``T`` for a ``PerLoop[T]`` annotation, else _MISSING (the bridge is only imported by code that uses it)."""
    bridge = sys.modules.get("flpit.asyncio_bridge")
    if bridge is not None and get_origin(annotation) is bridge.PerLoop and get_args(annotation):
        return get_args(annotation)[0]
    return _MISSING


def _unwrap_annotated(annotation: Any) -> tuple[Any, tuple[Any, ...]]:
    if get_origin(annotation) is Annotated:
        args = get_args(annotation)
        return args[0], tuple(args[1:])
    return annotation, ()


def _constructor_dependencies(target: Any, inner_type: Any = _MISSING) -> list[_Dependency]:
    """Describe what ``target`` (a class or a function) needs, from its annotations."""
    function = target.__init__ if isinstance(target, type) else target
    if isinstance(target, type) and function is object.__init__:
        return []
    try:
        hints = typing.get_type_hints(function, include_extras=True)
    except Exception as error:  # unresolved forward references
        raise DependencyError(f"cannot read annotations of {_name(target)}: {error}") from error
    signature = inspect.signature(function)
    deps: list[_Dependency] = []
    params = list(signature.parameters.values())
    if isinstance(target, type):
        params = params[1:]  # self
    inner_bound = False
    for param in params:
        if param.kind in (param.VAR_POSITIONAL, param.VAR_KEYWORD):
            continue
        annotation = hints.get(param.name, _MISSING)
        default = param.default if param.default is not param.empty else _MISSING
        if annotation is _MISSING:
            if default is _MISSING:
                raise DependencyError(f"parameter {param.name!r} of {_name(target)} has no type annotation")
            deps.append(_Dependency(param.name, "default", default=default))
            continue
        base, extras = _unwrap_annotated(annotation)
        key = next((e.key for e in extras if isinstance(e, FromKeyedServices)), None)
        if inner_type is not _MISSING and not inner_bound and base is inner_type and key is None:
            inner_bound = True
            deps.append(_Dependency(param.name, "inner", inner_type))
            continue
        if base is ServiceProvider or base is ServiceScope:
            deps.append(_Dependency(param.name, "provider"))
            continue
        per_loop = _per_loop_type(base)
        if per_loop is not _MISSING:
            deps.append(_Dependency(param.name, "per_loop", per_loop, key=key))
            continue
        origin = get_origin(base)
        if origin in (list, Sequence, Iterable, tuple) and get_args(base):
            deps.append(_Dependency(param.name, "all", get_args(base)[0], key=key))
            continue
        if origin in (types.UnionType, typing.Union):
            members = [a for a in get_args(base) if a is not type(None)]
            if len(members) == 1 and len(get_args(base)) == 2:
                deps.append(_Dependency(param.name, "optional", members[0], key=key, default=default))
                continue
        deps.append(_Dependency(param.name, "service", base, key=key, default=default))
    if inner_type is not _MISSING and not inner_bound:
        raise DependencyError(
            f"decorator {_name(target)} needs a constructor parameter annotated with {_name(inner_type)}"
        )
    return deps


class _Slot:
    """Identity of a cached instance (one per singleton/scoped descriptor)."""

    __slots__ = ("descriptor",)

    def __init__(self, descriptor: ServiceDescriptor) -> None:
        self.descriptor = descriptor


class ServiceProvider:
    """Root provider (.NET ``ServiceProvider``). Thread-safe."""

    def __init__(self, descriptors: list[ServiceDescriptor], *, validate: bool = True) -> None:
        self._descriptors = descriptors
        self._by_key: dict[tuple[Any, Hashable | None], list[ServiceDescriptor]] = {}
        for descriptor in descriptors:
            self._by_key.setdefault((descriptor.service_type, descriptor.key), []).append(descriptor)
        self._sites: dict[int, CallSite] = {}
        self._slots: dict[int, _Slot] = {}
        self._building: set[int] = set()
        self._per_loops: dict[int, Any] = {}  # id(descriptor) -> its PerLoop
        self._lock = threading.RLock()
        self._closed = False
        self.root = ServiceScope(self, None)
        # Resolution caches keyed by (type, key): the last registration wins.
        self._resolve_cache: dict[tuple[Any, Hashable | None], CallSite] = {}
        self._resolve_all_cache: dict[tuple[Any, Hashable | None], CallSite] = {}
        for service_key, registered in self._by_key.items():
            self._resolve_cache[service_key] = self._site(registered[-1])
        if validate:
            try:
                self.validate()
            except BaseException:
                for accessor in self._per_loops.values():  # created while compiling; nobody can close them now
                    accessor.close()
                raise

    # -- compilation --------------------------------------------------------

    def is_registered(self, service_type: Any, key: Hashable | None = None) -> bool:
        return (service_type, key) in self._by_key or service_type in (ServiceProvider, ServiceScope)

    def descriptors_for(self, service_type: Any, key: Hashable | None = None) -> list[ServiceDescriptor]:
        return list(self._by_key.get((service_type, key), ()))

    def call_site(self, service_type: Any, key: Hashable | None = None) -> CallSite:
        """The compiled resolver for ``service_type`` (raises if unknown)."""
        site = self._resolve_cache.get((service_type, key))
        if site is None:
            if service_type is ServiceProvider or service_type is ServiceScope:
                return _scope_itself
            raise ServiceNotFoundError(f"no service registered for {_name(service_type)}"
                                       + (f" with key {key!r}" if key is not None else ""))
        return site

    def per_loop(self, service_type: Any, key: Hashable | None = None) -> Any:
        """The ``PerLoop`` that holds the per-loop instances of ``service_type``."""
        registered = self._by_key.get((service_type, key))
        if not registered or registered[-1].lifetime is not Lifetime.PER_LOOP:
            raise ScopeValidationError(
                f"PerLoop[{_name(service_type)}] needs {_name(service_type)} registered with add_per_loop()"
            )
        descriptor = registered[-1]
        self._site(descriptor)
        return self._per_loops[id(descriptor)]

    def per_loop_services(self) -> dict[Any, Any]:
        """Every unkeyed per-loop service type and its ``PerLoop`` (for ``asyncio_bridge.provide``)."""
        return {
            service_type: self.per_loop(service_type)
            for (service_type, key), registered in self._by_key.items()
            if key is None and registered[-1].lifetime is Lifetime.PER_LOOP
        }

    def call_site_all(self, service_type: Any, key: Hashable | None = None) -> CallSite:
        cache_key = (service_type, key)
        site = self._resolve_all_cache.get(cache_key)
        if site is None:
            sites = [self._site(d) for d in self._by_key.get(cache_key, ())]

            def site(scope: ServiceScope, _sites: list[CallSite] = sites) -> list[Any]:
                return [s(scope) for s in _sites]

            self._resolve_all_cache[cache_key] = site
        return site

    def _dependency_site(self, dep: _Dependency, inner: CallSite | None) -> CallSite:
        kind = dep.kind
        if kind == "inner":
            assert inner is not None
            return inner
        if kind == "provider":
            return _scope_itself
        if kind == "default":
            value = dep.default
            return lambda scope: value
        if kind == "all":
            return self.call_site_all(dep.service_type, dep.key)
        if kind == "per_loop":
            accessor = self.per_loop(dep.service_type, dep.key)
            return lambda scope: accessor
        if kind == "optional":
            if self.is_registered(dep.service_type, dep.key):
                return self.call_site(dep.service_type, dep.key)
            value = None if dep.default is _MISSING else dep.default
            return lambda scope: value
        if self.is_registered(dep.service_type, dep.key):
            return self.call_site(dep.service_type, dep.key)
        if dep.default is not _MISSING:
            value = dep.default
            return lambda scope: value

        def missing(scope: ServiceScope, _dep: _Dependency = dep) -> Any:
            raise ServiceNotFoundError(
                f"no service registered for {_name(_dep.service_type)} (parameter {_dep.name!r})"
            )

        return missing

    def _activator(self, target: Any, inner_type: Any = _MISSING, inner: CallSite | None = None) -> CallSite:
        """Compile 'call target with its dependencies' into a closure. Built lazily on first use."""
        compiled: list[Any] = []

        def activate(scope: ServiceScope) -> Any:
            plan = compiled[0] if compiled else None
            if plan is None:
                deps = _constructor_dependencies(target, inner_type)
                plan = [(d.name, self._dependency_site(d, inner)) for d in deps]
                compiled.append(plan)
            return target(**{name: site(scope) for name, site in plan})

        return activate

    def _site(self, descriptor: ServiceDescriptor) -> CallSite:
        ident = id(descriptor)
        site = self._sites.get(ident)
        if site is not None:
            return site
        with self._lock:
            site = self._sites.get(ident)
            if site is None:
                site = self._build_site(descriptor)
                self._sites[ident] = site
        return site

    def _build_site(self, descriptor: ServiceDescriptor) -> CallSite:
        if descriptor.instance is not _MISSING:
            instance = descriptor.instance
            return lambda scope: instance

        create: CallSite
        if descriptor.inner is not None and descriptor.decorator is not None:
            inner_site = self._site(descriptor.inner)
            decorator = descriptor.decorator
            if isinstance(decorator, type):
                create = self._activator(decorator, descriptor.service_type, inner_site)
            else:
                def create(scope: ServiceScope, _d: Any = decorator, _i: CallSite = inner_site) -> Any:
                    return _d(_i(scope), scope)
        elif descriptor.inner is not None and descriptor.interceptors:
            inner_site = self._site(descriptor.inner)
            interceptor_sites = [
                self._activator(i) if isinstance(i, type) else (lambda scope, _i=i: _i)
                for i in descriptor.interceptors
            ]
            service_type = descriptor.service_type

            def create(scope: ServiceScope) -> Any:
                return create_proxy(service_type, inner_site(scope), [s(scope) for s in interceptor_sites])
        elif descriptor.factory is not None:
            factory = descriptor.factory
            arity = _factory_arity(factory)
            if arity == 0:
                def create(scope: ServiceScope) -> Any:
                    return factory()
            else:
                def create(scope: ServiceScope) -> Any:
                    return factory(scope)
        else:
            create = self._activator(descriptor.implementation_type)

        lifetime = descriptor.lifetime
        if lifetime is Lifetime.TRANSIENT:
            def transient(scope: ServiceScope) -> Any:
                instance = create(scope)
                scope._track(instance)
                return instance
            return transient

        if lifetime is Lifetime.PER_LOOP:
            from flpit.asyncio_bridge import PerLoop

            root = self.root
            accessor: PerLoop[Any] = PerLoop(lambda: create(root), warm=descriptor.warm)
            self._per_loops[id(descriptor)] = accessor
            root._track(accessor)  # closes every loop's instance with the provider

            def per_loop(scope: ServiceScope) -> Any:
                return accessor.current
            return per_loop

        slot = _Slot(descriptor)
        if lifetime is Lifetime.SINGLETON:
            root = self.root

            def singleton(scope: ServiceScope) -> Any:
                return root._get_or_create(slot, create)
            return singleton

        def scoped(scope: ServiceScope) -> Any:
            if scope._is_root:
                raise ScopeValidationError(
                    f"cannot resolve scoped service {_name(descriptor.service_type)} from the root provider"
                )
            return scope._get_or_create(slot, create)
        return scoped

    # -- validation ---------------------------------------------------------

    def _edges(self, descriptor: ServiceDescriptor) -> list[tuple[str, list[ServiceDescriptor]]]:
        if descriptor.instance is not _MISSING or descriptor.factory is not None:
            return []
        edges: list[tuple[str, list[ServiceDescriptor]]] = []
        if descriptor.inner is not None:
            edges.append(("(wrapped)", [descriptor.inner]))
            if descriptor.decorator is not None and isinstance(descriptor.decorator, type):
                deps = _constructor_dependencies(descriptor.decorator, descriptor.service_type)
            elif descriptor.interceptors:
                deps = [d for i in descriptor.interceptors if isinstance(i, type) for d in _constructor_dependencies(i)]
            else:
                deps = []
        else:
            deps = _constructor_dependencies(descriptor.implementation_type)
        for dep in deps:
            if dep.kind in ("service", "optional"):
                registered = self._by_key.get((dep.service_type, dep.key))
                if registered:
                    edges.append((dep.name, [registered[-1]]))
                elif dep.kind == "service" and dep.default is _MISSING:
                    raise ServiceNotFoundError(
                        f"{descriptor.describes} needs {_name(dep.service_type)} "
                        f"(parameter {dep.name!r}), which is not registered"
                    )
            elif dep.kind == "all":
                edges.append((dep.name, list(self._by_key.get((dep.service_type, dep.key), ()))))
            elif dep.kind == "per_loop":
                registered = self._by_key.get((dep.service_type, dep.key))
                if not registered or registered[-1].lifetime is not Lifetime.PER_LOOP:
                    raise ScopeValidationError(
                        f"{descriptor.describes} takes PerLoop[{_name(dep.service_type)}] (parameter "
                        f"{dep.name!r}), but {_name(dep.service_type)} is not registered with add_per_loop()"
                    )
        return edges

    def validate(self) -> None:
        """Check every registration can be built: dependencies, cycles, captive dependencies."""
        state: dict[int, int] = {}  # 1 = visiting, 2 = done

        def visit(descriptor: ServiceDescriptor, path: list[str], owner_lifetime: Lifetime | None) -> None:
            ident = id(descriptor)
            if state.get(ident) == 1:
                raise CircularDependencyError(" -> ".join([*path, _name(descriptor.service_type)]))
            if owner_lifetime in (Lifetime.SINGLETON, Lifetime.PER_LOOP) and descriptor.lifetime is Lifetime.SCOPED:
                raise ScopeValidationError(
                    f"{owner_lifetime.value} {path[-1] if path else '?'} depends on scoped "
                    f"{_name(descriptor.service_type)} (captive dependency)"
                )
            if owner_lifetime is not None and owner_lifetime is not Lifetime.PER_LOOP \
                    and descriptor.lifetime is Lifetime.PER_LOOP:
                service = _name(descriptor.service_type)
                raise ScopeValidationError(
                    f"{owner_lifetime.value} {path[-1] if path else '?'} depends on per-loop {service} "
                    f"(captive dependency: it would keep the instance of one asyncio loop). "
                    f"Take PerLoop[{service}] and read .current in the call, or register it with add_per_loop()"
                )
            if state.get(ident) == 2 and owner_lifetime not in (Lifetime.SINGLETON, Lifetime.PER_LOOP):
                return
            state[ident] = 1
            effective = descriptor.lifetime
            # A transient created by a singleton (or per-loop service) lives as long as its owner.
            if owner_lifetime is Lifetime.SINGLETON:
                effective = Lifetime.SINGLETON
            elif owner_lifetime is Lifetime.PER_LOOP and effective is Lifetime.TRANSIENT:
                effective = Lifetime.PER_LOOP
            for _, targets in self._edges(descriptor):
                for target in targets:
                    visit(target, [*path, _name(descriptor.service_type)], effective)
            state[ident] = 2

        for descriptor in self._descriptors:
            visit(descriptor, [], None)

    # -- resolution ---------------------------------------------------------

    def get(self, service_type: type[Any] | Any, key: Hashable | None = None) -> Any:
        return self.root.get(service_type, key)

    def get_optional(self, service_type: Any, key: Hashable | None = None) -> Any:
        return self.root.get_optional(service_type, key)

    def get_all(self, service_type: Any, key: Hashable | None = None) -> list[Any]:
        return self.root.get_all(service_type, key)

    def create_instance(self, cls: Any, /, scope: ServiceScope | None = None, **overrides: Any) -> Any:
        """Construct ``cls`` (not registered itself) injecting its dependencies (.NET ``ActivatorUtilities``).

        ``overrides`` supply constructor arguments by name and win over the container.
        """
        scope = scope or self.root
        signature = inspect.signature(cls)
        try:
            hints = typing.get_type_hints(cls.__init__, include_extras=True)
        except Exception:
            hints = {}
        kwargs: dict[str, Any] = {}
        for param in signature.parameters.values():
            if param.kind in (param.VAR_POSITIONAL, param.VAR_KEYWORD):
                continue
            if param.name in overrides:
                kwargs[param.name] = overrides[param.name]
                continue
            annotation = hints.get(param.name, _MISSING)
            default = param.default if param.default is not param.empty else _MISSING
            if annotation is _MISSING:
                if default is _MISSING:
                    raise DependencyError(f"cannot supply parameter {param.name!r} of {_name(cls)}")
                continue
            base, extras = _unwrap_annotated(annotation)
            key = next((e.key for e in extras if isinstance(e, FromKeyedServices)), None)
            dep = _Dependency(param.name, "service", base, key=key, default=default)
            if get_origin(base) in (types.UnionType, typing.Union):
                members = [a for a in get_args(base) if a is not type(None)]
                if len(members) == 1:
                    dep = _Dependency(param.name, "optional", members[0], key=key, default=default)
            elif base is ServiceProvider or base is ServiceScope:
                dep = _Dependency(param.name, "provider")
            elif get_origin(base) in (list, Sequence, Iterable, tuple) and get_args(base):
                dep = _Dependency(param.name, "all", get_args(base)[0], key=key)
            if default is not _MISSING and dep.kind in ("service", "all", "optional") and \
                    not self.is_registered(dep.service_type, dep.key):
                continue  # keep the parameter default rather than inventing a value
            kwargs[param.name] = self._dependency_site(dep, None)(scope)
        return cls(**kwargs)

    def create_scope(self) -> ServiceScope:
        if self._closed:
            raise DependencyError("the service provider has been closed")
        return ServiceScope(self, self.root)

    def close(self) -> None:
        self._closed = True
        self.root.close()

    async def aclose(self) -> None:
        self._closed = True
        await self.root.aclose()

    def __enter__(self) -> ServiceProvider:
        return self

    def __exit__(self, *_: Any) -> None:
        self.close()


def _scope_itself(scope: ServiceScope) -> ServiceScope:
    return scope


def _factory_arity(factory: Callable[..., Any]) -> int:
    try:
        params = [
            p for p in inspect.signature(factory).parameters.values()
            if p.default is p.empty and p.kind in (p.POSITIONAL_ONLY, p.POSITIONAL_OR_KEYWORD)
        ]
    except (TypeError, ValueError):
        return 1
    return len(params)


class ServiceScope:
    """A unit of lifetime (one HTTP request). Owns scoped instances and disposes them."""

    __slots__ = ("provider", "_parent", "_is_root", "_instances", "_disposables", "_lock", "_closed")

    def __init__(self, provider: ServiceProvider, parent: ServiceScope | None) -> None:
        self.provider = provider
        self._parent = parent
        self._is_root = parent is None
        self._instances: dict[_Slot, Any] = {}
        self._disposables: list[Any] | None = None
        # Reentrant: building one instance resolves its dependencies on the same thread.
        self._lock = threading.RLock()
        self._closed = False

    def _get_or_create(self, slot: _Slot, create: CallSite) -> Any:
        instance = self._instances.get(slot, _MISSING)
        if instance is not _MISSING:
            return instance
        with self._lock:
            instance = self._instances.get(slot, _MISSING)
            if instance is _MISSING:
                if self._closed:
                    raise DependencyError("scope has been closed")
                instance = create(self)
                self._instances[slot] = instance
                self._track(instance)
        return instance

    def _track(self, instance: Any) -> None:
        if _is_disposable(instance):
            with self._lock:
                if self._disposables is None:
                    self._disposables = []
                self._disposables.append(instance)

    @overload
    def get[T](self, service_type: type[T], key: Hashable | None = None) -> T: ...

    @overload
    def get(self, service_type: Any, key: Hashable | None = None) -> Any: ...

    def get(self, service_type: Any, key: Hashable | None = None) -> Any:
        return self.provider.call_site(service_type, key)(self)

    def get_optional(self, service_type: Any, key: Hashable | None = None) -> Any:
        if not self.provider.is_registered(service_type, key):
            return None
        return self.get(service_type, key)

    def get_all(self, service_type: Any, key: Hashable | None = None) -> list[Any]:
        return self.provider.call_site_all(service_type, key)(self)

    def create_scope(self) -> ServiceScope:
        return self.provider.create_scope()

    def _take_disposables(self) -> list[Any]:
        with self._lock:
            self._closed = True
            disposables = self._disposables or []
            self._disposables = None
            self._instances.clear()
        disposables.reverse()
        return disposables

    def close(self) -> None:
        """Dispose created instances in reverse creation order.

        Instances that only support asynchronous disposal (``aclose`` /
        ``__aexit__``) are closed in the background on the flpit pool.
        """
        errors: list[Exception] = []
        async_only: list[Any] = []
        for instance in self._take_disposables():
            try:
                if not _dispose_sync(instance):
                    async_only.append(instance)
            except Exception as error:
                errors.append(error)
        if async_only:
            from flpit.task import Task

            async def dispose_async() -> None:
                for item in async_only:
                    try:
                        if hasattr(item, "aclose"):
                            await item.aclose()
                        else:
                            await item.__aexit__(None, None, None)
                    except Exception:  # noqa: BLE001 - background disposal: nothing to report to
                        import logging
                        logging.getLogger("flpit.stoop.di").exception("error disposing %r", item)

            Task.run(dispose_async)
        if errors:
            raise errors[0] if len(errors) == 1 else ExceptionGroup("errors while disposing scope", errors)

    async def aclose(self) -> None:
        """Dispose created instances, awaiting ``aclose()`` / ``__aexit__`` where present."""
        errors: list[Exception] = []
        for instance in self._take_disposables():
            try:
                if hasattr(instance, "aclose"):
                    await instance.aclose()
                elif hasattr(instance, "__aexit__"):
                    await instance.__aexit__(None, None, None)
                else:
                    _dispose_sync(instance)
            except Exception as error:
                errors.append(error)
        if errors:
            raise errors[0] if len(errors) == 1 else ExceptionGroup("errors while disposing scope", errors)

    def __enter__(self) -> ServiceScope:
        return self

    def __exit__(self, *_: Any) -> None:
        self.close()

    async def __aenter__(self) -> ServiceScope:
        return self

    async def __aexit__(self, *_: Any) -> None:
        await self.aclose()


def _is_disposable(instance: Any) -> bool:
    kind = type(instance)
    return (
        hasattr(kind, "close") or hasattr(kind, "dispose") or hasattr(kind, "aclose")
        or hasattr(kind, "__exit__") or hasattr(kind, "__aexit__")
    ) and not isinstance(instance, (type, ServiceScope, ServiceProvider))


def _dispose_sync(instance: Any) -> bool:
    """Dispose synchronously; False if the instance only supports async disposal."""
    if hasattr(instance, "dispose"):
        instance.dispose()
    elif hasattr(instance, "close") and not inspect.iscoroutinefunction(instance.close):
        instance.close()
    elif hasattr(instance, "__exit__"):
        instance.__exit__(None, None, None)
    else:
        return False
    return True


# ---------------------------------------------------------------------------
# Dispatch proxy
# ---------------------------------------------------------------------------

@dataclass(slots=True)
class Invocation:
    """One intercepted call. ``proceed()`` runs the next interceptor or the target."""

    target: Any
    method_name: str
    args: tuple[Any, ...]
    kwargs: dict[str, Any]
    is_async: bool
    _chain: list[Any] = field(default_factory=list)
    _index: int = 0

    def proceed(self) -> Any:
        index = self._index
        if index < len(self._chain):
            interceptor = self._chain[index]
            nxt = Invocation(self.target, self.method_name, self.args, self.kwargs, self.is_async,
                             self._chain, index + 1)
            if hasattr(interceptor, "intercept"):
                return interceptor.intercept(nxt)
            return interceptor(nxt)
        return getattr(self.target, self.method_name)(*self.args, **self.kwargs)


@typing.runtime_checkable
class Interceptor(typing.Protocol):
    def intercept(self, invocation: Invocation) -> Any: ...


_proxy_classes: dict[Any, type] = {}
_proxy_lock = threading.Lock()


def _proxied_methods(service_type: Any) -> dict[str, bool]:
    """Public methods of the service type -> whether each is a coroutine function."""
    methods: dict[str, bool] = {}
    for klass in reversed(getattr(service_type, "__mro__", (service_type,))):
        if klass is object or klass is typing.Generic or klass.__name__ == "Protocol":
            continue
        for name, value in vars(klass).items():
            if name.startswith("_"):
                continue
            function = value.__func__ if isinstance(value, (staticmethod, classmethod)) else value
            if inspect.isfunction(function):
                methods[name] = inspect.iscoroutinefunction(function)
    return methods


def _proxy_class(service_type: Any) -> type:
    cls = _proxy_classes.get(service_type)
    if cls is not None:
        return cls
    with _proxy_lock:
        cls = _proxy_classes.get(service_type)
        if cls is not None:
            return cls
        namespace: dict[str, Any] = {
            "__slots__": ("_target", "_chain"),
            "__init__": _proxy_init,
            "__getattr__": _proxy_getattr,
            "__repr__": lambda self: f"<{type(self).__name__} -> {self._target!r}>",
        }
        for name, is_async in _proxied_methods(service_type).items():
            namespace[name] = _make_async_forwarder(name) if is_async else _make_forwarder(name)
        bases = (service_type,) if isinstance(service_type, type) else ()
        try:
            cls = type(f"{_name(service_type).replace('.', '_')}Proxy", bases, namespace)
        except TypeError:
            # e.g. a final class or one with an incompatible layout: duck-typed proxy
            namespace.pop("__slots__")
            cls = type(f"{_name(service_type).replace('.', '_')}Proxy", (), namespace)
        if getattr(cls, "__abstractmethods__", None):
            cls.__abstractmethods__ = frozenset()
        _proxy_classes[service_type] = cls
        return cls


def _proxy_init(self: Any, target: Any, chain: list[Any]) -> None:
    object.__setattr__(self, "_target", target)
    object.__setattr__(self, "_chain", chain)


def _proxy_getattr(self: Any, name: str) -> Any:
    if name in ("_target", "_chain"):
        raise AttributeError(name)
    return getattr(object.__getattribute__(self, "_target"), name)


def _make_forwarder(name: str) -> Callable[..., Any]:
    def forward(self: Any, *args: Any, **kwargs: Any) -> Any:
        result = Invocation(self._target, name, args, kwargs, False, self._chain).proceed()
        if inspect.isawaitable(result):
            close = getattr(result, "close", None)
            if close is not None:
                close()
            raise TypeError(f"interceptor returned an awaitable for synchronous method {name!r}")
        return result

    forward.__name__ = name
    return forward


def _make_async_forwarder(name: str) -> Callable[..., Any]:
    async def forward(self: Any, *args: Any, **kwargs: Any) -> Any:
        result = Invocation(self._target, name, args, kwargs, True, self._chain).proceed()
        while inspect.isawaitable(result):
            result = await result
        return result

    forward.__name__ = name
    return forward


def create_proxy[T](service_type: type[T], target: T, interceptors: Sequence[Any]) -> T:
    """Create a proxy that *is a* ``service_type`` and routes calls through ``interceptors``."""
    return _proxy_class(service_type)(target, list(interceptors))

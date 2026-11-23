"""Parameter source markers, usable as defaults or inside ``Annotated``.

    async def search(q: Annotated[str, Query(alias="query")], page: int = Query(1)): ...
    def get_user(user_agent: str = Header()): ...
    def create(item: Annotated[Item, Body()]): ...
    def handler(repo: Annotated[Repo, FromServices()]): ...
"""
from __future__ import annotations

from collections.abc import Hashable
from dataclasses import dataclass
from typing import Any

__all__ = ["Param", "Path", "Query", "Header", "Cookie", "Body", "FromServices", "Required"]


class _RequiredType:
    def __repr__(self) -> str:
        return "Required"


Required: Any = _RequiredType()


@dataclass(slots=True)
class Param:
    source: str
    default: Any = Required
    alias: str | None = None
    description: str | None = None
    example: Any = None
    key: Hashable | None = None
    deprecated: bool = False


def Path(*, description: str | None = None, example: Any = None) -> Any:  # noqa: N802 - FastAPI-style
    return Param("path", Required, None, description, example)


def Query(default: Any = Required, *, alias: str | None = None, description: str | None = None,  # noqa: N802
          example: Any = None, deprecated: bool = False) -> Any:
    return Param("query", default, alias, description, example, deprecated=deprecated)


def Header(default: Any = Required, *, alias: str | None = None, description: str | None = None,  # noqa: N802
           example: Any = None) -> Any:
    """Header parameter; ``user_agent`` reads the ``user-agent`` header unless ``alias`` is given."""
    return Param("header", default, alias, description, example)


def Cookie(default: Any = Required, *, alias: str | None = None, description: str | None = None) -> Any:  # noqa: N802
    return Param("cookie", default, alias, description)


def Body(default: Any = Required, *, description: str | None = None, example: Any = None) -> Any:  # noqa: N802
    return Param("body", default, None, description, example)


def FromServices() -> Any:  # noqa: N802
    """Resolve the parameter from the request's DI scope.

    Usually unnecessary: a parameter whose type is registered in the container
    is injected automatically. For keyed services use
    ``Annotated[T, flpit.stoop.di.FromKeyedServices("key")]``.
    """
    return Param("services")

"""The orders API on FastAPI. Same API as aspnet/Program.cs and stoop_app.py.

    uv run --with fastapi --with uvicorn uvicorn examples.side_by_side.fastapi_app:app --port 8000
"""
import asyncio
import itertools
import threading
import time
from functools import lru_cache
from typing import Annotated

from fastapi import Depends, FastAPI, HTTPException, Request, Response
from pydantic import BaseModel, Field


class Line(BaseModel):
    sku: str
    quantity: int = Field(ge=1)


class NewOrder(BaseModel):
    customer: str = Field(min_length=1)
    lines: list[Line] = Field(min_length=1)


class Order(BaseModel):
    id: int
    customer: str
    status: str
    lines: list[Line]


class OrderStore:
    """Sync endpoints run in a thread pool, async ones on the event loop, hence the lock."""

    def __init__(self) -> None:
        self._ids = itertools.count(1)
        self._orders: dict[int, Order] = {}
        self._lock = threading.Lock()

    def add(self, new: NewOrder) -> Order:
        with self._lock:
            order = Order(id=next(self._ids), customer=new.customer, status="open", lines=new.lines)
            self._orders[order.id] = order
        return order

    def get(self, order_id: int) -> Order | None:
        return self._orders.get(order_id)

    def all(self) -> list[Order]:
        with self._lock:
            return list(self._orders.values())


class PriceList:
    prices = {"apple": 0.5, "pear": 0.75, "plum": 0.25}

    def price(self, sku: str) -> float:
        return self.prices.get(sku, 1.0)


# FastAPI has no container: a singleton is a cached dependency function.
@lru_cache
def order_store() -> OrderStore:
    return OrderStore()


@lru_cache
def price_list() -> PriceList:
    return PriceList()


Store = Annotated[OrderStore, Depends(order_store)]
Prices = Annotated[PriceList, Depends(price_list)]

app = FastAPI(title="Orders")


@app.middleware("http")
async def elapsed(request: Request, call_next):
    started = time.perf_counter()
    response = await call_next(request)
    response.headers["x-elapsed-ms"] = f"{(time.perf_counter() - started) * 1000:.1f}"
    return response


@app.get("/orders")
def list_orders(store: Store, status: str | None = None, limit: int = 10) -> list[Order]:
    orders = [o for o in store.all() if status is None or o.status == status]
    return sorted(orders, key=lambda o: o.id)[:limit]


@app.get("/orders/{order_id}")
def get_order(order_id: int, store: Store) -> Order:
    order = store.get(order_id)
    if order is None:
        raise HTTPException(404, f"order {order_id} not found")
    return order


@app.post("/orders", status_code=201)
def create_order(new: NewOrder, store: Store, response: Response) -> Order:
    order = store.add(new)
    response.headers["location"] = f"/orders/{order.id}"
    return order


@app.get("/orders/{order_id}/total")
async def order_total(order_id: int, store: Store, prices: Prices) -> dict:
    order = store.get(order_id)
    if order is None:
        raise HTTPException(404, f"order {order_id} not found")
    # No cancellation token: to notice the client leaving, poll `await request.is_disconnected()` yourself.
    await asyncio.sleep(0.02)
    return {"id": order.id, "total": sum(line.quantity * prices.price(line.sku) for line in order.lines)}

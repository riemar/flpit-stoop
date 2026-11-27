"""The orders API on flpit-stoop. Same API as aspnet/Program.cs and fastapi_app.py.

    uv run stoop run examples.side_by_side.stoop_app:app --port 8000
"""
import itertools
import threading
import time
from dataclasses import dataclass
from typing import Annotated

from msgspec import Meta

from flpit import flp
from flpit.stoop import CancellationToken, HTTPException, Request, Results, ServiceCollection, Stoop, Task


@dataclass
class Line:
    sku: str
    quantity: Annotated[int, Meta(ge=1)]


@dataclass
class NewOrder:
    customer: Annotated[str, Meta(min_length=1)]
    lines: Annotated[list[Line], Meta(min_length=1)]


@dataclass
class Order:
    id: int
    customer: str
    status: str
    lines: list[Line]


class OrderStore:
    """Singleton. Endpoints run in parallel on the worker pool (free-threaded Python), hence the lock."""

    def __init__(self) -> None:
        self._ids = itertools.count(1)
        self._orders: dict[int, Order] = {}
        self._lock = threading.Lock()

    def add(self, new: NewOrder) -> Order:
        with self._lock:
            order = Order(next(self._ids), new.customer, "open", new.lines)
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


services = ServiceCollection()
services.add_singleton(OrderStore)
services.add_singleton(PriceList)

app = Stoop(title="Orders", services=services)


@app.middleware
async def elapsed(request: Request, call_next):
    started = time.perf_counter()
    response = await call_next(request)
    response.set_header("x-elapsed-ms", f"{(time.perf_counter() - started) * 1000:.1f}")
    return response


@app.get("/orders")
def list_orders(store: OrderStore, status: str | None = None, limit: int = 10) -> list[Order]:
    query = flp.it(store.all())
    if status is not None:
        query = query.where(lambda o: o.status == status)
    return query.order_by(lambda o: o.id).take(limit).to_list()


@app.get("/orders/{order_id:int}")
def get_order(order_id: int, store: OrderStore) -> Order:
    order = store.get(order_id)
    if order is None:
        raise HTTPException(404, f"order {order_id} not found")
    return order


@app.post("/orders")
def create_order(new: NewOrder, store: OrderStore):
    order = store.add(new)
    return Results.created(f"/orders/{order.id}", order)


@app.get("/orders/{order_id:int}/total")
async def order_total(order_id: int, store: OrderStore, prices: PriceList, token: CancellationToken) -> dict:
    order = store.get(order_id)
    if order is None:
        raise HTTPException(404, f"order {order_id} not found")
    await Task.delay(0.02, token=token)  # stands in for a call to a pricing service; cancelled if the client leaves
    return {"id": order.id, "total": sum(line.quantity * prices.price(line.sku) for line in order.lines)}

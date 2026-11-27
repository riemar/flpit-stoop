"""Check that a running orders API behaves like the other two.

    python examples/side_by_side/check.py http://127.0.0.1:8000

Starts from an empty server. Exits non-zero on the first difference.
"""
import http.client
import json
import sys
from urllib.parse import urlsplit


def call(base: str, method: str, path: str, body: object = None) -> tuple[int, dict[str, str], object]:
    url = urlsplit(base)
    connection = http.client.HTTPConnection(url.hostname, url.port, timeout=5)
    data = json.dumps(body).encode() if body is not None else None
    headers = {"content-type": "application/json"} if data is not None else {}
    connection.request(method, path, data, headers)
    response = connection.getresponse()
    raw = response.read()
    connection.close()
    return response.status, {k.lower(): v for k, v in response.getheaders()}, json.loads(raw) if raw else None


def main(base: str) -> None:
    def expect(condition: bool, what: str) -> None:
        print(("ok    " if condition else "FAIL  ") + what)
        if not condition:
            sys.exit(1)

    status, headers, body = call(base, "GET", "/orders")
    expect(status == 200 and body == [], "empty list at start")
    expect("x-elapsed-ms" in headers, "middleware adds x-elapsed-ms")

    order = {"customer": "ada", "lines": [{"sku": "apple", "quantity": 4}, {"sku": "plum", "quantity": 2}]}
    status, headers, body = call(base, "POST", "/orders", order)
    expect(status == 201, "create: 201")
    expect(headers.get("location") == "/orders/1", "create: location /orders/1")
    expect(body == {"id": 1, "customer": "ada", "status": "open", "lines": order["lines"]}, "create: echoes the order")
    call(base, "POST", "/orders", {"customer": "grace", "lines": [{"sku": "pear", "quantity": 1}]})

    status, _, body = call(base, "GET", "/orders/2")
    expect(status == 200 and body["customer"] == "grace", "get by id")
    status, _, body = call(base, "GET", "/orders/99")
    expect(status == 404, "unknown id: 404")
    status, _, _ = call(base, "GET", "/orders/abc")
    expect(status in (404, 422), "non-integer id: 404 (route constraint) or 422 (FastAPI)")

    status, _, body = call(base, "GET", "/orders?limit=1")
    expect(status == 200 and [o["id"] for o in body] == [1], "limit")
    status, _, body = call(base, "GET", "/orders?status=closed")
    expect(status == 200 and body == [], "status filter")

    status, _, body = call(base, "GET", "/orders/1/total")
    expect(status == 200 and body == {"id": 1, "total": 2.5}, "async total: 4 x 0.5 + 2 x 0.25")

    status, _, _ = call(base, "POST", "/orders", {"customer": "ada", "lines": [{"sku": "apple", "quantity": 0}]})
    expect(status in (400, 422), "quantity 0 rejected: 400 (ASP.NET, stoop) or 422 (FastAPI)")
    status, _, _ = call(base, "POST", "/orders", {"customer": "ada", "lines": []})
    expect(status in (400, 422), "no lines rejected")
    status, _, _ = call(base, "POST", "/orders", {"customer": "", "lines": [{"sku": "apple", "quantity": 1}]})
    expect(status in (400, 422), "empty customer rejected")


if __name__ == "__main__":
    main(sys.argv[1] if len(sys.argv) > 1 else "http://127.0.0.1:8000")

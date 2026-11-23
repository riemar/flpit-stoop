import pytest

from flpit.stoop.routing import Route, Router, RouteTable, allowed_methods


def endpoint():
    return None


def table_for(*specs):
    router = Router()
    for methods, path in specs:
        router.add_route(path, endpoint, methods)
    return RouteTable(router.routes), router


def test_static_match_and_trailing_slash():
    table, _ = table_for((["GET"], "/a/b"), (["POST"], "/a/b"), (["GET"], "/"))
    found, params = table.match("/a/b")
    assert set(found) >= {"GET", "POST"} and params == {}
    assert table.match("/a/b/")[0] is found
    assert "GET" in table.match("/")[0]
    assert table.match("/a")[0] is None


def test_dynamic_params_constraints_and_backtracking():
    table, _ = table_for(
        (["GET"], "/items/{item_id:int}"),
        (["GET"], "/items/{slug}"),
        (["GET"], "/items/special"),
        (["GET"], "/users/{user_id:uuid}/posts/{post_id:int}"),
    )
    found, params = table.match("/items/42")
    assert found["GET"].path == "/items/{item_id:int}" and params == {"item_id": "42"}
    found, params = table.match("/items/hello")
    assert found["GET"].path == "/items/{slug}" and params == {"slug": "hello"}
    # static segments win over parameters
    assert table.match("/items/special")[0]["GET"].path == "/items/special"
    uid = "6f1c2c4e-8a35-4c1e-9a64-2f8a3a4f5b6c"
    found, params = table.match(f"/users/{uid}/posts/7")
    assert params == {"user_id": uid, "post_id": "7"}
    assert table.match("/users/not-a-uuid/posts/7")[0] is None
    assert table.match("/users/" + uid + "/posts/x")[0] is None


def test_catch_all():
    table, _ = table_for((["GET"], "/files/{path:path}"), (["GET"], "/files/{name}/meta"))
    assert table.match("/files/a/b/c.txt")[1] == {"path": "a/b/c.txt"}
    found, params = table.match("/files/x/meta")
    assert found["GET"].path == "/files/{name}/meta" and params == {"name": "x"}


def test_head_falls_back_to_get_and_allowed_methods():
    table, _ = table_for((["GET"], "/x"), (["DELETE"], "/x"))
    found, _ = table.match("/x")
    assert found["_HEAD"].path == "/x"
    assert allowed_methods(found) == ["DELETE", "GET", "HEAD"]


def test_duplicates_and_bad_templates_are_rejected():
    with pytest.raises(ValueError, match="duplicate"):
        table_for((["GET"], "/x"), (["GET"], "/x"))
    with pytest.raises(ValueError, match="constraint"):
        table_for((["GET"], "/x/{id:nope}"),)
    with pytest.raises(ValueError, match="last segment"):
        table_for((["GET"], "/x/{p:path}/y"),)
    with pytest.raises(ValueError):
        Router().add_route("no-slash", endpoint)
    with pytest.raises(ValueError):
        Router().add_route("/x", endpoint, ["BREW"])


def test_router_prefix_tags_middleware_and_include():
    async def mw(request, call_next):
        return await call_next(request)

    users = Router("/users", tags=["users"], middleware=[mw], timeout=3.0)

    @users.get("/{user_id:int}", tags=["read"])
    def get_user(user_id: int):
        return user_id

    @users.get("/")
    def list_users():
        return []

    api = Router("/api")
    api.include_router(users, prefix="/v1", tags=["v1"])
    paths = {r.path: r for r in api.routes}
    assert set(paths) == {"/api/v1/users/{user_id:int}", "/api/v1/users"}
    route = paths["/api/v1/users/{user_id:int}"]
    assert isinstance(route, Route)
    assert route.tags == ["v1", "users", "read"]
    assert route.middleware == [mw]
    assert route.timeout == 3.0
    assert route.name == "get_user"
    assert route.param_names == ["user_id"]
    with pytest.raises(ValueError):
        Router("users")



def _reference_match(table, path):
    """The matcher as it was before the fast path: static lookup, then the full backtracking search."""
    from flpit.stoop.routing import _split

    found = table._static.get(path)
    if found is not None:
        return found, {}
    if len(path) > 1 and path.endswith("/"):
        found = table._static.get(path.rstrip("/"))
        if found is not None:
            return found, {}
    if not table._has_dynamic:
        return None, {}
    params: dict[str, str] = {}
    return table._walk(table._root, _split(path), 0, params), params


def test_fast_match_agrees_with_full_search_on_random_tables():
    import random

    rng = random.Random(7)
    pieces = ["a", "b", "c", "{x}", "{y:int}", "{z:alpha}"]
    checked = 0
    for _ in range(600):
        router = Router()
        for _ in range(rng.randint(1, 8)):
            segments = [rng.choice(pieces) for _ in range(rng.randint(1, 4))]
            if rng.random() < 0.2:
                segments.append("{rest:path}")
            names = [s for s in segments if s.startswith("{")]
            if len(names) != len(set(names)):
                continue
            router.add_route("/" + "/".join(segments), endpoint)
        try:
            table = RouteTable(router.routes)
        except ValueError:  # duplicate route or conflicting catch-all names
            continue
        for _ in range(40):
            path = "/" + "/".join(rng.choice(["a", "b", "c", "7", "xy", ""]) for _ in range(rng.randint(0, 5)))
            fast, fast_params = table.match(path)
            full, full_params = _reference_match(table, path)
            assert fast is full, (path, [r.path for r in router.routes])
            if fast is not None:
                assert fast_params == full_params, path
            checked += 1
    assert checked > 5000

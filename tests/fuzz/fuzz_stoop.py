"""Hypothesis fuzzing of stoop's parsers and request handling. Not part of the test run; findings become tests.

    uv run --with hypothesis python tests/fuzz/fuzz_stoop.py [examples per target, default 3000]

Every target asserts the same thing: whatever the input, the result is a value or an HTTP 4xx, never a crash or a
500. The encoder target also checks that encode_multipart and the parser round-trip.
"""
import sys
import traceback
from dataclasses import dataclass

from hypothesis import HealthCheck, given, settings
from hypothesis import strategies as st

from flpit.stoop import HTTPException, Request, Stoop
from flpit.stoop.forms import _params, encode_multipart, parse_form, parse_multipart, parse_urlencoded
from flpit.stoop.http import parse_query
from flpit.stoop.testing import TestServer

SETTINGS = settings(max_examples=int(sys.argv[1]) if len(sys.argv) > 1 else 3000, deadline=None,
                    suppress_health_check=list(HealthCheck), database=None)


def expect_ok_or_http(fn, *args):
    try:
        fn(*args)
    except HTTPException as error:
        assert error.status_code in (400, 413, 415), error.status_code


# Structured multipart: valid pieces mutated byte-wise.
boundary_st = st.text(alphabet=st.characters(min_codepoint=33, max_codepoint=126, exclude_characters='"'), min_size=1, max_size=70)
header_line = st.one_of(
    st.builds(lambda n, f: f'Content-Disposition: form-data; name="{n}"' + (f'; filename="{f}"' if f is not None else ""),
              st.text(max_size=10), st.one_of(st.none(), st.text(max_size=10))),
    st.builds(lambda v: f"Content-Type: {v}", st.text(max_size=30)),
    st.text(max_size=40),
)


@st.composite
def multipart_body(draw):
    b = draw(boundary_st)
    parts = []
    for _ in range(draw(st.integers(0, 4))):
        headers = "\r\n".join(draw(st.lists(header_line, max_size=3)))
        parts.append(f"--{b}\r\n{headers}\r\n\r\n".encode("utf-8", "surrogatepass") + draw(st.binary(max_size=50)) + b"\r\n")
    body = b"".join(parts) + draw(st.sampled_from([f"--{b}--\r\n".encode(), b"", f"--{b}".encode()]))
    # mutate
    data = bytearray(body)
    for _ in range(draw(st.integers(0, 3))):
        if data:
            i = draw(st.integers(0, len(data) - 1))
            op = draw(st.integers(0, 2))
            if op == 0:
                data[i] = draw(st.integers(0, 255))
            elif op == 1:
                del data[i]
            else:
                data[i:i] = draw(st.binary(min_size=1, max_size=4))
    return bytes(data), b


@SETTINGS
@given(multipart_body())
def fuzz_multipart(case):
    body, b = case
    expect_ok_or_http(parse_multipart, body, b)


@SETTINGS
@given(st.binary(max_size=300), st.text(max_size=80))
def fuzz_multipart_raw(body, b):
    expect_ok_or_http(parse_multipart, body, b)


@SETTINGS
@given(st.binary(max_size=300), st.sampled_from(["utf-8", "latin-1", "ascii", "utf-16", "nope", ""]))
def fuzz_urlencoded(body, encoding):
    expect_ok_or_http(parse_urlencoded, body, encoding)


@SETTINGS
@given(st.binary(max_size=200), st.text(max_size=120))
def fuzz_parse_form(body, content_type):
    expect_ok_or_http(parse_form, body, content_type)


@SETTINGS
@given(st.text(max_size=200))
def fuzz_params(value):
    expect_ok_or_http(_params, value)


@SETTINGS
@given(st.text(max_size=200))
def fuzz_query(value):
    expect_ok_or_http(parse_query, value)


safe_text = st.text(alphabet=st.characters(blacklist_characters="\r\n", blacklist_categories=("Cs",)), max_size=12)


@SETTINGS
@given(st.dictionaries(safe_text, safe_text, max_size=5),
       st.dictionaries(safe_text.filter(bool), st.tuples(safe_text, st.binary(max_size=20)), max_size=3))
def fuzz_multipart_roundtrip(fields, files):
    fields = {k: v for k, v in fields.items() if k not in files}
    body, content_type = encode_multipart(fields, files)
    form = parse_form(body, content_type)
    for name, value in fields.items():
        assert form.get(name) == value, (name, value, form.get(name))
    for name, (filename, data) in files.items():
        assert form[name].filename == filename and form[name].data == data, (name, filename, form[name])


# End to end: typed parameters, bodies and headers never produce a 500.
@dataclass
class Item:
    name: str
    count: int


app = Stoop()


@app.get("/q/{n:int}")
def q(n: int, limit: int = 10, flag: bool = False, tags: list[str] | None = None, f: float = 0.0) -> dict:
    return {"n": n}


@app.post("/item")
def item(it: Item) -> dict:
    return {"ok": True}


@app.post("/form")
async def form(request: Request) -> dict:
    return {"n": len(await request.form())}


@app.get("/h")
def h(request: Request) -> dict:
    return {"a": request.header("authorization")}


client = TestServer(app).__enter__().create_client()

path_chars = st.characters(min_codepoint=33, max_codepoint=126, exclude_characters="#?")


@SETTINGS
@given(st.text(alphabet=path_chars, max_size=20), st.text(alphabet=st.characters(min_codepoint=33, max_codepoint=126, exclude_characters="#"), max_size=80))
def fuzz_query_endpoint(segment, query):
    r = client.get(f"/q/{segment}?{query}")
    assert r.status_code < 500


@SETTINGS
@given(st.binary(max_size=200), st.sampled_from(["application/json", "application/x+json", "application/json; charset=latin-1", "application/json; charset=utf-16"]))
def fuzz_json_endpoint(body, ct):
    r = client.post("/item", content=body, headers={"content-type": ct})
    assert r.status_code < 500


@SETTINGS
@given(multipart_body())
def fuzz_form_endpoint(case):
    body, b = case
    r = client.post("/form", content=body, headers={"content-type": f"multipart/form-data; boundary={b}"})
    assert r.status_code < 500


if __name__ == "__main__":
    for target in [fuzz_params, fuzz_query, fuzz_urlencoded, fuzz_parse_form, fuzz_multipart_raw, fuzz_multipart,
                   fuzz_multipart_roundtrip, fuzz_query_endpoint, fuzz_json_endpoint, fuzz_form_endpoint]:
        try:
            target()
            print("held  ", target.__name__)
        except Exception as error:  # noqa: BLE001
            print("FAILED", target.__name__, "".join(traceback.format_exception_only(error)).strip()[:600])
    client.__exit__(None, None, None)

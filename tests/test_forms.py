import os
import random
from typing import Annotated

import pytest

from flpit.stoop import (
    File,
    Form,
    FormData,
    HTTPException,
    Request,
    Stoop,
    UploadFile,
)
from flpit.stoop.forms import (
    MAX_FORM_PARTS,
    MAX_FORM_VALUE_LENGTH,
    encode_multipart,
    parse_form,
    parse_multipart,
    parse_urlencoded,
)
from flpit.stoop.testing import TestServer

# -- parser ---------------------------------------------------------------------------


def test_urlencoded():
    form = parse_urlencoded(b"a=1&b=two+words&a=3&empty=&utf=%C3%A4")
    assert form.getlist("a") == ["1", "3"]
    assert form["a"] == "3"  # last wins for single access
    assert form["b"] == "two words" and form["empty"] == "" and form["utf"] == "ä"
    assert form.keys() == ["a", "b", "empty", "utf"] and "b" in form and len(form) == 5


def test_multipart_fields_and_files():
    body = (
        b"preamble ignored\r\n"
        b"--XyZ\r\n"
        b'Content-Disposition: form-data; name="title"\r\n\r\n'
        b"Hello\r\nWorld\r\n"
        b"--XyZ\r\n"
        b'Content-Disposition: form-data; name="doc"; filename="a;b \\"c\\".txt"\r\n'
        b"Content-Type: text/plain\r\n\r\n"
        b"--XyZ is not a boundary without CRLF before it\r\n"
        b"--XyZ\r\n"
        b"Content-Disposition: form-data; name=\"intl\"; filename=\"x\"; filename*=UTF-8''%C3%A4%20b.txt\r\n\r\n"
        b"\r\n"
        b"--XyZ--\r\n"
        b"epilogue ignored"
    )
    form = parse_multipart(body, "XyZ")
    assert form["title"] == "Hello\r\nWorld"
    doc = form["doc"]
    assert isinstance(doc, UploadFile)
    assert doc.filename == 'a;b "c".txt' and doc.content_type == "text/plain"
    assert doc.read() == b"--XyZ is not a boundary without CRLF before it"
    intl = form["intl"]
    assert intl.filename == "x" and intl.data == b"" and intl.content_type == "application/octet-stream"


def test_filename_star_is_ignored_and_utf8_filenames_come_through():
    # CVE-2026-53537 (python-multipart): RFC 7578 §4.2 forbids filename* in form data. Decoding it lets a proxy that
    # follows the RFC check "safe.txt" while the app gets "../../etc/passwd". Browsers send UTF-8 in filename.
    body = (
        b"--B\r\n"
        b"Content-Disposition: form-data; name=\"a\"; filename=\"safe.txt\"; filename*=UTF-8''..%2F..%2Fetc%2Fpasswd\r\n\r\n"
        b"x\r\n"
        b"--B\r\n"
        + 'Content-Disposition: form-data; name="b"; filename="ä b.txt"\r\n\r\n'.encode() +
        b"y\r\n"
        b"--B--\r\n"
    )
    form = parse_multipart(body, "B")
    assert form["a"].filename == "safe.txt"
    assert form["b"].filename == "ä b.txt"


def test_quoted_boundary_and_charset_in_content_type():
    body, _ = encode_multipart({"a": "1"}, boundary="b-1")
    assert parse_form(body, 'multipart/form-data; boundary="b-1"')["a"] == "1"
    assert parse_form(b"x=%E4", "application/x-www-form-urlencoded; charset=latin-1")["x"] == "ä"


@pytest.mark.parametrize("body, boundary", [
    (b"no boundary here", "B"),
    (b"--B\r\nContent-Disposition: form-data; name=a\r\n\r\nunterminated", "B"),
    (b"--Bjunk", "B"),
    (b"--B\r\nX-Header: no disposition\r\n\r\nv\r\n--B--", "B"),
    (b"--B\r\nnot a header line\r\n\r\nv\r\n--B--", "B"),
    (b"--B\r\n" + b"x" * 20000, "B"),
    (b"", ""),
])
def test_malformed_multipart_is_400(body, boundary):
    with pytest.raises(HTTPException) as info:
        parse_multipart(body, boundary)
    assert info.value.status_code == 400


def test_too_many_parts_is_413():
    body, _ = encode_multipart({"f": ["x"] * (MAX_FORM_PARTS + 1)}, boundary="B")
    with pytest.raises(HTTPException) as info:
        parse_multipart(body, "B")
    assert info.value.status_code == 413


def test_too_many_multipart_parts_is_413_as_files_too():
    # CVE-2023-30798 (Starlette): unlimited parts, made of tiny fields or empty files.
    files = {"f": [("a.txt", b"")] * (MAX_FORM_PARTS + 1)}
    body, _ = encode_multipart({}, files, boundary="B")
    with pytest.raises(HTTPException) as info:
        parse_multipart(body, "B")
    assert info.value.status_code == 413


def test_too_many_urlencoded_fields_is_413():
    # CVE-2026-54283 (Starlette): url-encoded forms escaped the limits. Here the limit held, but ended in a 500.
    with pytest.raises(HTTPException) as info:
        parse_urlencoded("&".join(f"a{i}=1" for i in range(MAX_FORM_PARTS + 1)).encode())
    assert info.value.status_code == 413
    assert len(parse_urlencoded("&".join(f"a{i}=1" for i in range(MAX_FORM_PARTS)).encode())) == MAX_FORM_PARTS


@pytest.mark.parametrize("kind", ["urlencoded", "multipart"])
def test_a_text_field_over_the_value_limit_is_413(kind):
    # CVE-2024-47874 (Starlette): text fields without a filename were buffered with no size limit.
    at_limit, over = "x" * MAX_FORM_VALUE_LENGTH, "x" * (MAX_FORM_VALUE_LENGTH + 1)
    if kind == "urlencoded":
        assert parse_urlencoded(b"a=" + at_limit.encode())["a"] == at_limit
        with pytest.raises(HTTPException) as info:
            parse_urlencoded(b"a=" + over.encode())
    else:
        assert parse_multipart(encode_multipart({"a": at_limit}, boundary="B")[0], "B")["a"] == at_limit
        with pytest.raises(HTTPException) as info:
            parse_multipart(encode_multipart({"a": over}, boundary="B")[0], "B")
    assert info.value.status_code == 413


def test_files_are_not_bound_by_the_value_limit():
    big = b"x" * (MAX_FORM_VALUE_LENGTH + 1)
    body, _ = encode_multipart({}, {"f": ("big.bin", big)}, boundary="B")
    assert parse_multipart(body, "B")["f"].size == len(big)


def test_pathological_content_type_is_parsed_in_linear_time():
    # CVE-2024-24762 (python-multipart): a crafted Content-Type option sent its regex into catastrophic backtracking.
    import time

    for content_type in ["multipart/form-data; " + "a" * 200_000 + '; boundary="x',
                         "multipart/form-data; boundary=" + '\\"' * 100_000,
                         "multipart/form-data" + "; a=b" * 50_000]:
        started = time.perf_counter()
        with pytest.raises(HTTPException):
            parse_form(b"--x--", content_type)
        assert time.perf_counter() - started < 1.0


def test_junk_around_the_boundaries_is_skipped_in_linear_time():
    # CVE-2024-53981 (python-multipart): CR/LF before the first and after the last boundary were handled per byte.
    import time

    body = b"\r\n" * 5_000_000 + encode_multipart({"a": "1"}, boundary="B")[0] + b"\r\n" * 5_000_000
    started = time.perf_counter()
    assert parse_multipart(body, "B")["a"] == "1"
    assert time.perf_counter() - started < 1.0


def test_an_uploaded_filename_is_never_used_as_a_path(tmp_path):
    # CVE-2026-24486 (python-multipart): uploads written to disk under their own filename. stoop keeps uploads in
    # memory, hands the filename over as it came, and save() writes only where the caller says.
    body = encode_multipart({}, {"f": ("../../escaped.txt", b"data")}, boundary="B")[0]
    upload = parse_multipart(body, "B")["f"]
    assert upload.filename == "../../escaped.txt"
    target = tmp_path / "inside" / "upload.bin"
    target.parent.mkdir()
    upload.save(target)
    assert target.read_bytes() == b"data"
    assert not (tmp_path.parent / "escaped.txt").exists() and not (tmp_path / "escaped.txt").exists()


def test_an_unknown_charset_is_400_not_500(client):
    # Found by fuzzing: charset=... with no Python codec raised LookupError, so the request ended in a 500.
    with pytest.raises(HTTPException) as info:
        parse_form(b"a=1", "application/x-www-form-urlencoded; charset=nope")
    assert info.value.status_code == 400
    response = client.post("/raw", content=b"a=1",
                           headers={"content-type": "application/x-www-form-urlencoded; charset=nope"})
    assert response.status_code == 400


@pytest.mark.parametrize("boundary", ["Ā", "a\x00b", "a ", "a;b", "x" * 201])
def test_a_boundary_outside_rfc_2046_is_400(boundary):
    # Found by fuzzing: a non-Latin-1 boundary raised UnicodeEncodeError (over HTTP it was already a 415).
    with pytest.raises(HTTPException) as info:
        parse_multipart(b"--x--", boundary)
    assert info.value.status_code == 400


@pytest.mark.parametrize("name", ['a"b', "a\\b", 'x"; filename="evil.txt', "a\\", "ä \\ \"ü\""])
def test_encode_multipart_round_trips_quotes_and_backslashes(name):
    # Found by fuzzing: names and filenames went into the part headers unescaped, so a quote ended the parameter
    # (TestServerClient builds its multipart bodies with encode_multipart).
    body, content_type = encode_multipart({name: "v"}, {"f": (name, b"data")})
    form = parse_form(body, content_type)
    assert form[name] == "v"
    assert form["f"].filename == name and form["f"].data == b"data"


def test_encode_multipart_percent_encodes_line_breaks_like_browsers():
    # Browsers percent-encode CR and LF in names and filenames (HTML's multipart encoding), and stoop hands them over
    # as sent, without decoding: a line break comes back as %0D%0A, in a field name as in a filename.
    body, content_type = encode_multipart({"a\r\nb": "v"}, {"f": ("a\r\nb.txt", b"data")})
    form = parse_form(body, content_type)
    assert form["f"].filename == "a%0D%0Ab.txt"
    assert form["a%0D%0Ab"] == "v"


def test_other_content_types_are_415():
    with pytest.raises(HTTPException) as info:
        parse_form(b"{}", "application/json")
    assert info.value.status_code == 415


def test_round_trip_with_random_binary_content():
    rng = random.Random(1234)
    nasty = [b"\r\n", b"--", b"\r\n--", b"--B", b"\r\n\r\n", b"\x00", b"\xff"]
    for _ in range(200):
        fields = {f"f{i}": "".join(rng.choice("ab \r\n-ä") for _ in range(rng.randint(0, 20))) for i in range(3)}
        content = b"".join(rng.choice(nasty + [os.urandom(rng.randint(0, 50))]) for _ in range(rng.randint(0, 30)))
        body, content_type = encode_multipart(fields, {"up": ("blob.bin", content, "application/x-test")})
        form = parse_form(body, content_type)
        assert {k: form[k] for k in fields} == fields
        assert form["up"].data == content and form["up"].content_type == "application/x-test"


# -- binding --------------------------------------------------------------------------


@pytest.fixture
def client():
    app = Stoop(max_body_size=2000)

    @app.post("/login")
    def login(username: Annotated[str, Form()], remember: bool = Form(False), age: int | None = Form(None)) -> dict:
        return {"username": username, "remember": remember, "age": age}

    @app.post("/upload")
    async def upload(file: UploadFile, title: str = Form(""), note: UploadFile | None = None) -> dict:
        return {"name": file.filename, "type": file.content_type, "size": file.size, "title": title,
                "note": note.text() if note else None}

    @app.post("/many")
    def many(files: list[UploadFile], tags: Annotated[list[str] | None, Form()] = None) -> dict:
        return {"names": [f.filename for f in files], "sizes": [f.size for f in files], "tags": tags}

    @app.post("/explicit")
    def explicit(attachment: Annotated[UploadFile, File(description="any file")]) -> dict:
        return {"bytes": attachment.read().decode()}

    @app.post("/raw")
    async def raw(request: Request) -> dict:
        form: FormData = await request.form()
        return {"keys": form.keys()}

    with TestServer(app) as test_server:
        c = test_server.create_client()
        yield c


def test_urlencoded_form_fields(client):
    response = client.post("/login", data={"username": "ada", "remember": "on", "age": "36"})
    assert response.json() == {"username": "ada", "remember": True, "age": 36}
    assert client.post("/login", data={"username": "bob"}).json() == {"username": "bob", "remember": False,
                                                                       "age": None}


def test_form_fields_also_accept_multipart(client):
    response = client.post("/login", data={"username": "ada"}, files={"unused": ("x.txt", b"x")})
    assert response.json()["username"] == "ada"


def test_form_validation_errors(client):
    response = client.post("/login", data={"age": "old"})
    assert response.status_code == 400
    assert list(response.json()["errors"]) == ["username", "age"]
    assert client.post("/login", json={"username": "x"}).status_code == 415


def test_single_and_optional_file(client):
    response = client.post("/upload", data={"title": "report"},
                           files={"file": ("r.pdf", b"%PDF-1.7", "application/pdf"), "note": ("n.txt", "hi")})
    assert response.json() == {"name": "r.pdf", "type": "application/pdf", "size": 8, "title": "report",
                               "note": "hi"}
    response = client.post("/upload", files={"file": ("a.bin", b"\x00\x01")})
    assert response.json()["note"] is None


def test_missing_file_and_field_instead_of_file(client):
    response = client.post("/upload", data={"title": "x"}, files={"other": ("a", b"")})
    assert response.status_code == 400 and response.json()["errors"] == {"file": ["Field required"]}
    response = client.post("/upload", data={"file": "not a file"}, files={"x": ("a", b"")})
    assert response.status_code == 400 and response.json()["errors"] == {"file": ["Expected a file upload"]}


def test_multiple_files_and_list_fields(client):
    response = client.post("/many", data={"tags": ["a", "b"]},
                           files={"files": [("1.txt", b"1"), ("2.txt", b"22")]})
    assert response.json() == {"names": ["1.txt", "2.txt"], "sizes": [1, 2], "tags": ["a", "b"]}


def test_explicit_file_marker_and_raw_form(client):
    assert client.post("/explicit", files={"attachment": ("a.txt", b"abc")}).json() == {"bytes": "abc"}
    assert client.post("/raw", data={"x": "1", "y": "2"}).json() == {"keys": ["x", "y"]}


def test_body_limit_applies_to_forms(client):
    response = client.post("/upload", files={"file": ("big.bin", b"x" * 5000)})
    assert response.status_code == 413


def test_json_body_and_form_cannot_be_mixed():
    app = Stoop()

    @app.post("/bad")
    def bad(payload: dict, name: str = Form()):
        return None

    with pytest.raises(TypeError, match="cannot be combined"):
        app.startup()


def test_openapi_describes_forms(client):
    doc = client.get("/openapi.json").json()
    login = doc["paths"]["/login"]["post"]["requestBody"]
    schema = login["content"]["application/x-www-form-urlencoded"]["schema"]
    assert schema["required"] == ["username"]
    assert schema["properties"]["username"] == {"type": "string"}
    assert schema["properties"]["remember"]["default"] is False
    upload = doc["paths"]["/upload"]["post"]["requestBody"]["content"]["multipart/form-data"]["schema"]
    assert upload["properties"]["file"] == {"type": "string", "format": "binary"}
    assert upload["required"] == ["file"]
    many = doc["paths"]["/many"]["post"]["requestBody"]["content"]["multipart/form-data"]["schema"]
    assert many["properties"]["files"] == {"type": "array", "items": {"type": "string", "format": "binary"}}
    explicit = doc["paths"]["/explicit"]["post"]["requestBody"]["content"]["multipart/form-data"]["schema"]
    assert explicit["properties"]["attachment"]["description"] == "any file"

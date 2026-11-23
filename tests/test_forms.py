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
    encode_multipart,
    parse_form,
    parse_multipart,
    parse_urlencoded,
)
from flpit.stoop.testing import TestClient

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
    assert intl.filename == "ä b.txt" and intl.data == b"" and intl.content_type == "application/octet-stream"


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

    with TestClient(app) as c:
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
    assert response.status_code == 422
    assert [e["loc"] for e in response.json()["errors"]] == [["form", "username"], ["form", "age"]]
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
    assert response.status_code == 422 and response.json()["errors"][0]["loc"] == ["form", "file"]
    response = client.post("/upload", data={"file": "not a file"}, files={"x": ("a", b"")})
    assert response.status_code == 422 and response.json()["errors"][0]["msg"] == "Expected a file upload"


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

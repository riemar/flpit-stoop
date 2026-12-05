"""Static files (app.static_files): what is served, what never is, caching and byte ranges."""
import http.client
import os
import sys
from email.utils import formatdate
from urllib.parse import quote

import pytest

from flpit.stoop import Router, Stoop
from flpit.stoop.server import Server
from flpit.stoop.testing import TestServer


@pytest.fixture
def site(tmp_path):
    root = tmp_path / "srv" / "wwwroot"  # two levels down, so ../ and ../../ both reach a file
    (root / "css").mkdir(parents=True)
    (root / "css" / "site.css").write_bytes(b"body { color: red; }\n")  # bytes: write_text adds \r on Windows
    (root / "index.html").write_text("<h1>hi</h1>")
    (root / "video.mp4").write_bytes(bytes(range(256)) * 4)  # 1,024 bytes
    (root / "app.py").write_text("SECRET = 1\n")
    (root / "settings.toml").write_text("password = 'x'\n")
    (root / "site.css.bak").write_text("old\n")
    (root / ".env").write_text("TOKEN=x\n")
    (root / ".git").mkdir()
    (root / ".git" / "logo.png").write_bytes(b"png")
    (root / "empty").mkdir()
    (tmp_path / "srv" / "outside.txt").write_text("outside the root\n")
    (tmp_path / "outside.txt").write_text("outside the root\n")
    if os.name != "nt":
        # On Windows these names mean "parent", "drive" and "stream"; elsewhere they are plain file names. Give each
        # a file, so a request for it would find something to serve if the path checks didn't refuse it.
        for name in ("..\\outside.txt", "c:\\windows\\win.ini.txt", "css:stream.css"):
            (root / name).write_text("outside the root\n")
    return root


@pytest.fixture
def client(site):
    app = Stoop()
    app.static_files("/static", site)
    with TestServer(app) as test_server:
        test_client = test_server.create_client()
        yield test_client


def test_serves_files_with_their_content_type(client):
    response = client.get("/static/css/site.css")
    assert response.status_code == 200
    assert response.text == "body { color: red; }\n"
    assert response.headers["content-type"] == "text/css; charset=utf-8"
    assert response.headers["content-length"] == "21"
    assert client.get("/static/index.html").headers["content-type"] == "text/html; charset=utf-8"
    assert client.get("/static/video.mp4").headers["content-type"] == "video/mp4"


@pytest.mark.parametrize("path", ["app.py", "settings.toml", "site.css.bak", ".env", ".git/logo.png"])
def test_unknown_types_and_dotfiles_are_not_served(client, path):
    # ASP.NET Core's ServeUnknownFileTypes = false and its "sensitive" exclusion of dot-prefixed files.
    assert client.get(f"/static/{path}").status_code == 404


@pytest.mark.parametrize("path", ["css", "empty", "missing.css", "css/missing.css"])
def test_directories_and_missing_files_are_404(client, path):
    assert client.get(f"/static/{path}").status_code == 404


@pytest.mark.parametrize("path", [
    "../outside.txt", "css/../../outside.txt", "%2e%2e/outside.txt", "..%2f..%2foutside.txt",
    "css%2f..%2f..%2foutside.txt", "..%5coutside.txt", "%252e%252e/outside.txt", "css/./site.css",
    "{absolute}", "css/site.css%00.png", "c:%5cwindows%5cwin.ini.txt", "css:stream.css",
])
def test_paths_cannot_leave_the_directory(client, site, path):
    # Starlette's CVE-2023-29159 was this check on Windows, where backslash and drive letters are separators.
    # "{absolute}" is an absolute path to a file outside the root; "%252e%252e" must be decoded only once.
    path = path.format(absolute=quote(str(site.parent.parent / "outside.txt"), safe=""))
    response = client.get(f"/static/{path}")
    assert response.status_code == 404
    assert b"outside the root" not in response.content


@pytest.mark.skipif(sys.platform == "win32", reason="creating symlinks needs privileges on Windows")
def test_symlinks_that_lead_outside_are_not_followed(site, client):
    os.symlink(site.parent / "outside.txt", site / "css" / "link.txt")
    os.symlink(site.parent, site / "escape")
    os.symlink(site / "css" / "site.css", site / "inside.css")
    assert client.get("/static/css/link.txt").status_code == 404
    assert client.get("/static/escape/outside.txt").status_code == 404
    assert client.get("/static/inside.css").status_code == 200  # a link that stays inside is fine


def test_etag_and_last_modified_answer_304(client):
    first = client.get("/static/css/site.css")
    etag, modified = first.headers["etag"], first.headers["last-modified"]
    assert client.get("/static/css/site.css", headers={"if-none-match": etag}).status_code == 304
    assert client.get("/static/css/site.css", headers={"if-none-match": f'"other", W/{etag}'}).status_code == 304
    assert client.get("/static/css/site.css", headers={"if-none-match": '"other"'}).status_code == 200
    assert client.get("/static/css/site.css", headers={"if-modified-since": modified}).status_code == 304
    assert client.get("/static/css/site.css", headers={"if-modified-since": "not a date"}).status_code == 200
    old = formatdate(0, usegmt=True)
    assert client.get("/static/css/site.css", headers={"if-modified-since": old}).status_code == 200
    # If-None-Match wins over If-Modified-Since (RFC 9110 §13.1.3)
    both = {"if-none-match": '"other"', "if-modified-since": modified}
    assert client.get("/static/css/site.css", headers=both).status_code == 200


def test_a_changed_file_gets_a_new_etag(site, client):
    etag = client.get("/static/css/site.css").headers["etag"]
    target = site / "css" / "site.css"
    target.write_bytes(b"body { color: blue; }\n")
    os.utime(target, ns=(10**18, 10**18))
    response = client.get("/static/css/site.css", headers={"if-none-match": etag})
    assert response.status_code == 200 and "blue" in response.text


@pytest.mark.parametrize(("range_header", "status", "content_range", "body"), [
    ("bytes=0-9", 206, "bytes 0-9/1024", bytes(range(10))),
    ("bytes=1020-", 206, "bytes 1020-1023/1024", bytes([252, 253, 254, 255])),
    ("bytes=-3", 206, "bytes 1021-1023/1024", bytes([253, 254, 255])),
    ("bytes=1000-5000", 206, "bytes 1000-1023/1024", bytes(range(232, 256))),
    ("bytes=-5000", 206, "bytes 0-1023/1024", bytes(range(256)) * 4),
    ("bytes=1024-", 416, "bytes */1024", b""),
    ("bytes=-0", 416, "bytes */1024", b""),
    ("bytes=0-1,5-6", 200, None, bytes(range(256)) * 4),   # several ranges: the whole file, as ASP.NET Core
    ("bytes=5-1", 200, None, bytes(range(256)) * 4),       # invalid: ignored
    ("bytes=abc", 200, None, bytes(range(256)) * 4),
    ("items=0-1", 200, None, bytes(range(256)) * 4),
    # Iris: str.isdigit() accepts these, int() then fails (500) or reads them as other numbers. Malformed: ignored.
    ("bytes=-²", 200, None, bytes(range(256)) * 4),
    ("bytes=²-", 200, None, bytes(range(256)) * 4),
    ("bytes=0-²", 200, None, bytes(range(256)) * 4),
    ("bytes=١-٢", 200, None, bytes(range(256)) * 4),
])
def test_byte_ranges(client, range_header, status, content_range, body):
    response = client.get("/static/video.mp4", headers={"range": range_header})
    assert response.status_code == status
    assert response.headers.get("content-range") == content_range
    if status != 416:
        assert response.content == body
        assert response.headers["content-length"] == str(len(body))


def test_if_range_applies_the_range_only_to_the_same_version(client):
    etag = client.get("/static/video.mp4").headers["etag"]
    assert client.get("/static/video.mp4", headers={"range": "bytes=0-1", "if-range": etag}).status_code == 206
    assert client.get("/static/video.mp4", headers={"range": "bytes=0-1", "if-range": '"old"'}).status_code == 200
    old = formatdate(0, usegmt=True)
    assert client.get("/static/video.mp4", headers={"range": "bytes=0-1", "if-range": old}).status_code == 200


def test_only_get_and_head(client):
    assert client.post("/static/css/site.css").status_code == 405


def test_route_options_and_groups(site):
    app = Stoop()
    admin = Router("/admin")
    admin.static_files("/assets", site)
    app.include_router(admin)
    app.static_files("/static", site)
    with TestServer(app) as test_server:
        test_client = test_server.create_client()
        assert test_client.get("/admin/assets/index.html").status_code == 200
        assert test_client.get("/static/index.html").status_code == 200
        assert test_client.get("/openapi.json").json()["paths"] == {}


def test_bad_arguments_are_refused_at_registration(tmp_path):
    app = Stoop()
    with pytest.raises(ValueError, match="does not exist"):
        app.static_files("/static", tmp_path / "missing")
    for path in ("static", "/static/", ""):
        with pytest.raises(ValueError, match="path"):
            app.static_files(path, tmp_path)


def test_through_a_real_server(site):
    # Granian serves the file itself: check HEAD, lengths and ranges on the wire, and the traversal paths again.
    app = Stoop()
    app.static_files("/static", site)
    host = Server(app, port=0, runtime_threads=1).start()

    def call(method, path, headers=None):
        connection = http.client.HTTPConnection("127.0.0.1", host.port, timeout=5)
        connection.putrequest(method, path, skip_accept_encoding=True)
        for name, value in (headers or {}).items():
            connection.putheader(name, value)
        connection.endheaders()
        response = connection.getresponse()
        body = response.read()
        connection.close()
        return response.status, {k.lower(): v for k, v in response.getheaders()}, body

    try:
        status, headers, body = call("GET", "/static/css/site.css")
        assert (status, headers["content-length"], body) == (200, "21", b"body { color: red; }\n")
        status, headers, body = call("HEAD", "/static/css/site.css")
        assert (status, headers["content-length"], body) == (200, "21", b"")
        status, headers, body = call("GET", "/static/video.mp4", {"range": "bytes=10-12"})
        assert (status, headers["content-range"], body) == (206, "bytes 10-12/1024", bytes([10, 11, 12]))
        absolute = quote(str(site.parent.parent / "outside.txt"), safe="")
        for path in ("%2e%2e/outside.txt", "..%2f..%2foutside.txt", "css%2f..%2f..%2foutside.txt", "..%5coutside.txt",
                     absolute, "css/site.css%00.png", "c:%5cwindows%5cwin.ini.txt", ".env"):
            status, _, body = call("GET", f"/static/{path}")
            assert status == 404 and b"outside the root" not in body
    finally:
        host.stop()


def test_a_path_on_another_drive_is_404_not_500(client, monkeypatch):
    # Windows: commonpath raises ValueError when a symlink leads to another drive.
    import flpit.stoop.static as static

    def other_drive(paths):
        raise ValueError("Paths don't have the same drive")

    monkeypatch.setattr(static.os.path, "commonpath", other_drive)
    assert client.get("/static/css/site.css").status_code == 404

import hashlib
import http.server
import json
import os
import threading

import pytest

import modrinth


# ---------------------------------------------------------------------------
# Selection / routing / facets
# ---------------------------------------------------------------------------

def version(vid, number, vtype="release", loaders=("fabric",), game=("1.20.1",)):
    return {
        "id": vid,
        "version_number": number,
        "version_type": vtype,
        "loaders": list(loaders),
        "game_versions": list(game),
        "files": [{"primary": True, "filename": f"{vid}.jar", "url": f"https://example/{vid}.jar",
                   "hashes": {"sha512": "a" * 128, "sha1": "b" * 40}, "size": 1}],
    }


def test_select_version_prefers_release():
    versions = [version("1", "1.0-beta", "beta"), version("2", "1.0", "release")]
    assert modrinth.select_version(versions)["id"] == "2"


def test_select_version_honors_channel_and_filters():
    versions = [version("1", "1.0", "release"), version("2", "2.0", "beta"),
                version("3", "3.0", "release", loaders=("forge",))]
    assert modrinth.select_version(versions, channel="beta")["id"] == "2"
    assert modrinth.select_version(versions, loader="forge")["id"] == "3"
    assert modrinth.select_version(versions, game_version="1.16.5") is None
    assert modrinth.select_version(versions, version_number="1.0")["id"] == "1"
    assert modrinth.select_version(versions, version_id="2")["id"] == "2"


def test_select_version_unknown_channel_raises():
    with pytest.raises(ValueError):
        modrinth.select_version([version("1", "1.0")], channel="nightly")


def test_routing():
    assert modrinth.detect_kind("mod", ["paper"]) == "plugin"
    assert modrinth.detect_kind("mod", ["datapack"]) == "datapack"
    assert modrinth.detect_kind("mod", ["fabric"]) == "mod"
    assert modrinth.get_routed_dest("/mc", "mod") == os.path.join("/mc", "mods")
    assert modrinth.get_routed_dest("/mc", "mod", ["paper"]) == os.path.join("/mc", "plugins")
    assert modrinth.get_routed_dest("/mc", "shader") == os.path.join("/mc", "shaderpacks")
    assert modrinth.get_routed_dest("/mc/mods", "mod") == "/mc/mods"


def test_build_facets():
    facets = modrinth.build_facets("mod", ["1.20.1"], ["fabric"], ["optimization"],
                                   "Dxrmy", "mit", "required", "optional", True)
    assert ["project_type:mod"] in facets
    assert ["versions:1.20.1"] in facets
    assert ["categories:fabric"] in facets
    assert ["author:Dxrmy"] in facets
    assert ["license:mit"] in facets
    assert ["client_side:required"] in facets
    assert ["server_side:optional"] in facets
    assert ["open_source:true"] in facets


def test_multipart_encoding():
    body, ctype = modrinth._multipart({"title": "hi"}, [("file", "a.jar", b"abc", "application/java-archive")])
    assert ctype.startswith("multipart/form-data; boundary=")
    assert b'name="title"' in body
    assert b'filename="a.jar"' in body
    assert b"abc" in body
    assert body.endswith(b"--\r\n")


# ---------------------------------------------------------------------------
# Read-only commands with a mocked API
# ---------------------------------------------------------------------------

def test_search_json(monkeypatch, capsys):
    seen = {}

    def fake(endpoint, params=None, **kwargs):
        seen["endpoint"] = endpoint
        seen["params"] = params
        return {"total_hits": 1, "hits": [{
            "project_type": "mod", "title": "Sodium", "slug": "sodium",
            "description": "Fast", "author": "jellysquid3", "downloads": 10,
            "follows": 2, "display_categories": ["optimization"],
            "versions": ["1.20.1"], "client_side": "required", "server_side": "unsupported",
        }]}

    monkeypatch.setattr(modrinth, "_request", fake)
    monkeypatch.setattr(modrinth, "JSON_OUTPUT", True)
    modrinth.search_projects("sodium", "mod", ["1.20.1"], ["fabric"], None, 5, 0, "downloads")
    payload = json.loads(capsys.readouterr().out)
    assert payload["hits"][0]["slug"] == "sodium"
    assert seen["endpoint"] == "/search"
    assert json.loads(seen["params"]["facets"]) == [
        ["project_type:mod"], ["versions:1.20.1"], ["categories:fabric"]
    ]
    assert seen["params"]["index"] == "downloads"


def test_list_versions_filters(monkeypatch, capsys):
    versions = [version("1", "1.0", "release"), version("2", "2.0", "beta")]
    monkeypatch.setattr(modrinth, "_request", lambda *a, **k: versions)
    monkeypatch.setattr(modrinth, "JSON_OUTPUT", True)
    result = modrinth.list_versions("demo", channel="beta", limit=10)
    assert [v["id"] for v in result] == ["2"]
    assert json.loads(capsys.readouterr().out)[0]["id"] == "2"


def test_project_info_missing_exits(monkeypatch, capsys):
    monkeypatch.setattr(modrinth, "_request", lambda *a, **k: None)
    monkeypatch.setenv("MODRINTH_TOKEN", "")
    with pytest.raises(SystemExit) as exc:
        modrinth.project_info("nope")
    assert exc.value.code == 1
    assert "not found" in capsys.readouterr().err


def test_cli_info_json(monkeypatch, capsys):
    project = {"id": "x", "slug": "demo", "title": "Demo", "project_type": "mod",
               "status": "approved", "updated": "2026-01-01", "downloads": 1,
               "followers": 2, "description": "d", "license": {"name": "MIT"},
               "client_side": "required", "server_side": "required"}
    monkeypatch.setattr(modrinth, "_request", lambda *a, **k: project)
    modrinth.main(["--json", "info", "demo"])
    assert json.loads(capsys.readouterr().out)["slug"] == "demo"


# ---------------------------------------------------------------------------
# Downloads: hashing, cache, resume
# ---------------------------------------------------------------------------

PAYLOAD = (b"modrinth-cli-test-payload\n" * 4000)


def sha512(data):
    return hashlib.sha512(data).hexdigest()


class RangeHandler(http.server.BaseHTTPRequestHandler):
    payload = PAYLOAD

    def log_message(self, *args):
        pass

    def do_GET(self):
        rng = self.headers.get("Range")
        start = 0
        if rng and rng.startswith("bytes="):
            start = int(rng.split("=")[1].split("-")[0])
        body = self.payload[start:]
        self.send_response(206 if start else 200)
        self.send_header("Content-Length", str(len(body)))
        if start:
            self.send_header("Content-Range", f"bytes {start}-{len(self.payload) - 1}/{len(self.payload)}")
        self.end_headers()
        self.wfile.write(body)


@pytest.fixture
def download_server():
    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), RangeHandler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    yield f"http://127.0.0.1:{server.server_address[1]}/file.jar"
    server.shutdown()
    server.server_close()


def test_download_verifies_hash(tmp_path, download_server):
    path = modrinth.download_file(download_server, str(tmp_path), "file.jar", sha512(PAYLOAD))
    assert path
    assert open(path, "rb").read() == PAYLOAD


def test_download_rejects_bad_hash(tmp_path, download_server):
    path = modrinth.download_file(download_server, str(tmp_path), "file.jar", "0" * 128)
    assert path is None
    assert not os.path.exists(tmp_path / "file.jar")


def test_download_resumes_partial(tmp_path, download_server):
    part = tmp_path / "file.jar.part"
    part.write_bytes(PAYLOAD[:1000])
    path = modrinth.download_file(download_server, str(tmp_path), "file.jar", sha512(PAYLOAD))
    assert path
    assert open(path, "rb").read() == PAYLOAD
    assert not part.exists()


def test_cache_put_get(tmp_path, download_server, monkeypatch):
    monkeypatch.setattr(modrinth, "USE_CACHE", True)
    path = modrinth.download_file(download_server, str(tmp_path), "file.jar", sha512(PAYLOAD))
    cached = modrinth.CACHE.get(sha512(PAYLOAD))
    assert cached and os.path.exists(cached)
    assert open(cached, "rb").read() == PAYLOAD
    status = modrinth.CACHE.status()
    assert status["cached_files"] == 1
    assert modrinth.CACHE.clear() == 1

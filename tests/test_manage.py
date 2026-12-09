import hashlib
import http.server
import json
import os
import threading
import zipfile

import pytest

import modrinth


def project(pid, slug, ptype="mod", client="required", server="required"):
    return {"id": pid, "slug": slug, "title": slug.title(), "project_type": ptype,
            "client_side": client, "server_side": server, "description": "d"}


def version(vid, number, loaders=("fabric",), game=("1.20.1",), deps=(), vtype="release",
            filename=None, project_id="p1"):
    filename = filename or f"{vid}.jar"
    return {
        "id": vid, "version_number": number, "version_type": vtype,
        "project_id": project_id,
        "loaders": list(loaders), "game_versions": list(game),
        "dependencies": list(deps),
        "files": [{"primary": True, "filename": filename,
                   "url": f"https://cdn.example/{filename}",
                   "hashes": {"sha512": "a" * 128, "sha1": "b" * 40}, "size": 3}],
    }


def test_download_project_resolves_and_routes(monkeypatch):
    responses = {
        "/project/root": project("p1", "root", "mod"),
        "/project/p1/version": [version("v1", "1.0")],
    }
    monkeypatch.setattr(modrinth, "_request", lambda ep, *a, **k: responses.get(ep))
    captured = []

    def fake_download(items, jobs=1):
        captured.extend(items)
        return [{"filename": i["filename"], "path": "/tmp/" + i["filename"], "ok": True} for i in items]

    monkeypatch.setattr(modrinth, "download_items", fake_download)
    results = modrinth.download_project(["root"], "/mc", "1.20.1", "fabric")
    assert results[0]["ok"]
    assert captured[0]["dest_dir"] == os.path.join("/mc", "mods")
    assert results[0]["version_id"] == "v1"


def test_download_plugin_routes_to_plugins(monkeypatch):
    responses = {
        "/project/plugin": project("p2", "plugin", "mod"),
        "/project/p2/version": [version("v2", "2.0", loaders=("paper",))],
    }
    monkeypatch.setattr(modrinth, "_request", lambda ep, *a, **k: responses.get(ep))
    captured = []
    monkeypatch.setattr(modrinth, "download_items",
                        lambda items, jobs=1: captured.extend(items) or
                        [{"filename": i["filename"], "path": "x", "ok": True} for i in items])
    modrinth.download_project(["plugin"], "/srv", "1.20.1", "paper")
    assert captured[0]["dest_dir"] == os.path.join("/srv", "plugins")


def test_download_resolves_required_dependencies(monkeypatch):
    responses = {
        "/project/root": project("p1", "root"),
        "/project/p1/version": [version("v1", "1.0", deps=[{"project_id": "p2",
                                                           "dependency_type": "required"}])],
        "/project/p2": project("p2", "dep"),
        "/project/p2/version": [version("v2", "2.0")],
    }
    monkeypatch.setattr(modrinth, "_request", lambda ep, *a, **k: responses.get(ep))
    monkeypatch.setattr(modrinth, "download_items",
                        lambda items, jobs=1: [{"filename": i["filename"], "path": "x", "ok": True} for i in items])
    results = modrinth.download_project(["root"], "/mc", auto_resolve=True)
    assert {r["project_slug"] for r in results} == {"root", "dep"}


def test_download_side_rejected(monkeypatch):
    monkeypatch.setattr(modrinth, "_request", lambda ep, *a, **k: project("p1", "clientonly", server="unsupported"))
    results = modrinth.download_project(["clientonly"], side="server")
    assert results == []


def test_download_version_id(monkeypatch):
    responses = {
        "/project/root": project("p1", "root"),
        "/version/v1": version("v1", "1.0"),
    }
    monkeypatch.setattr(modrinth, "_request", lambda ep, *a, **k: responses.get(ep))
    monkeypatch.setattr(modrinth, "download_items",
                        lambda items, jobs=1: [{"filename": i["filename"], "path": "x", "ok": True} for i in items])
    results = modrinth.download_project(["root"], version_id="v1")
    assert results[0]["version_id"] == "v1"


def test_scan_list_remove(monkeypatch, tmp_path, capsys):
    mod = tmp_path / "cool.jar"
    mod.write_bytes(b"jar-bytes")
    digest = hashlib.sha512(b"jar-bytes").hexdigest()
    v = version("v1", "1.0", deps=[{"project_id": "dep", "dependency_type": "required"}])
    calls = []

    def fake(ep, params=None, method="GET", data=None, **kwargs):
        calls.append((ep, method, data))
        if ep == "/version_files":
            return {digest: v}
        if ep == "/projects":
            return [project("p1", "cool"), project("dep", "dep")]
        return None

    monkeypatch.setattr(modrinth, "_request", fake)
    scanned = modrinth.scan_directory(str(tmp_path))
    assert scanned[0]["filename"] == "cool.jar"

    listed = modrinth.list_installed(str(tmp_path))
    assert listed[0]["slug"] == "cool"

    removed = modrinth.remove_installed(str(tmp_path), "cool", yes=True)
    assert removed == [str(mod)]
    assert not mod.exists()


def test_scan_empty(tmp_path, capsys):
    assert modrinth.scan_directory(str(tmp_path)) == []
    assert "No mod/pack" in capsys.readouterr().out


def test_upgrade_single_file(monkeypatch, tmp_path):
    old = tmp_path / "old.jar"
    old.write_bytes(b"old")
    current = version("old", "1.0", filename="old.jar")
    latest = version("new", "2.0", filename="new.jar")

    def fake(ep, params=None, method="GET", data=None, **kwargs):
        if ep == "/version_files":
            return {modrinth.get_file_hash(str(old)): current}
        if ep == "/project/p1/version":
            return [latest]
        return None

    monkeypatch.setattr(modrinth, "_request", fake)
    def fake_download(url, dest, fn, *a, **k):
        target = tmp_path / fn
        target.write_bytes(b"new")
        return str(target)

    monkeypatch.setattr(modrinth, "download_file", fake_download)
    result = modrinth.upgrade_single_file(str(old), auto_confirm=True)
    assert result["updated"] and result["target_file"] == "new.jar"
    assert not old.exists()


def test_dependency_tree(monkeypatch, capsys):
    responses = {
        "/project/root": project("p1", "root"),
        "/project/p1/version": [version("v1", "1.0", deps=[{"project_id": "p2",
                                                           "dependency_type": "required"}])],
        "/project/p2": project("p2", "dep"),
        "/project/p2/version": [version("v2", "2.0")],
    }
    monkeypatch.setattr(modrinth, "_request", lambda ep, *a, **k: responses.get(ep))
    nodes = modrinth.dependency_tree("root")
    assert [n["project"] for n in nodes] == ["root", "dep"]
    assert not any(n.get("error") for n in nodes)


def test_why_installed(monkeypatch, tmp_path):
    a = tmp_path / "a.jar"
    a.write_bytes(b"a")
    digest = hashlib.sha512(b"a").hexdigest()
    v = version("v1", "1.0", deps=[{"project_id": "dep", "dependency_type": "required"}])

    def fake(ep, params=None, method="GET", data=None, **kwargs):
        if ep == "/version_files":
            return {digest: v}
        if ep == "/projects":
            return [project("p1", "a"), project("dep", "dep")]
        return None

    monkeypatch.setattr(modrinth, "_request", fake)
    matches = modrinth.why_installed(str(tmp_path), "dep")
    assert matches[0]["dependent"] == "a"


def test_doctor(monkeypatch, tmp_path):
    monkeypatch.setattr(modrinth, "_request",
                        lambda ep, *a, **k: {"username": "tester"} if ep == "/user" else [{"name": "fabric"}])
    monkeypatch.setattr(modrinth, "get_token", lambda: "tok")
    monkeypatch.setattr(modrinth.shutil, "which", lambda name: None)
    monkeypatch.setenv("MODRINTH_CLI_CONFIG", str(tmp_path / "cfg.json"))
    checks = modrinth.doctor(str(tmp_path))
    assert all(c["ok"] for c in checks if c["level"] == "error")
    assert any(c["name"] == "auth" and c["ok"] for c in checks)


PAYLOAD = b"mrpack-file" * 500


class Handler(http.server.BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def do_GET(self):
        self.send_response(200)
        self.send_header("Content-Length", str(len(PAYLOAD)))
        self.end_headers()
        self.wfile.write(PAYLOAD)


def test_unpack_mrpack(monkeypatch, tmp_path):
    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    url = f"http://127.0.0.1:{server.server_address[1]}/mod.jar"
    try:
        pack = tmp_path / "test.mrpack"
        index = {
            "name": "Test Pack", "versionId": "1.0",
            "files": [{"path": "mods/mod.jar", "downloads": [url],
                       "hashes": {"sha512": hashlib.sha512(PAYLOAD).hexdigest()}}],
        }
        with zipfile.ZipFile(pack, "w") as zf:
            zf.writestr("modrinth.index.json", json.dumps(index))
            zf.writestr("overrides/config/thing.txt", "hello")
        out = tmp_path / "out"
        assert modrinth.unpack_mrpack(str(pack), str(out))
        assert (out / "mods" / "mod.jar").read_bytes() == PAYLOAD
        assert (out / "config" / "thing.txt").read_text() == "hello"
    finally:
        server.shutdown()
        server.server_close()


def test_cli_new_commands_parse(capsys):
    for argv in (["download", "--help"], ["scan", "--help"], ["deps", "--help"],
                 ["doctor", "--help"], ["remove", "--help"]):
        with pytest.raises(SystemExit) as exc:
            modrinth.main(argv)
        assert exc.value.code == 0

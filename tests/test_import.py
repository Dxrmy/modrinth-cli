import hashlib
import http.server
import json
import os
import threading
import zipfile

import pytest

import modrinth


def project(pid="p1", slug="demo"):
    return {"id": pid, "slug": slug, "title": slug.title(), "project_type": "mod",
            "client_side": "required", "server_side": "required",
            "license": {"id": "mit", "name": "MIT"}}


def version(vid="v1", number="1.0", loaders=("fabric",), game=("1.20.1",),
            project_id="p1", filename=None):
    return {
        "id": vid, "project_id": project_id, "version_number": number,
        "version_type": "release", "loaders": list(loaders), "game_versions": list(game),
        "dependencies": [],
        "files": [{"primary": True, "filename": filename or f"{vid}.jar",
                   "url": f"https://cdn.example/{filename or vid + '.jar'}",
                   "hashes": {"sha1": "a" * 40, "sha512": "b" * 128}, "size": 1}],
    }


def fake_api(version_by_hash=None, projects=None):
    def fake(endpoint, params=None, method="GET", data=None, **kwargs):
        if endpoint == "/version_files":
            return version_by_hash or {}
        if endpoint == "/projects":
            return projects or []
        return None
    return fake


def make_mrpack(path, *, index_name="modrinth.index.json", files=None, deps=None,
                overrides=(), server_overrides=(), client_overrides=()):
    index = {
        "formatVersion": 1, "game": "minecraft", "versionId": "1.0.0",
        "name": "Imported", "summary": "s",
        "files": files or [],
        "dependencies": deps or {"minecraft": "1.20.1", "fabric-loader": "0.15.0"},
    }
    with zipfile.ZipFile(path, "w") as zf:
        zf.writestr(index_name, json.dumps(index))
        for name, content in overrides:
            zf.writestr(f"overrides/{name}", content)
        for name, content in server_overrides:
            zf.writestr(f"server-overrides/{name}", content)
        for name, content in client_overrides:
            zf.writestr(f"client-overrides/{name}", content)
    return index


def sample_file(path="mods/v1.jar", sha512="b" * 128, sha1="a" * 40, env=None):
    return {"path": path, "hashes": {"sha512": sha512, "sha1": sha1},
            "downloads": ["https://cdn.example/v1.jar"], "fileSize": 1,
            "env": env or {"client": "required", "server": "required"}}


def test_import_mrpack(tmp_path, monkeypatch):
    archive = tmp_path / "pack.mrpack"
    make_mrpack(archive, files=[sample_file()],
                overrides=[("config/a.txt", "hello")])
    monkeypatch.setattr(modrinth, "_request", fake_api(
        {"b" * 128: version()}, [project()]))
    result = modrinth.PackImporter(str(tmp_path / "pack.toml")).import_pack(str(archive))
    assert result["ok"] and result["imported"] == 1
    pm = modrinth.PackManager(str(tmp_path / "pack.toml"))
    data = pm.load()
    assert data["mods"]["demo"] == "id:v1"
    assert data["loader"] == "fabric"
    assert data["pack_type"] == "modpack"
    assert (tmp_path / "config" / "a.txt").read_text() == "hello"
    assert pm._load_lock()["mods"]["demo"]["version_id"] == "v1"


def test_import_requires_force(tmp_path, monkeypatch):
    archive = tmp_path / "pack.mrpack"
    make_mrpack(archive, files=[sample_file()])
    (tmp_path / "pack.toml").write_text("name = 'existing'\n")
    with pytest.raises(ValueError):
        modrinth.PackImporter(str(tmp_path / "pack.toml")).import_pack(str(archive))
    result = modrinth.PackImporter(str(tmp_path / "pack.toml")).import_pack(str(archive), force=True)
    assert result["ok"]


def test_import_pluginpack(tmp_path, monkeypatch):
    archive = tmp_path / "server.pluginpack"
    make_mrpack(archive, index_name="pluginpack.index.json",
                files=[sample_file("plugins/v1.jar", env={"client": "unsupported",
                                                          "server": "required"})],
                deps={"minecraft": "1.20.1", "paper": "1.20.1"},
                overrides=[("server.properties", "base")],
                server_overrides=[("server.properties", "server")],
                client_overrides=[("client.txt", "client")])
    monkeypatch.setattr(modrinth, "_request", fake_api(
        {"b" * 128: version(loaders=("paper",))}, [project()]))
    result = modrinth.PackImporter(str(tmp_path / "pack.toml")).import_pack(str(archive))
    assert result["ok"]
    pm = modrinth.PackManager(str(tmp_path / "pack.toml"))
    data = pm.load()
    assert data["pack_type"] == "pluginpack"
    assert data["loader"] == "paper"
    assert (tmp_path / "server.properties").read_text() == "server"
    assert not (tmp_path / "client.txt").exists()


def test_import_directory(tmp_path, monkeypatch):
    src = tmp_path / "instance"
    (src / "mods").mkdir(parents=True)
    jar = src / "mods" / "demo.jar"
    jar.write_bytes(b"demo-jar")
    digest = hashlib.sha512(b"demo-jar").hexdigest()
    monkeypatch.setattr(modrinth, "_request", fake_api(
        {digest: version()}, [project()]))
    result = modrinth.PackImporter(str(tmp_path / "pack.toml")).import_pack(str(src))
    assert result["imported"] == 1
    data = modrinth.PackManager(str(tmp_path / "pack.toml")).load()
    assert data["mods"]["demo"] == "id:v1"


def test_import_url(tmp_path, monkeypatch):
    archive = tmp_path / "downloaded.mrpack"
    make_mrpack(archive, files=[sample_file()])
    payload = archive.read_bytes()

    class Handler(http.server.BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def do_GET(self):
            self.send_response(200)
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)

    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        monkeypatch.setattr(modrinth, "_request", fake_api({"b" * 128: version()}, [project()]))
        url = f"http://127.0.0.1:{server.server_address[1]}/pack.mrpack"
        result = modrinth.PackImporter(str(tmp_path / "pack.toml")).import_pack(url)
        assert result["ok"]
    finally:
        server.shutdown()
        server.server_close()


def test_import_rejects_path_traversal(tmp_path, monkeypatch):
    archive = tmp_path / "evil.mrpack"
    make_mrpack(archive, files=[sample_file("../evil.jar")])
    monkeypatch.setattr(modrinth, "_request", fake_api({"b" * 128: version()}, [project()]))
    with pytest.raises(ValueError):
        modrinth.PackImporter(str(tmp_path / "pack.toml")).import_pack(str(archive))


PAYLOAD = b"plugin-payload" * 1000


class FileHandler(http.server.BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def do_GET(self):
        self.send_response(200)
        self.send_header("Content-Length", str(len(PAYLOAD)))
        self.end_headers()
        self.wfile.write(PAYLOAD)


def test_unpack_pluginpack_server_side(tmp_path):
    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), FileHandler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        archive = tmp_path / "server.pluginpack"
        index = {
            "formatVersion": 1, "game": "minecraft", "versionId": "1.0",
            "name": "Server", "files": [{
                "path": "plugins/plugin.jar", "downloads": [
                    f"http://127.0.0.1:{server.server_address[1]}/plugin.jar"],
                "hashes": {"sha512": hashlib.sha512(PAYLOAD).hexdigest()},
                "env": {"client": "unsupported", "server": "required"},
            }],
            "dependencies": {"minecraft": "1.20.1", "paper": "1.20.1"},
        }
        with zipfile.ZipFile(archive, "w") as zf:
            zf.writestr("pluginpack.index.json", json.dumps(index))
            zf.writestr("overrides/server.properties", "base")
            zf.writestr("server-overrides/server.properties", "server")
            zf.writestr("client-overrides/client.txt", "client")
        dest = tmp_path / "srv"
        modrinth.init_instance(str(dest), "server", loader="paper")
        assert modrinth.unpack_pack(str(archive), str(dest))
        assert (dest / "plugins" / "plugin.jar").read_bytes() == PAYLOAD
        assert (dest / "server.properties").read_text() == "server"
        assert not (dest / "client.txt").exists()
    finally:
        server.shutdown()
        server.server_close()


def test_unpack_side_filtering(tmp_path, monkeypatch):
    archive = tmp_path / "pack.mrpack"
    make_mrpack(archive, files=[
        sample_file("mods/client.jar", env={"client": "required", "server": "unsupported"}),
        sample_file("mods/server.jar", env={"client": "unsupported", "server": "required"}),
    ])
    monkeypatch.setattr(modrinth, "download_items",
                        lambda items, jobs=1: [{"filename": i["filename"], "path": "x", "ok": True}
                                               for i in items])
    assert modrinth.unpack_pack(str(archive), str(tmp_path / "out"), "server")
    assert not (tmp_path / "out" / "mods" / "client.jar").exists()
    assert not (tmp_path / "out" / "mods" / "server.jar").exists()


def test_cli_pack_import_and_unpack(tmp_path, monkeypatch, capsys):
    monkeypatch.chdir(tmp_path)
    archive = tmp_path / "pack.mrpack"
    make_mrpack(archive, files=[sample_file()], overrides=[("x.txt", "x")])
    monkeypatch.setattr(modrinth, "_request", fake_api({"b" * 128: version()}, [project()]))
    modrinth.main(["--json", "pack", "import", str(archive)])
    result = json.loads(capsys.readouterr().out)
    assert result["ok"]
    assert (tmp_path / "pack.toml").exists()
    with pytest.raises(SystemExit):
        modrinth.main(["pack", "import", str(archive)])

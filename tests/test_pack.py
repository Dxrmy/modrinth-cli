import json
import os
import zipfile

import pytest

import modrinth


def project(pid="p1", slug="demo"):
    return {"id": pid, "slug": slug, "title": slug.title(), "project_type": "mod",
            "client_side": "required", "server_side": "required",
            "license": {"id": "mit", "name": "MIT"}}


def version(vid="v1", number="1.0", loaders=("fabric",), game=("1.20.1",), deps=(),
            project_id="p1", filename=None, vtype="release"):
    filename = filename or f"{vid}.jar"
    return {
        "id": vid, "project_id": project_id, "version_number": number,
        "version_type": vtype, "loaders": list(loaders), "game_versions": list(game),
        "dependencies": list(deps),
        "files": [{"primary": True, "filename": filename,
                   "url": f"https://cdn.example/{filename}",
                   "hashes": {"sha1": "a" * 40, "sha512": "b" * 128},
                   "size": 42}],
    }


def make_pack(tmp_path, mods=None, sources=None, pack_type="modpack", loader="fabric"):
    pm = modrinth.PackManager(str(tmp_path / "pack.toml"))
    pm.save({
        "name": "Test Pack", "author": "tester", "version": "1.0.0",
        "summary": "test", "game_version": "1.20.1", "loader": loader,
        "pack_type": pack_type,
        "mods": mods or {}, "sources": sources or {},
        "datapacks": {}, "datapacks_dir": "world/datapacks",
    })
    return pm


def fake_api(projects, versions, extra=None):
    def fake(endpoint, params=None, method="GET", data=None, **kwargs):
        if endpoint in projects:
            return projects[endpoint]
        if endpoint in versions:
            return versions[endpoint]
        if extra and endpoint in extra:
            return extra[endpoint]
        return None
    return fake


# ---------------------------------------------------------------------------
# TOML / manifest
# ---------------------------------------------------------------------------

def test_toml_roundtrip(tmp_path):
    data = {"name": "A \"pack\"", "mods": {"sodium": "latest", "local": "mods/a.jar"},
            "sources": {"sodium": "modrinth"}, "datapacks": {}, "enabled": True, "n": 3}
    text = modrinth.dump_toml(data)
    assert modrinth.parse_simple_toml(text) == data


def test_simple_toml_handles_comments_and_arrays():
    parsed = modrinth.parse_simple_toml(
        'name = "x" # inline\n[mods]\na = "latest" # c\nb = "1.0"\n'
        '[other]\nlist = ["a", "b"]\nflag = true\nnum = 7\n'
    )
    assert parsed["name"] == "x"
    assert parsed["mods"] == {"a": "latest", "b": "1.0"}
    assert parsed["other"]["list"] == ["a", "b"]
    assert parsed["other"]["flag"] is True and parsed["other"]["num"] == 7


def test_init_manifest(tmp_path):
    pm = modrinth.PackManager(str(tmp_path / "pack.toml"))
    data = pm.init("My Pack", "me", "1.20.1", "fabric")
    assert data["name"] == "My Pack"
    assert (tmp_path / "pack.toml").exists()
    assert (tmp_path / "overrides").is_dir()
    assert pm.load()["pack_type"] == "modpack"


def test_add_modrinth_latest_and_pin(tmp_path, monkeypatch):
    pm = make_pack(tmp_path)
    api = fake_api(
        {"/project/demo": project()},
        {"/project/p1/version": [version("v2", "2.0"), version("v1", "1.0")]},
    )
    monkeypatch.setattr(modrinth, "_request", api)
    pm.add("demo")
    assert pm.load()["mods"]["demo"] == "latest"
    pm.add("demo", pin=True)
    assert pm.load()["mods"]["demo"] == "id:v2"
    assert pm.load()["sources"]["demo"] == "modrinth"


def test_add_local_github_datapack(tmp_path, monkeypatch):
    pm = make_pack(tmp_path)
    jar = tmp_path / "local.jar"
    jar.write_bytes(b"jar")
    dp = tmp_path / "data.zip"
    dp.write_bytes(b"zip")
    monkeypatch.setattr(modrinth, "resolve_github_release_asset",
                        lambda *a: {"filename": "gh.jar", "url": "https://gh", "size": 1, "version": "v1"})
    pm.add("local", "local", str(jar))
    pm.add("owner/repo", "github", "v1")
    pm.add("tweaks", "local", str(dp), datapack=True)
    data = pm.load()
    assert data["mods"]["local"] == "local.jar"
    assert data["mods"]["owner/repo"] == "v1"
    assert data["datapacks"]["tweaks"] == str(dp)


def test_resolve_pinned_mismatch_errors(tmp_path, monkeypatch):
    pm = make_pack(tmp_path, mods={"demo": "id:v1"})
    monkeypatch.setattr(modrinth, "_request", fake_api(
        {"/project/demo": project()},
        {"/version/v1": version("v1", "1.0", game=("1.16.5",))},
    ))
    entries, errors = pm.resolve_all()
    assert not entries
    assert "does not target MC 1.20.1" in errors[0]


# ---------------------------------------------------------------------------
# Lock / sync / outdated
# ---------------------------------------------------------------------------

def test_lock_writes_entries(tmp_path, monkeypatch):
    pm = make_pack(tmp_path, mods={"demo": "latest"})
    monkeypatch.setattr(modrinth, "_request", fake_api(
        {"/project/demo": project()},
        {"/project/p1/version": [version()]},
    ))
    lock = pm.lock()
    assert lock["mods"]["demo"]["version_id"] == "v1"
    assert lock["mods"]["demo"]["path"] == "mods/v1.jar"
    assert json.loads((tmp_path / "pack.lock").read_text())["manifest_hash"] == lock["manifest_hash"]


def test_sync_downloads_prunes_and_writes_lock(tmp_path, monkeypatch):
    pm = make_pack(tmp_path, mods={"demo": "latest"})
    (tmp_path / "mods").mkdir()
    stale = tmp_path / "mods" / "stale.jar"
    stale.write_bytes(b"old")
    (tmp_path / "pack.lock").write_text(json.dumps({
        "manifest_hash": "old", "mods": {"old": {"filename": "stale.jar",
                                                 "path": "mods/stale.jar"}}
    }))
    monkeypatch.setattr(modrinth, "_request", fake_api(
        {"/project/demo": project()},
        {"/project/p1/version": [version()]},
    ))
    captured = []

    def fake_download(items, jobs=1):
        captured.extend(items)
        out = []
        for item in items:
            os.makedirs(item["dest_dir"], exist_ok=True)
            path = os.path.join(item["dest_dir"], item["filename"])
            open(path, "wb").write(b"new")
            out.append({"filename": item["filename"], "path": path, "ok": True})
        return out

    monkeypatch.setattr(modrinth, "download_items", fake_download)
    result = pm.sync(str(tmp_path), jobs=2)
    assert result["ok"]
    assert not stale.exists()
    assert result["pruned"] == [str(stale)]
    assert (tmp_path / "mods" / "v1.jar").exists()
    assert pm._load_lock()["mods"]["demo"]["filename"] == "v1.jar"


def test_sync_local_copy_and_datapack(tmp_path, monkeypatch):
    jar = tmp_path / "local.jar"
    jar.write_bytes(b"local")
    dp = tmp_path / "data.zip"
    dp.write_bytes(b"zip")
    pm = make_pack(tmp_path)
    data = pm.load()
    data["mods"] = {"local": "local.jar"}
    data["sources"] = {"local": "local"}
    data["datapacks"] = {"dp": "data.zip"}
    pm.save(data)
    result = pm.sync(str(tmp_path), prune=False)
    assert result["ok"]
    assert (tmp_path / "mods" / "local.jar").read_bytes() == b"local"
    assert (tmp_path / "world" / "datapacks" / "data.zip").read_bytes() == b"zip"


def test_sync_auto_resolves_dependency(tmp_path, monkeypatch):
    pm = make_pack(tmp_path, mods={"root": "latest"})
    monkeypatch.setattr(modrinth, "_request", fake_api(
        {"/project/root": project("p1", "root"), "/project/p2": project("p2", "dep")},
        {"/project/p1/version": [version("v1", "1.0", deps=[
            {"project_id": "p2", "dependency_type": "required"}])],
         "/project/p2/version": [version("v2", "2.0", project_id="p2")]},
    ))
    monkeypatch.setattr(modrinth, "download_items",
                        lambda items, jobs=1: [{"filename": i["filename"], "path": "x", "ok": True}
                                               for i in items])
    result = pm.sync(str(tmp_path), auto_resolve=True, prune=False)
    assert result["ok"]
    lock = pm._load_lock()
    assert set(lock["mods"]) == {"root", "dep"}


def test_outdated_reports_latest_and_pinned(tmp_path, monkeypatch):
    pm = make_pack(tmp_path, mods={"demo": "latest", "pin": "id:v1"})
    pm._save_lock({"manifest_hash": "x", "mods": {
        "demo": {"source": "modrinth", "version_id": "v1", "version_number": "1.0",
                 "title": "Demo"},
        "pin": {"source": "modrinth", "version_id": "v1", "version_number": "1.0",
                "title": "Pin"},
    }})
    monkeypatch.setattr(modrinth, "_request", fake_api(
        {"/project/demo": project(), "/project/pin": project("p2", "pin")},
        {"/project/p1/version": [version("v2", "2.0")],
         "/project/p2/version": [version("v2", "2.0", project_id="p2")]},
    ))
    rows = pm.outdated()
    assert rows[0]["outdated"] is True and rows[0]["pinned"] is False
    assert rows[1]["pinned"] is True


def test_update_unpins(tmp_path, monkeypatch):
    pm = make_pack(tmp_path, mods={"demo": "id:v1"})
    monkeypatch.setattr(modrinth, "_request", fake_api(
        {"/project/demo": project()},
        {"/project/p1/version": [version("v2", "2.0")]},
    ))
    monkeypatch.setattr(modrinth, "download_items", lambda *a, **k: [])
    pm.update(unpin=True)
    assert pm.load()["mods"]["demo"] == "latest"


# ---------------------------------------------------------------------------
# Export
# ---------------------------------------------------------------------------

def test_export_mrpack_structure(tmp_path, monkeypatch):
    pm = make_pack(tmp_path, mods={"demo": "latest"})
    (tmp_path / "overrides" / "config").mkdir(parents=True)
    (tmp_path / "overrides" / "config" / "a.txt").write_text("hello")
    (tmp_path / "client-overrides").mkdir()
    (tmp_path / "client-overrides" / "c.txt").write_text("client")
    (tmp_path / "server-overrides").mkdir()
    (tmp_path / "server-overrides" / "s.txt").write_text("server")
    monkeypatch.setattr(modrinth, "_request", fake_api(
        {"/project/demo": project()},
        {"/project/p1/version": [version()]},
    ))
    result = pm.export("mrpack", str(tmp_path / "out.mrpack"))
    assert result["ok"]
    with zipfile.ZipFile(tmp_path / "out.mrpack") as zf:
        names = zf.namelist()
        index = json.loads(zf.read("modrinth.index.json"))
        assert "overrides/config/a.txt" in names
        assert "server-overrides/s.txt" in names
        assert "client-overrides/c.txt" in names
        assert index["files"][0]["path"] == "mods/v1.jar"
        assert index["files"][0]["hashes"]["sha512"] == "b" * 128
        assert index["dependencies"]["fabric-loader"] == "latest"


def test_export_pluginpack(tmp_path, monkeypatch):
    pm = make_pack(tmp_path, mods={"plug": "latest"}, pack_type="pluginpack", loader="paper")
    (tmp_path / "server-overrides").mkdir(exist_ok=True)
    (tmp_path / "server-overrides" / "server.properties").write_text("motd=x")
    (tmp_path / "client-overrides").mkdir(exist_ok=True)
    (tmp_path / "client-overrides" / "c.txt").write_text("client")
    monkeypatch.setattr(modrinth, "_request", fake_api(
        {"/project/plug": project("p1", "plug")},
        {"/project/p1/version": [version("v1", "1.0", loaders=("paper",))]},
    ))
    result = pm.export("pluginpack", str(tmp_path / "out.pluginpack"))
    assert result["ok"]
    with zipfile.ZipFile(tmp_path / "out.pluginpack") as zf:
        names = zf.namelist()
        index = json.loads(zf.read("pluginpack.index.json"))
        assert "modrinth.index.json" not in names
        assert index["environment"] == "server"
        assert index["files"][0]["path"] == "plugins/v1.jar"
        assert index["files"][0]["env"] == {"client": "unsupported", "server": "required"}
        assert index["dependencies"]["paper"] == "latest"
        assert "server-overrides/server.properties" in names
        assert "client-overrides/c.txt" not in names


def test_export_strict_rejects_unhashed(tmp_path, monkeypatch):
    pm = make_pack(tmp_path, mods={"owner/repo": "v1"}, sources={"owner/repo": "github"})
    monkeypatch.setattr(modrinth, "resolve_github_release_asset",
                        lambda *a: {"filename": "gh.jar", "url": "https://gh/x.jar",
                                    "size": 1, "version": "v1"})
    result = pm.export("mrpack", str(tmp_path / "out.mrpack"), strict=True)
    assert result["ok"] is False
    assert "missing SHA1/SHA512" in result["errors"][0]
    result = pm.export("mrpack", str(tmp_path / "out.mrpack"), strict=True, allow_unhashed=True)
    assert result["ok"] is True
    with zipfile.ZipFile(tmp_path / "out.mrpack") as zf:
        assert "hashes" not in json.loads(zf.read("modrinth.index.json"))["files"][0]


def test_export_bundles_local_mod_and_datapack(tmp_path):
    jar = tmp_path / "local.jar"
    jar.write_bytes(b"local")
    dp = tmp_path / "data.zip"
    dp.write_bytes(b"zip")
    pm = make_pack(tmp_path)
    data = pm.load()
    data["mods"] = {"local": "local.jar"}
    data["sources"] = {"local": "local"}
    data["datapacks"] = {"dp": "data.zip"}
    pm.save(data)
    result = pm.export("mrpack", str(tmp_path / "out.mrpack"))
    assert result["ok"]
    with zipfile.ZipFile(tmp_path / "out.mrpack") as zf:
        names = zf.namelist()
        assert "overrides/mods/local.jar" in names
        assert "overrides/world/datapacks/data.zip" in names


def test_pluginpack_routes_local_jars_to_plugins(tmp_path):
    jar = tmp_path / "local.jar"
    jar.write_bytes(b"plugin")
    pm = make_pack(tmp_path, loader="paper", pack_type="pluginpack")
    data = pm.load()
    data["mods"] = {"local": "local.jar"}
    data["sources"] = {"local": "local"}
    pm.save(data)
    entries, errors = pm.resolve_all()
    assert not errors
    assert entries["local"]["kind"] == "plugin"
    assert entries["local"]["path"] == "plugins/local.jar"
    assert entries["local"]["env"]["client"] == "unsupported"
    result = pm.export("pluginpack", str(tmp_path / "out.pluginpack"))
    assert result["ok"]
    with zipfile.ZipFile(tmp_path / "out.pluginpack") as zf:
        assert "overrides/plugins/local.jar" in zf.namelist()


# ---------------------------------------------------------------------------
# Validate / remove / list
# ---------------------------------------------------------------------------

def test_validate_valid_and_invalid(tmp_path, monkeypatch):
    pm = make_pack(tmp_path, mods={"demo": "latest"})
    monkeypatch.setattr(modrinth, "_request", fake_api(
        {"/project/demo": project()},
        {"/project/p1/version": [version()]},
    ))
    pm.lock()
    issues = pm.validate()
    assert not [i for i in issues if i["level"] == "error"]

    (tmp_path / "bad").mkdir()
    bad = make_pack(tmp_path / "bad", mods={"local": "missing.jar"},
                    sources={"local": "local"})
    errors = bad.validate()
    assert any(i["code"] == "local-missing" for i in errors)
    assert any(i["code"] == "lock-missing" for i in errors)


def test_validate_plugin_pack_type_warning(tmp_path):
    pm = make_pack(tmp_path, loader="paper")
    issues = pm.validate(offline=True)
    assert any(i["code"] == "plugin-pack-type" for i in issues)


def test_remove_is_exact_not_substring(tmp_path):
    (tmp_path / "mods").mkdir()
    foo = tmp_path / "mods" / "foo.jar"
    foobar = tmp_path / "mods" / "foobar.jar"
    foo.write_bytes(b"foo")
    foobar.write_bytes(b"foobar")
    pm = make_pack(tmp_path, mods={"foo": "latest"})
    pm._save_lock({"mods": {"foo": {"filename": "foo.jar", "path": "mods/foo.jar"}}})
    result = pm.remove("foo", delete_local=True, yes=True)
    assert result["removed"] is True
    assert not foo.exists()
    assert foobar.exists()


def test_list_rows(tmp_path):
    pm = make_pack(tmp_path, mods={"demo": "latest"})
    pm._save_lock({"mods": {"demo": {"version_number": "1.0", "filename": "x.jar"}}})
    rows = pm.list()
    assert rows[0]["locked_version"] == "1.0"


# ---------------------------------------------------------------------------
# Multi-source resolution
# ---------------------------------------------------------------------------

def test_curseforge_resolution(tmp_path, monkeypatch):
    def fake_cf(endpoint, params=None):
        if endpoint == "/mods/search":
            return {"data": [{"id": 7, "slug": "cfmod", "name": "CF Mod",
                              "license": {"name": "MIT"}}]}
        if endpoint == "/mods/7/files":
            assert params["gameVersion"] == "1.20.1"
            return {"data": [{"id": 12345, "fileName": "cf.jar",
                              "displayName": "CF 1.0", "fileLength": 9,
                              "downloadUrl": None, "gameVersions": ["1.20.1"],
                              "hashes": [{"algo": 1, "value": "c" * 40}]}]}
        return None

    monkeypatch.setattr(modrinth, "cf_request", fake_cf)
    entry = modrinth.resolve_curseforge("cfmod", "1.20.1", "paper")
    assert entry["filename"] == "cf.jar"
    assert entry["url"].startswith("https://edge.forgecdn.net/files/12/345/")
    assert entry["kind"] == "plugin"


def test_github_resolution(tmp_path, monkeypatch):
    pm = make_pack(tmp_path, mods={"owner/repo": "v1"}, sources={"owner/repo": "github"})
    monkeypatch.setattr(modrinth, "resolve_github_release_asset",
                        lambda owner, repo, tag: {"filename": "gh.jar", "url": "https://gh/gh.jar",
                                                  "size": 1, "version": "v1"})
    entries, errors = pm.resolve_all()
    assert not errors
    assert entries["owner/repo"]["path"] == "mods/gh.jar"


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------

def test_cli_pack_flow(tmp_path, monkeypatch, capsys):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(modrinth, "_request", fake_api(
        {"/project/demo": project()},
        {"/project/p1/version": [version()]},
    ))
    modrinth.main(["pack", "init", "CLI Pack", "-v", "1.20.1", "-l", "fabric"])
    assert (tmp_path / "pack.toml").exists()
    modrinth.main(["--json", "pack", "add", "demo"])
    capsys.readouterr()
    modrinth.main(["pack", "lock"])
    assert (tmp_path / "pack.lock").exists()
    capsys.readouterr()
    modrinth.main(["--json", "pack", "list"])
    rows = json.loads(capsys.readouterr().out)
    assert rows[0]["slug"] == "demo"
    modrinth.main(["pack", "validate", "--offline"])
    capsys.readouterr()


def test_cli_pack_export_and_errors(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(modrinth, "_request", fake_api(
        {"/project/demo": project()},
        {"/project/p1/version": [version()]},
    ))
    modrinth.main(["pack", "init", "CLI Pack", "-v", "1.20.1", "-l", "fabric"])
    modrinth.main(["pack", "add", "demo"])
    modrinth.main(["pack", "export", "-f", "mrpack", "-o", "x.mrpack"])
    assert (tmp_path / "x.mrpack").exists()
    with pytest.raises(SystemExit):
        modrinth.main(["pack", "export", "-f", "nope"])

import json

import pytest

import modrinth


def make_pack(tmp_path, mods, sources=None, pack_type="modpack", loader="fabric"):
    pm = modrinth.PackManager(str(tmp_path / "pack.toml"))
    pm.save({
        "name": "Credits Pack", "author": "me", "version": "1.0.0", "summary": "s",
        "game_version": "1.20.1", "loader": loader, "pack_type": pack_type,
        "mods": mods, "sources": sources or {}, "datapacks": {},
        "datapacks_dir": "world/datapacks",
    })
    return pm


def entry(pid="p1", version="1.0", license_name="MIT", source="modrinth",
          env=None, deps=None, filename="x.jar", spec="latest"):
    return {
        "source": source, "spec": spec, "project_id": pid, "slug": pid,
        "title": pid.title(), "version_id": "v1", "version_number": version,
        "filename": filename, "path": f"mods/{filename}",
        "url": "https://cdn/x.jar",
        "hashes": {"sha1": "a" * 40, "sha512": "b" * 128}, "file_size": 1,
        "license": {"id": license_name.lower(), "name": license_name},
        "env": env or {"client": "required", "server": "required"},
        "dependencies": deps or [], "local_path": None,
    }


def api_fake(projects, members):
    def fake(endpoint, *a, **k):
        if endpoint in projects:
            return projects[endpoint]
        if endpoint in members:
            return members[endpoint]
        return None
    return fake


def test_credits_markdown(monkeypatch, tmp_path, capsys):
    pm = make_pack(tmp_path, {"demo": "latest", "dep": "latest"})
    pm._save_lock({"mods": {"demo": entry(pid="p1"), "dep": entry(pid="p2")},
                   "manifest_hash": modrinth._manifest_fingerprint(pm.load())})
    monkeypatch.setattr(modrinth, "_request", api_fake(
        {"/project/p1": {"id": "p1", "title": "Demo", "license": {"name": "MIT"},
                         "source_url": "https://src/demo"},
         "/project/p2": {"id": "p2", "title": "Dep", "license": {"name": "Apache-2.0"}}},
        {"/project/p1/members": [{"user": {"username": "alice"}}],
         "/project/p2/members": [{"user": {"username": "bob"}}]},
    ))
    rows = modrinth.pack_credits(pm, "md")
    out = capsys.readouterr().out
    assert "| [demo](https://src/demo) | 1.0 | MIT | alice | modrinth |" in out
    assert rows[0]["authors"] == ["alice"]


def test_credits_json_and_offline(monkeypatch, tmp_path, capsys):
    pm = make_pack(tmp_path, {"demo": "latest"})
    pm._save_lock({"mods": {"demo": entry()},
                   "manifest_hash": modrinth._manifest_fingerprint(pm.load())})
    monkeypatch.setattr(modrinth, "_request", lambda *a, **k: (_ for _ in ()).throw(
        AssertionError("offline must not call API")))
    rows = modrinth.pack_credits(pm, "json", offline=True)
    assert rows[0]["license"] == "MIT"
    assert json.loads(capsys.readouterr().out)[0]["slug"] == "demo"


def test_licenses_grouping(monkeypatch, tmp_path, capsys):
    pm = make_pack(tmp_path, {"demo": "latest", "dep": "latest"})
    pm._save_lock({"mods": {"demo": entry(pid="p1", license_name="MIT"),
                            "dep": entry(pid="p2", license_name="MIT")},
                   "manifest_hash": modrinth._manifest_fingerprint(pm.load())})
    grouped = modrinth.pack_licenses(pm, offline=True)
    assert grouped == {"MIT": ["demo", "dep"]}


def test_audit_missing_lock(tmp_path):
    pm = make_pack(tmp_path, {"demo": "latest"})
    issues = modrinth.pack_audit(pm)
    assert issues[0]["code"] == "lock-missing"


def test_audit_finds_problems(monkeypatch, tmp_path):
    pm = make_pack(tmp_path, {"demo": "latest", "dup": "latest", "local": "missing.jar"},
                   sources={"local": "local"})
    data = pm.load()
    lock = {
        "manifest_hash": modrinth._manifest_fingerprint(data),
        "mods": {
            "demo": entry(pid="p1", license_name="All Rights Reserved",
                          deps=[{"project_id": "p9", "dependency_type": "required"}]),
            "dup": entry(pid="p1"),
            "local": entry(pid="local:local", source="local", license_name="Unknown",
                           spec="missing.jar"),
        },
    }
    pm._save_lock(lock)
    issues = modrinth.pack_audit(pm, offline=True)
    codes = {i["code"] for i in issues}
    assert "unpinned" in codes
    assert "license-arr" in codes
    assert "duplicate-project" in codes
    assert "dependency-missing" in codes
    assert "local-missing" in codes


def test_audit_pluginpack_wrong_side(tmp_path):
    pm = make_pack(tmp_path, {"demo": "latest"}, pack_type="pluginpack", loader="paper")
    pm._save_lock({"manifest_hash": modrinth._manifest_fingerprint(pm.load()),
                   "mods": {"demo": entry(env={"client": "required", "server": "unsupported"})}})
    issues = modrinth.pack_audit(pm, offline=True)
    assert any(i["code"] == "wrong-side" and i["level"] == "error" for i in issues)


def test_audit_stale_lock(tmp_path):
    pm = make_pack(tmp_path, {"demo": "latest"})
    pm._save_lock({"manifest_hash": "old", "mods": {"demo": entry()}})
    issues = modrinth.pack_audit(pm, offline=True)
    assert any(i["code"] == "lock-stale" for i in issues)


def test_audit_license_id_fallback(tmp_path):
    pm = make_pack(tmp_path, {"demo": "id:v1"})
    row = entry(license_name="")
    row["license"] = {"id": "LicenseRef-Custom", "name": "", "url": "https://l"}
    pm._save_lock({"manifest_hash": modrinth._manifest_fingerprint(pm.load()),
                   "mods": {"demo": row}})
    issues = modrinth.pack_audit(pm, offline=True)
    assert not any(i["code"] == "license-unknown" for i in issues)


def test_cli_credits_licenses_audit(monkeypatch, tmp_path, capsys):
    monkeypatch.chdir(tmp_path)
    pm = make_pack(tmp_path, {"demo": "latest"})
    pm._save_lock({"mods": {"demo": entry()},
                   "manifest_hash": modrinth._manifest_fingerprint(pm.load())})
    monkeypatch.setattr(modrinth, "_request", lambda *a, **k: None)
    modrinth.main(["--json", "pack", "credits", "--format", "json", "--offline"])
    assert json.loads(capsys.readouterr().out)[0]["slug"] == "demo"
    modrinth.main(["pack", "licenses", "--offline"])
    assert "MIT" in capsys.readouterr().out
    modrinth.main(["pack", "audit", "--offline"])
    capsys.readouterr()

import json
import os
import zipfile

import pytest

import modrinth


def project(pid="p1", slug="demo"):
    return {"id": pid, "slug": slug, "title": "Demo", "project_type": "mod",
            "status": "approved", "updated": "2026-01-01T00:00:00Z", "downloads": 5,
            "followers": 2, "description": "A demo", "license": {"name": "MIT"},
            "client_side": "required", "server_side": "required",
            "source_url": "https://example/src", "issues_url": "https://example/issues"}


# ---------------------------------------------------------------------------
# HTTP layer
# ---------------------------------------------------------------------------

def test_request_retries_429_then_succeeds(monkeypatch):
    calls = []

    def fake_http(*a, **k):
        calls.append(1)
        if len(calls) == 1:
            return 429, {"X-Ratelimit-Reset": "0"}, b""
        return 200, {}, b'{"ok": true}'

    monkeypatch.setattr(modrinth, "_http", fake_http)
    monkeypatch.setattr(modrinth.time, "sleep", lambda s: None)
    assert modrinth._request("/test") == {"ok": True}
    assert len(calls) == 2


def test_request_429_retry_cap(monkeypatch):
    monkeypatch.setattr(modrinth, "_http", lambda *a, **k: (429, {}, b""))
    monkeypatch.setattr(modrinth.time, "sleep", lambda s: None)
    assert modrinth._request("/test", retries=2) is None


def test_request_404_and_204(monkeypatch):
    monkeypatch.setattr(modrinth, "_http", lambda *a, **k: (404, {}, b""))
    assert modrinth._request("/missing") is None
    monkeypatch.setattr(modrinth, "_http", lambda *a, **k: (204, {}, b""))
    assert modrinth._request("/empty", method="PATCH", data={}) == {}


def test_request_sends_bearer_token(monkeypatch):
    seen = {}

    def fake_http(url, method="GET", headers=None, body=None, timeout=30):
        seen["headers"] = headers
        seen["body"] = body
        return 200, {}, b"{}"

    monkeypatch.setattr(modrinth, "_http", fake_http)
    monkeypatch.setenv("MODRINTH_TOKEN", "secret-token")
    modrinth._request("/project/x", method="PATCH", data={"body": "hi"})
    assert seen["headers"]["Authorization"] == "Bearer secret-token"
    assert json.loads(seen["body"]) == {"body": "hi"}


def test_request_network_retry_then_fail(monkeypatch):
    calls = []

    def fake_http(*a, **k):
        calls.append(1)
        raise ConnectionError("boom")

    monkeypatch.setattr(modrinth, "_http", fake_http)
    monkeypatch.setattr(modrinth.time, "sleep", lambda s: None)
    assert modrinth._request("/x", retries=2) is None
    assert len(calls) == 3


# ---------------------------------------------------------------------------
# Read-only command coverage
# ---------------------------------------------------------------------------

def test_tags_json(monkeypatch, capsys):
    monkeypatch.setattr(modrinth, "_request", lambda *a, **k: [{"name": "fabric"}])
    monkeypatch.setattr(modrinth, "JSON_OUTPUT", True)
    assert modrinth.list_tags("loader") == [{"name": "fabric"}]
    assert json.loads(capsys.readouterr().out) == [{"name": "fabric"}]


def test_random_project(monkeypatch, capsys):
    monkeypatch.setattr(modrinth, "_request", lambda *a, **k: project())
    result = modrinth.random_project("mod")
    assert result["slug"] == "demo"
    assert "Demo" in capsys.readouterr().out


def test_info_text_and_property(monkeypatch, capsys):
    monkeypatch.setattr(modrinth, "_request", lambda *a, **k: project())
    modrinth.project_info("demo")
    out = capsys.readouterr().out
    assert "A demo" in out and "MIT" in out
    modrinth.project_info("demo", "client_side")
    assert capsys.readouterr().out.strip() == "required"


def test_changelog_text_and_filter(monkeypatch, capsys):
    versions = [
        {"id": "v1", "version_number": "1.0", "name": "One", "date_published": "2026-01-01",
         "version_type": "release", "loaders": ["fabric"], "game_versions": ["1.20.1"],
         "changelog": "first"},
        {"id": "v2", "version_number": "2.0", "name": "Two", "date_published": "2026-02-01",
         "version_type": "release", "loaders": ["fabric"], "game_versions": ["1.20.1"],
         "changelog": "second"},
    ]

    def fake(ep, params=None, **kwargs):
        return project() if ep == "/project/demo" else versions

    monkeypatch.setattr(modrinth, "_request", fake)
    selected = modrinth.show_changelog("demo", count=1, target_version="1.0")
    assert selected[0]["id"] == "v1"
    assert "first" in capsys.readouterr().out
    with pytest.raises(SystemExit):
        modrinth.show_changelog("demo", target_version="9.9")


def test_changelog_version_filters_on_ids_not_game_version(monkeypatch):
    versions = [{"id": "v1", "version_number": "1.0", "name": "One", "date_published": "",
                 "version_type": "release", "loaders": [], "game_versions": ["1.20.1"],
                 "changelog": ""}]

    def fake(ep, params=None, **kwargs):
        return project() if ep == "/project/demo" else versions

    monkeypatch.setattr(modrinth, "_request", fake)
    with pytest.raises(SystemExit):
        modrinth.show_changelog("demo", target_version="1.20.1")


def test_inspect_all_targets(monkeypatch, capsys):
    def fake(ep, *a, **k):
        if ep.startswith("/user/") and ep.endswith("/projects"):
            return [{"id": "x", "endpoint": ep}]
        if ep.startswith("/user/"):
            return {"username": "u"}
        return {"id": "x", "endpoint": ep}

    monkeypatch.setattr(modrinth, "_request", fake)
    monkeypatch.setattr(modrinth, "JSON_OUTPUT", True)
    modrinth.inspect_target("project", "demo")
    modrinth.inspect_target("version", "v1")
    data = modrinth.inspect_target("user", "u")
    assert data["projects"] == [{"id": "x", "endpoint": "/user/u/projects"}]


def test_search_text_and_open(monkeypatch, capsys):
    hit = {"project_type": "mod", "title": "Demo", "slug": "demo", "description": "d",
           "author": "a", "downloads": 1, "follows": 2, "display_categories": ["x"],
           "versions": ["1.20.1"], "client_side": "required", "server_side": "required"}
    monkeypatch.setattr(modrinth, "_request", lambda *a, **k: {"total_hits": 1, "hits": [hit]})
    modrinth.search_projects("demo", None, None, None, None, 10, 0)
    assert "Found 1 results" in capsys.readouterr().out

    opened = []
    monkeypatch.setattr(modrinth.webbrowser, "open", lambda url: opened.append(url))
    modrinth.search_projects("demo", "mod", None, None, None, 10, 0, open_browser=True)
    assert opened and "demo" in opened[0]


def test_suggestion_alias(monkeypatch):
    assert modrinth.get_suggestion("geo") == "glowing-emissive-ores"
    monkeypatch.setattr(modrinth, "_request", lambda *a, **k: {"hits": [{"slug": "sodium"}]})
    assert modrinth.get_suggestion("sodim") == "sodium"


def test_bulk_projects_chunks(monkeypatch):
    sizes = []

    def fake(ep, params=None, **k):
        sizes.append(len(json.loads(params["ids"])))
        return []

    monkeypatch.setattr(modrinth, "_request", fake)
    modrinth.bulk_projects([str(i) for i in range(250)])
    assert sizes == [100, 100, 50]


# ---------------------------------------------------------------------------
# CLI dispatch coverage
# ---------------------------------------------------------------------------

def test_cli_cache(monkeypatch, tmp_path, capsys):
    monkeypatch.setattr(modrinth.CACHE, "cache_dir", str(tmp_path))
    (tmp_path / "a").write_text("x")
    modrinth.main(["--json", "cache", "status"])
    assert json.loads(capsys.readouterr().out)["cached_files"] == 1
    modrinth.main(["cache", "clear"])
    assert "Cleared 1" in capsys.readouterr().out


def test_cli_init(monkeypatch, tmp_path):
    answers = iter(["1.20.1", "fabric", str(tmp_path / "mc"), str(tmp_path / "cache"), "8"])
    monkeypatch.setattr("builtins.input", lambda prompt="": next(answers))
    modrinth.main(["init"])
    cfg = json.loads(open(modrinth.CONFIG_FILE).read())
    assert cfg["version"] == "1.20.1" and cfg["jobs"] == 8


def test_cli_download_and_install(monkeypatch, tmp_path, capsys):
    captured = {}

    def fake_download(slugs, dest=None, version=None, loader=None, *a, **k):
        captured["slugs"] = slugs
        return [{"ok": True, "filename": "x.jar"}]

    monkeypatch.setattr(modrinth, "download_project", fake_download)
    modrinth.main(["--json", "download", "demo", "-v", "1.20.1", "-l", "fabric", "-j", "2"])
    assert captured["slugs"] == ["demo"]
    capsys.readouterr()

    listing = tmp_path / "list.txt"
    listing.write_text("# comment\ndemo\n")
    modrinth.main(["install", str(listing)])
    assert captured["slugs"] == ["demo"]


def test_cli_upgrade_all(monkeypatch, tmp_path, capsys):
    (tmp_path / "a.jar").write_bytes(b"a")
    monkeypatch.setattr(modrinth, "upgrade_single_file",
                        lambda *a, **k: {"ok": True, "updated": True})
    modrinth.main(["--json", "upgrade-all", "-d", str(tmp_path), "-y"])
    assert json.loads(capsys.readouterr().out)[0]["updated"]


def test_cli_scan_list_remove(monkeypatch, tmp_path, capsys):
    monkeypatch.setattr(modrinth, "scan_directory", lambda d: [])
    modrinth.main(["--json", "scan", "-d", str(tmp_path)])
    modrinth.main(["--json", "list", "-d", str(tmp_path)])
    capsys.readouterr()
    monkeypatch.setattr(modrinth, "remove_installed", lambda *a, **k: ["/x/a.jar"])
    modrinth.main(["remove", "a", "-d", str(tmp_path), "-y"])
    capsys.readouterr()


def test_cli_deps_why_doctor(monkeypatch, tmp_path, capsys):
    monkeypatch.setattr(modrinth, "dependency_tree", lambda *a, **k: [])
    modrinth.main(["--json", "deps", "demo"])
    capsys.readouterr()

    monkeypatch.setattr(modrinth, "why_installed", lambda *a, **k: [])
    modrinth.main(["why", "demo", "-d", str(tmp_path)])
    capsys.readouterr()

    monkeypatch.setattr(modrinth, "doctor", lambda d: [{"name": "x", "ok": True,
                                                       "level": "ok", "detail": "fine"}])
    modrinth.main(["--json", "doctor"])
    capsys.readouterr()


def test_cli_unpack_dispatch(monkeypatch, tmp_path):
    monkeypatch.setattr(modrinth, "unpack_pack", lambda *a, **k: True)
    modrinth.main(["unpack", str(tmp_path / "x.mrpack")])
    monkeypatch.setattr(modrinth, "unpack_pack", lambda *a, **k: False)
    with pytest.raises(SystemExit):
        modrinth.main(["unpack", str(tmp_path / "x.mrpack")])


def test_cli_error_exit_codes(monkeypatch, tmp_path):
    monkeypatch.setattr(modrinth, "download_project", lambda *a, **k: [{"ok": False}])
    with pytest.raises(SystemExit):
        modrinth.main(["download", "x"])
    monkeypatch.setattr(modrinth, "upgrade_single_file", lambda *a, **k: {"ok": False})
    with pytest.raises(SystemExit):
        modrinth.main(["upgrade", "x.jar"])


def test_get_primary_file_selection():
    files = [{"filename": "a.jar"}, {"filename": "b.jar", "primary": True}]
    assert modrinth.get_primary_file(files)["filename"] == "b.jar"
    assert modrinth.get_primary_file(files, "a.jar")["filename"] == "a.jar"
    assert modrinth.get_primary_file(files, None, 0)["filename"] == "a.jar"
    assert modrinth.get_primary_file(files, "missing") is None

import json
import os

import pytest

import modrinth


def test_auth_login_saves_and_validates(tmp_path, monkeypatch, capsys):
    calls = []

    def fake(endpoint, params=None, method="GET", data=None, auth=False, **kwargs):
        calls.append((endpoint, method, data, auth))
        return {"id": "u1", "username": "alice"}

    monkeypatch.setattr(modrinth, "_request", fake)
    result = modrinth.auth_login("tok-1234567890")
    assert result["ok"] and result["username"] == "alice"
    assert result["token"] == "tok-12...7890"
    assert modrinth.load_config()["token"] == "tok-1234567890"
    assert calls[0][0] == "/user" and calls[0][3] is True
    assert "Logged in as alice" in capsys.readouterr().out


def test_auth_login_rejects_bad_token_and_restores(tmp_path, monkeypatch):
    cfg = modrinth.load_config()
    cfg["token"] = "old-token-value"
    modrinth.save_config(cfg)
    monkeypatch.setattr(modrinth, "_request", lambda *a, **k: None)
    assert modrinth.auth_login("new-token-value") is None
    assert modrinth.load_config()["token"] == "old-token-value"


def test_auth_login_from_env(tmp_path, monkeypatch):
    monkeypatch.setenv("MODRINTH_TOKEN", "env-token-123")
    monkeypatch.setattr(modrinth, "_request", lambda *a, **k: {"id": "u", "username": "env"})
    result = modrinth.auth_login()
    assert result["username"] == "env"


def test_auth_status_sources(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(modrinth, "_request", lambda *a, **k: {"id": "u", "username": "me"})
    status = modrinth.auth_status()
    assert status["authenticated"] is False and status["source"] == "none"

    cfg = modrinth.load_config()
    cfg["token"] = "config-token-123"
    modrinth.save_config(cfg)
    status = modrinth.auth_status()
    assert status["authenticated"] is True and status["source"] == "config"
    assert status["token"] == "config...-123"

    monkeypatch.setenv("MODRINTH_TOKEN", "env-token-456")
    assert modrinth.auth_status()["source"] == "env"
    capsys.readouterr()


def test_auth_whoami_and_logout(tmp_path, monkeypatch, capsys):
    cfg = modrinth.load_config()
    cfg["token"] = "token-value-xyz"
    modrinth.save_config(cfg)
    monkeypatch.setattr(modrinth, "_request", lambda *a, **k: {"id": "u", "username": "me"})
    assert modrinth.auth_whoami()["username"] == "me"
    result = modrinth.auth_logout()
    assert result["removed"] is True
    assert "token" not in modrinth.load_config()
    assert modrinth.auth_whoami() is None
    capsys.readouterr()


def test_sync_description(tmp_path, monkeypatch, capsys):
    body = tmp_path / "description.md"
    body.write_text("# Hello\n")
    captured = {}

    def fake(endpoint, params=None, method="GET", data=None, **kwargs):
        captured.update({"endpoint": endpoint, "method": method, "data": data})
        return {"id": "p1"}

    monkeypatch.setattr(modrinth, "_request", fake)
    result = modrinth.sync_description("demo", str(body))
    assert result["ok"] and result["bytes"] == 8
    assert captured["method"] == "PATCH"
    assert captured["data"] == {"body": "# Hello\n"}
    assert "Synced" in capsys.readouterr().out


def test_sync_description_dry_run_and_empty(tmp_path, monkeypatch, capsys):
    body = tmp_path / "d.md"
    body.write_text("text")
    monkeypatch.setattr(modrinth, "_request", lambda *a, **k: (_ for _ in ()).throw(
        AssertionError("dry run must not send")))
    assert modrinth.sync_description("demo", str(body), dry_run=True)["ok"]
    assert "Would PATCH" in capsys.readouterr().out

    body.write_text("   \n")
    assert modrinth.sync_description("demo", str(body))["ok"] is False
    assert modrinth.sync_description("demo", str(tmp_path / "nope.md"))["ok"] is False
    capsys.readouterr()


def test_project_update_fields_and_icon(tmp_path, monkeypatch, capsys):
    icon = tmp_path / "icon.png"
    icon.write_bytes(b"png")
    calls = []

    def fake(endpoint, params=None, method="GET", data=None, **kwargs):
        calls.append((endpoint, method, data))
        return {"id": "p1"}

    uploads = []

    def fake_upload(endpoint, fields, files=(), method="POST"):
        uploads.append((endpoint, method, fields, files))
        return {"id": "img"}

    monkeypatch.setattr(modrinth, "_request", fake)
    monkeypatch.setattr(modrinth, "_upload", fake_upload)
    result = modrinth.project_update("p1", {"title": "New", "description": None},
                                     icon=str(icon))
    assert result["ok"]
    assert calls[0][2] == {"title": "New"}
    assert uploads[0][0] == "/project/p1/icon"
    assert uploads[0][1] == "PATCH"
    assert uploads[0][3][0][1] == "icon.png"
    capsys.readouterr()


def test_project_update_body_file_and_nothing(tmp_path, monkeypatch, capsys):
    body = tmp_path / "body.md"
    body.write_text("# Body")
    calls = []
    monkeypatch.setattr(modrinth, "_request",
                        lambda endpoint, params=None, method="GET", data=None, **kw: (
                            calls.append(data), {"id": "p1"})[1])
    result = modrinth.project_update("p1", {}, body_file=str(body))
    assert result["ok"] and calls[0]["body"] == "# Body"
    assert modrinth.project_update("p1", {})["ok"] is False
    capsys.readouterr()


def test_project_create_requires_name_and_slug(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(modrinth, "_request", lambda *a, **k: {"id": "p1"})
    assert modrinth.project_create({"name": "x"})["ok"] is False
    result = modrinth.project_create({"name": "x", "slug": "x"})
    assert result["ok"] and result["project"]["id"] == "p1"
    capsys.readouterr()


def test_project_create_uploads_icon(tmp_path, monkeypatch, capsys):
    icon = tmp_path / "icon.png"
    icon.write_bytes(b"png")
    monkeypatch.setattr(modrinth, "_request",
                        lambda *a, **k: {"id": "p1", "title": "X"})
    uploads = []
    monkeypatch.setattr(modrinth, "_upload",
                        lambda *a, **k: uploads.append(a) or {"id": "i"})
    result = modrinth.project_create({"name": "x", "slug": "x"}, icon=str(icon))
    assert result["ok"] and result["icon_uploaded"] is True
    assert uploads[0][0] == "/project/p1/icon"
    capsys.readouterr()


def test_upload_version_dry_run(tmp_path, monkeypatch, capsys):
    jar = tmp_path / "mod.jar"
    jar.write_bytes(b"jar")
    monkeypatch.setattr(modrinth, "_request", lambda *a, **k: {"id": "proj1"})
    result = modrinth.upload_version("demo", [str(jar)], "1.0", "1.0.0",
                                     "notes", ["1.20.1"], ["fabric"], dry_run=True)
    assert result["ok"] and result["dry_run"]
    assert result["payload"]["project_id"] == "proj1"
    assert result["payload"]["file_parts"] == ["mod.jar"]
    capsys.readouterr()


def test_upload_version_uploads_files(tmp_path, monkeypatch, capsys):
    jar = tmp_path / "mod.jar"
    jar.write_bytes(b"jar")
    calls = []

    def fake(endpoint, params=None, method="GET", data=None, **kwargs):
        calls.append((endpoint, method, data))
        if endpoint == "/project/demo":
            return {"id": "proj1"}
        if endpoint == "/version":
            return {"id": "ver1"}
        return None

    uploads = []
    monkeypatch.setattr(modrinth, "_request", fake)
    monkeypatch.setattr(modrinth, "_upload",
                        lambda endpoint, fields, files=(), method="POST": (
                            uploads.append(endpoint) or {"id": "f1"}))
    result = modrinth.upload_version("demo", [str(jar)], "1.0", "1.0.0",
                                     "notes", ["1.20.1"], ["fabric"])
    assert result["ok"] and result["version_id"] == "ver1"
    assert uploads == ["/version/ver1/file"]
    assert calls[1][0] == "/version" and calls[1][2]["file_parts"] == ["mod.jar"]
    capsys.readouterr()


def test_upload_version_errors(tmp_path, monkeypatch, capsys):
    jar = tmp_path / "mod.jar"
    jar.write_bytes(b"jar")
    monkeypatch.setattr(modrinth, "_request", lambda *a, **k: None)
    assert modrinth.upload_version("demo", [str(jar)], "1", "1",
                                   game_versions=["1.20.1"], loaders=["fabric"])["ok"] is False
    monkeypatch.setattr(modrinth, "_request", lambda *a, **k: {"id": "proj1"})
    assert modrinth.upload_version("demo", [str(tmp_path / "nope.jar")], "1", "1",
                                   game_versions=["1.20.1"], loaders=["fabric"])["ok"] is False
    assert modrinth.upload_version("demo", [str(jar)], "1", "1")["ok"] is False
    capsys.readouterr()


def test_gallery_operations(tmp_path, monkeypatch, capsys):
    image = tmp_path / "shot.png"
    image.write_bytes(b"png")
    calls = []

    def fake(endpoint, params=None, method="GET", data=None, **kwargs):
        calls.append((endpoint, method))
        if method == "GET":
            return [{"id": "i1", "title": "Shot", "url": "https://img/1"}]
        return {}

    uploads = []
    monkeypatch.setattr(modrinth, "_request", fake)
    monkeypatch.setattr(modrinth, "_upload",
                        lambda endpoint, fields, files=(), method="POST": (
                            uploads.append((endpoint, fields, files)) or {"id": "i2"}))
    assert modrinth.gallery_list("p1")[0]["id"] == "i1"
    assert modrinth.gallery_add("p1", str(image), "Nice", "desc", True)["ok"]
    assert uploads[0][0] == "/project/p1/gallery"
    assert uploads[0][1] == {"featured": "true", "title": "Nice", "description": "desc"}
    assert modrinth.gallery_remove("p1", "i1")["ok"]
    assert ("/project/p1/gallery/i1", "DELETE") in calls
    assert modrinth.gallery_add("p1", str(tmp_path / "missing.png"))["ok"] is False
    capsys.readouterr()


def test_notifications_and_mark_read(monkeypatch, capsys):
    calls = []

    def fake(endpoint, params=None, method="GET", data=None, **kwargs):
        calls.append((endpoint, method, data))
        return [{"id": "n1", "type": "project", "title": "Hi", "text": "Body"}]

    monkeypatch.setattr(modrinth, "_request", fake)
    notes = modrinth.list_notifications()
    assert notes[0]["id"] == "n1"
    assert "Hi" in capsys.readouterr().out
    modrinth.list_notifications(mark_read=True, ids=["n1"])
    assert calls[-1] == ("/notifications", "PATCH", {"ids": ["n1"]})
    capsys.readouterr()


def test_follow_target(monkeypatch, capsys):
    calls = []

    def fake(endpoint, params=None, method="GET", data=None, **kwargs):
        calls.append((endpoint, method, data))
        return {}

    monkeypatch.setattr(modrinth, "_request", fake)
    assert modrinth.follow_target("project", "demo")["ok"]
    assert calls[0] == ("/project/demo/follow", "POST", {})
    assert modrinth.follow_target("user", "alice", undo=True)["ok"]
    assert calls[1] == ("/user/alice/follow", "DELETE", None)
    with pytest.raises(ValueError):
        modrinth.follow_target("team", "x")
    capsys.readouterr()


def test_cli_auth_and_write_dispatch(tmp_path, monkeypatch, capsys):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(modrinth, "_request", lambda *a, **k: {"id": "u", "username": "cli"})
    modrinth.main(["--json", "auth", "login", "--token", "cli-token-1234"])
    assert json.loads(capsys.readouterr().out)["username"] == "cli"

    modrinth.main(["--json", "auth", "status"])
    assert json.loads(capsys.readouterr().out)["authenticated"] is True

    modrinth.main(["--json", "auth", "whoami"])
    assert json.loads(capsys.readouterr().out)["username"] == "cli"

    body = tmp_path / "d.md"
    body.write_text("# D")
    modrinth.main(["--json", "sync-description", "demo", str(body), "--dry-run"])
    assert json.loads(capsys.readouterr().out)["ok"] is True

    modrinth.main(["auth", "logout"])
    assert "Removed saved token" in capsys.readouterr().out

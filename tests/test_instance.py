import json
import os

import pytest

import modrinth


def test_empty_dir_is_unknown(tmp_path):
    info = modrinth.detect_instance(str(tmp_path))
    assert info["kind"] == "unknown"
    assert info["placeholder"] is False


def test_missing_dir(tmp_path):
    info = modrinth.detect_instance(str(tmp_path / "nope"))
    assert info["kind"] == "missing"
    assert info["exists"] is False


def test_init_server_placeholder_and_detect(tmp_path):
    info = modrinth.init_instance(str(tmp_path), "server", placeholder=True, loader="paper")
    assert info["kind"] == "server"
    assert info["placeholder"] is True
    assert info["loader"] == "paper"
    assert (tmp_path / "server.properties").exists()
    assert (tmp_path / "plugins").is_dir()
    again = modrinth.detect_instance(str(tmp_path))
    assert again["kind"] == "server" and again["placeholder"] is True


def test_init_client_placeholder(tmp_path):
    info = modrinth.init_instance(str(tmp_path), "client", loader="fabric")
    assert info["kind"] == "client"
    assert info["placeholder"] is True
    assert (tmp_path / "options.txt").exists()
    assert (tmp_path / "mods").is_dir()


def test_ready_server_is_not_placeholder(tmp_path):
    (tmp_path / "server.properties").write_text("motd=x")
    (tmp_path / "eula.txt").write_text("eula=true")
    (tmp_path / "server.jar").write_bytes(b"jar")
    (tmp_path / "world").mkdir()
    (tmp_path / "plugins").mkdir()
    (tmp_path / "plugins" / "x.jar").write_bytes(b"jar")
    info = modrinth.detect_instance(str(tmp_path))
    assert info["kind"] == "server"
    assert info["placeholder"] is False


def test_ready_client_is_not_placeholder(tmp_path):
    (tmp_path / "options.txt").write_text("lang:en_us")
    (tmp_path / "versions").mkdir()
    (tmp_path / "libraries").mkdir()
    (tmp_path / "mods").mkdir()
    (tmp_path / "mods" / "x.jar").write_bytes(b"jar")
    info = modrinth.detect_instance(str(tmp_path))
    assert info["kind"] == "client"
    assert info["placeholder"] is False


def test_proxy_detection(tmp_path):
    (tmp_path / "velocity.toml").write_text("bind='0.0.0.0:25565'")
    (tmp_path / "forwarding.secret").write_text("s")
    info = modrinth.detect_instance(str(tmp_path))
    assert info["kind"] == "proxy"
    assert info["server_like"] is True


def test_marker_overrides_scores(tmp_path):
    (tmp_path / modrinth.INSTANCE_MARKER).write_text(json.dumps(
        {"kind": "server", "placeholder": True, "loader": "paper", "name": "static"}))
    (tmp_path / "options.txt").write_text("lang:en_us")
    (tmp_path / "versions").mkdir()
    info = modrinth.detect_instance(str(tmp_path))
    assert info["kind"] == "server"
    assert info["placeholder"] is True
    assert info["name"] == "static"


def test_refuses_overwrite_without_force(tmp_path):
    modrinth.init_instance(str(tmp_path), "server")
    result = modrinth.init_instance(str(tmp_path), "client")
    assert result["ok"] is False
    assert modrinth.detect_instance(str(tmp_path))["kind"] == "server"


def test_cli_instance_detect_and_init(tmp_path, capsys):
    modrinth.main(["--json", "instance", "init", "-d", str(tmp_path), "--kind", "server"])
    info = json.loads(capsys.readouterr().out)
    assert info["kind"] == "server" and info["placeholder"]
    modrinth.main(["--json", "instance", "detect", "-d", str(tmp_path)])
    assert json.loads(capsys.readouterr().out)["kind"] == "server"


def test_detection_never_calls_api(monkeypatch, tmp_path):
    def boom(*a, **k):
        raise AssertionError("instance detection must be static")

    monkeypatch.setattr(modrinth, "_request", boom)
    modrinth.init_instance(str(tmp_path), "client")
    assert modrinth.detect_instance(str(tmp_path))["kind"] == "client"

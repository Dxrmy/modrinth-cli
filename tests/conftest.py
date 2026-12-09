import os
import sys

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import modrinth


@pytest.fixture(autouse=True)
def isolate(tmp_path, monkeypatch):
    monkeypatch.setattr(modrinth, "CONFIG_FILE", str(tmp_path / "config.json"))
    monkeypatch.setattr(modrinth, "USE_CACHE", False)
    monkeypatch.setattr(modrinth, "JSON_OUTPUT", False)
    monkeypatch.setattr(modrinth.CACHE, "cache_dir", str(tmp_path / "cache"))
    monkeypatch.delenv("MODRINTH_TOKEN", raising=False)
    yield

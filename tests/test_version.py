"""One version, reported everywhere: the package, pyproject, MCP serverInfo, /api/version
and `obs --version`."""

import re
import tomllib
from pathlib import Path

import pytest

import openbrainstore
from openbrainstore import cli, config

ROOT = Path(__file__).resolve().parents[1]


def test_version_is_semver():
    assert re.fullmatch(r"\d+\.\d+\.\d+", openbrainstore.__version__)


def test_pyproject_reads_the_package_version():
    """No second copy to forget: the build takes the version from __version__."""
    meta = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    assert "version" not in meta["project"]
    assert "version" in meta["project"]["dynamic"]
    assert meta["tool"]["setuptools"]["dynamic"]["version"] == {"attr": "openbrainstore.__version__"}


def test_build_info_commit(monkeypatch):
    monkeypatch.delenv("OBS_COMMIT", raising=False)
    assert config.build_info() == {"name": "openbrainstore", "version": openbrainstore.__version__, "commit": None}
    monkeypatch.setenv("OBS_COMMIT", " abc123 ")
    assert config.build_info()["commit"] == "abc123"


def test_cli_version(capsys):
    with pytest.raises(SystemExit) as e:
        cli.main(["--version"])
    assert e.value.code == 0
    assert capsys.readouterr().out.strip() == f"obs {openbrainstore.__version__}"


def test_server_reports_version(backend, monkeypatch):
    """MCP clients see our version in serverInfo, and /api/version serves it with the commit."""
    if config.backend_name() != "sqlite":
        pytest.skip("route behavior is backend-independent; run once")
    import importlib

    import openbrainstore.server as server_mod
    server_mod = importlib.reload(server_mod)
    from starlette.testclient import TestClient

    assert server_mod.mcp._mcp_server.create_initialization_options().server_version == openbrainstore.__version__

    monkeypatch.setenv("OBS_COMMIT", "0123456789abcdef")
    app = server_mod.mcp.streamable_http_app()
    with TestClient(app) as client:
        r = client.get("/api/version")
    assert r.status_code == 200
    assert r.headers["cache-control"] == "no-store"
    assert r.json() == {"name": "openbrainstore", "version": openbrainstore.__version__, "commit": "0123456789abcdef"}

"""Agent API keys (docs/specs/agent-keys-and-profiles.md): the store, the provider's
bearer resolution, `obs keys`, and a real OAuth-mode server called over streamable HTTP
with obs_sk_ keys."""

import asyncio
import os
import socket
import subprocess
import sys
import time

import pytest

from openbrainstore import catalog, config
from openbrainstore.auth import agent_keys

U, OTHER = "gh_777", "gh_888"


@pytest.fixture()
def store(backend):
    s = agent_keys.get_key_store()
    s._run("DELETE FROM api_keys WHERE user_id IN (?, ?)", (U, OTHER))
    s._commit()
    agent_keys.KeyStore._touched.clear()
    yield s
    s._run("DELETE FROM api_keys WHERE user_id IN (?, ?)", (U, OTHER))
    s._commit()


def test_create_verify_and_never_leak(store):
    rec, full = store.create(U, "CI reviewer", agent="reviewer", days=30)
    assert agent_keys.KEY_RE.match(full) and full.endswith(rec.last4)
    assert store.verify(full).user_id == U
    pub = rec.public()
    assert pub["masked"].endswith(rec.last4) and full not in str(pub)
    assert "secret_hash" not in pub and "user_id" not in pub
    listed = store.list(U)[0].public()
    assert listed["name"] == "CI reviewer" and listed["agent"] == "reviewer"
    assert listed["scopes"] == list(agent_keys.DEFAULT_SCOPES)
    for bad in (full[:-1] + ("0" if full[-1] != "0" else "1"), "obs_sk_nope", "", "obs_at_x"):
        assert store.verify(bad) is None


def test_revoke_and_expiry(store):
    rec, full = store.create(U, "short-lived")
    assert store.revoke(OTHER, rec.id) is False   # someone else's key
    assert store.revoke(U, rec.id) is True
    assert store.verify(full) is None
    assert store.revoke(U, rec.id) is False       # already revoked
    rec2, full2 = store.create(U, "expiring")
    store._run("UPDATE api_keys SET expires_at = ? WHERE id = ?", (time.time() - 1, rec2.id))
    store._commit()
    assert store.verify(full2) is None


def test_create_validation(store):
    for kwargs, msg in (({"name": ""}, "name"), ({"scopes": ["root"]}, "scopes"),
                        ({"scopes": []}, "scopes"), ({"days": 7}, "expiry"),
                        ({"agent": "Bad Agent"}, "agent profile")):
        args = {"name": "ok", **kwargs}
        with pytest.raises(ValueError, match=msg):
            store.create(U, **args)


def test_update_changes_name_profile_and_scopes(store):
    rec, full = store.create(U, "bot", agent="reviewer", scopes=["memory:read", "catalog:read"])
    same, changed = store.update(U, rec.id, name="  bot ", agent="reviewer",
                                 scopes=["catalog:read", "memory:read"])
    assert changed is False and same.updated_at is None and same.history == []   # nothing written
    upd, changed = store.update(U, rec.id, name="deploy bot", agent="deployer",
                                scopes=["memory:read", "memory:write"], via="cli")
    assert changed and upd.updated_at and upd.expires_at == rec.expires_at
    assert upd.history == [{"at": upd.updated_at, "via": "cli", "name": ["bot", "deploy bot"],
                            "agent": ["reviewer", "deployer"],
                            "scopes": {"added": ["memory:write"], "removed": ["catalog:read"]}}]
    got = store.verify(full)                    # the same key, now with the new binding
    assert (got.name, got.agent, got.scopes) == ("deploy bot", "deployer", ["memory:read", "memory:write"])
    unbound, _ = store.update(U, rec.id, agent="")                  # unbind; other fields untouched
    assert unbound.agent == "" and unbound.name == "deploy bot" and len(unbound.history) == 2
    assert unbound.history[-1] == {"at": unbound.updated_at, "via": "web", "agent": ["deployer", ""]}
    pub = store.list(U)[0].public()
    assert pub["history"] == unbound.history and full not in str(pub)


def test_update_refusals(store):
    rec, _ = store.create(U, "bot")
    with pytest.raises(ValueError, match="no active key"):
        store.update(OTHER, rec.id, name="mine now")               # someone else's key
    for kwargs, msg in (({"name": ""}, "name"), ({"scopes": []}, "scopes"),
                        ({"scopes": ["root"]}, "scopes"), ({"agent": "Bad Agent"}, "agent profile")):
        with pytest.raises(ValueError, match=msg):
            store.update(U, rec.id, **kwargs)
    assert store.get(U, rec.id).history == []
    store.revoke(U, rec.id)
    with pytest.raises(ValueError, match="no active key"):
        store.update(U, rec.id, name="back")
    rec2, _ = store.create(U, "expiring")
    store._run("UPDATE api_keys SET expires_at = ? WHERE id = ?", (time.time() - 1, rec2.id))
    store._commit()
    with pytest.raises(ValueError, match="no active key"):
        store.update(U, rec2.id, name="renewed")


def test_update_history_is_capped(store):
    rec, _ = store.create(U, "bot")
    for i in range(agent_keys.MAX_HISTORY + 5):
        store.update(U, rec.id, name=f"bot {i}")
    hist = store.get(U, rec.id).history
    assert len(hist) == agent_keys.MAX_HISTORY and hist[-1]["name"][1] == f"bot {agent_keys.MAX_HISTORY + 4}"


def test_sqlite_keys_db_from_before_editing_is_migrated(tmp_path, monkeypatch):
    import sqlite3
    monkeypatch.setenv("OBS_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("OBS_BACKEND", "sqlite")
    conn = sqlite3.connect(tmp_path / "keys.db")      # the slice-3 table, without the new columns
    conn.executescript(agent_keys._SCHEMA)
    conn.execute("INSERT INTO api_keys VALUES ('a1b2c3d4e5f6', ?, 'old', '', '[\"memory:read\"]', 'h', "
                 "'abcd', '2026-10-31T00:00:00Z', ?, NULL, NULL, 'web')", (U, time.time() + 3600))
    conn.commit()
    conn.close()
    s = agent_keys.get_key_store()
    old = s.get(U, "a1b2c3d4e5f6")
    assert old.history == [] and old.updated_at is None
    assert s.update(U, old.id, name="renamed")[0].history[0]["name"] == ["old", "renamed"]


def test_provider_resolves_keys(store):
    from openbrainstore.auth.provider import GitHubOAuthProvider
    from openbrainstore.auth.storage import InMemoryAuthStorage

    rec, full = store.create(U, "deployer bot", agent="deployer", scopes=["memory:read"])
    provider = GitHubOAuthProvider(InMemoryAuthStorage(), "http://localhost", set())
    tok = asyncio.run(provider.load_access_token(full))
    assert tok.subject == U and tok.client_id == f"key:{rec.id}" and tok.scopes == ["memory"]
    assert tok.claims == {"act": {"sub": f"key:{rec.id}", "agent": "deployer", "name": "deployer bot"},
                          "obs_scopes": ["memory:read"]}
    store.revoke(U, rec.id)
    assert asyncio.run(provider.load_access_token(full)) is None


# ---- a real OAuth-mode server, called over HTTP with bearer agent keys ----

def _free_port() -> int:
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    return port


def _seed_catalog():
    from openbrainstore.backends import get_backend
    with get_backend() as b:
        for slug, body in (("review-checklist", "Check the diff."), ("shared-rule", "Be kind."),
                           ("deploy-steps", "Run the pipeline.")):
            catalog.add_version(b, U, slug, slug.title(), f"when doing {slug}", body, promote=True)
        catalog.add_version(b, U, "reviewer", "Reviewer", "code review agent", "You review code.",
                            kind="agent", skills=["review-checklist"], promote=True)
        catalog.add_version(b, U, "deployer", "Deployer", "deploy agent", "You deploy.",
                            kind="agent", skills=["deploy-steps"], promote=True)


@pytest.fixture()
def oauth_server(tmp_path, monkeypatch):
    port = _free_port()
    env = {k: v for k, v in os.environ.items() if not k.startswith("OBS_")}
    env.update({"OBS_DATA_DIR": str(tmp_path / "data"), "OBS_BACKEND": "sqlite", "OBS_CATALOG": "1",
                "OBS_AUTH": "oauth", "OBS_ISSUER_URL": f"http://localhost:{port}",
                "OBS_GH_CLIENT_ID": "x", "OBS_GH_CLIENT_SECRET": "y",
                "OBS_ALLOWED_HOSTS": f"localhost:{port},localhost"})
    for k, v in env.items():
        if k.startswith("OBS_"):
            monkeypatch.setenv(k, v)
    _seed_catalog()
    keys = agent_keys.get_key_store()
    reviewer = keys.create(U, "reviewer bot", agent="reviewer")[1]
    reader = keys.create(U, "read only", scopes=["memory:read", "catalog:read"])[1]
    approver = keys.create(U, "study gate", scopes=["catalog:read", "catalog:propose", "catalog:approve"])[1]
    rec, revoked = keys.create(U, "gone")
    keys.revoke(U, rec.id)
    proc = subprocess.Popen([sys.executable, "-m", "openbrainstore.cli", "serve", "--http", "--port", str(port)],
                            env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    try:
        deadline = time.monotonic() + 30
        while True:
            try:
                with socket.create_connection(("127.0.0.1", port), timeout=1):
                    break
            except OSError:
                if proc.poll() is not None or time.monotonic() > deadline:
                    raise RuntimeError("server did not start")
                time.sleep(0.3)
        yield f"http://localhost:{port}/mcp", {"reviewer": reviewer, "reader": reader, "revoked": revoked,
                                               "approver": approver}
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            proc.kill()


def _call(url, key, calls):
    from mcp import ClientSession
    from mcp.client.streamable_http import streamablehttp_client

    async def run():
        async with streamablehttp_client(url, headers={"Authorization": f"Bearer {key}"}) as (r, w, _):
            async with ClientSession(r, w) as s:
                await s.initialize()
                out = {"tools": {t.name for t in (await s.list_tools()).tools}}
                for name, args in calls:
                    res = await s.call_tool(name, args)
                    out[name] = res.content[0].text
                return out
    return asyncio.run(run())


def test_keys_over_http(oauth_server):
    if config.backend_name() != "sqlite":
        pytest.skip("server process runs on sqlite; run once")
    url, keys = oauth_server
    out = _call(url, keys["reviewer"], [
        ("agent_startup", {"task": "review a PR"}),
        ("get_skill", {"refs": ["skill:deploy-steps@v1", "skill:review-checklist@v1"]}),
        ("remember", {"content": "Written by the reviewer key.", "type": "fact"}),
    ])
    start = out["agent_startup"]
    assert "Your role: Reviewer" in start and "review-checklist" in start and "shared-rule" in start
    assert "deploy-steps" not in start                      # another profile's skill
    assert "Check the diff." in out["get_skill"] and "Not found" in out["get_skill"]
    assert "mem_" in out["remember"]
    assert "remember" in out["tools"] and not {"forget", "export"} & out["tools"]   # default scopes

    out = _call(url, keys["reader"], [("remember", {"content": "nope", "type": "fact"}),
                                      ("agent_startup", {"task": "anything", "agent": "deployer"})])
    assert out["tools"] == {"recall", "list_memories", "graph", "get_memory_schema",
                            "agent_startup", "get_skill"}   # only what its scopes allow
    assert "memory:write" in out["remember"]                # hidden, and still refused if called
    assert "Your role" not in out["agent_startup"]          # unbound key can't pick a profile
    assert "shared-rule" in out["agent_startup"] and "deploy-steps" not in out["agent_startup"]

    # change the keys while the server runs: the same keys pick it up on their next request
    store = agent_keys.get_key_store()
    store.update(U, agent_keys.KEY_RE.match(keys["reviewer"]).group(1), agent="deployer")
    store.update(U, agent_keys.KEY_RE.match(keys["reader"]).group(1),
                 scopes=["memory:read", "memory:write", "catalog:read"])
    start = _call(url, keys["reviewer"], [("agent_startup", {"task": "ship it"})])["agent_startup"]
    assert "Your role: Deployer" in start and "deploy-steps" in start and "review-checklist" not in start
    out = _call(url, keys["reader"], [("remember", {"content": "Now allowed.", "type": "fact"})])
    assert "mem_" in out["remember"] and {"remember", "update", "link"} <= out["tools"]

    import httpx
    res = httpx.post(url, headers={"Authorization": f"Bearer {keys['revoked']}",
                                   "Accept": "application/json, text/event-stream"},
                     json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"})
    assert res.status_code == 401


def test_every_tool_has_a_scope(tmp_path, monkeypatch):
    """A new tool must say which key scope it needs, or keys would be offered it blindly."""
    import importlib

    import openbrainstore.server as server_mod
    monkeypatch.setenv("OBS_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("OBS_CATALOG", "1")
    server_mod = importlib.reload(server_mod)
    names = {t.name for t in asyncio.run(server_mod.mcp.list_tools())}
    assert names == set(server_mod.TOOL_SCOPES)
    assert set(server_mod.TOOL_SCOPES.values()) == set(agent_keys.SCOPES)


def test_approve_permission_over_http(oauth_server):
    """catalog:approve lets a key approve, reject and retire items, recorded under its name;
    keys without it neither see nor can call those tools."""
    if config.backend_name() != "sqlite":
        pytest.skip("server process runs on sqlite; run once")
    url, keys = oauth_server
    approve_tools = {"approve_skill", "reject_skill", "retire_skill"}
    item = {"slug": "gate-kept", "title": "Gate kept", "when_to_use": "When testing the gate.",
            "body": "Measured, then kept.", "kind": "guardrail"}
    out = _call(url, keys["approver"], [("propose_skill", item), ("approve_skill", {"slug": "gate-kept"}),
                                        ("agent_startup", {"task": "check the gate"})])
    assert approve_tools <= out["tools"] and "promoted" in out["approve_skill"]
    assert "gate-kept" in out["agent_startup"]
    out = _call(url, keys["approver"], [("retire_skill", {"slug": "gate-kept"}),
                                        ("agent_startup", {"task": "check the gate"}),
                                        ("propose_skill", {**item, "body": "A worse version."}),
                                        ("reject_skill", {"slug": "gate-kept"})])
    assert "gate-kept" not in out["agent_startup"] and "rejected" in out["reject_skill"].lower()
    hist = catalog._read_state(U, "gate-kept").get("history", [])
    assert [(h["action"], h["by"]) for h in hist if h["action"] != "add"] == [
        ("promote", "key:study gate"), ("retire", "key:study gate"), ("reject", "key:study gate")]

    # a pipeline can also keep its own agent profile: propose the skill list, then approve it
    out = _call(url, keys["approver"], [
        ("propose_skill", {"slug": "study-candidate", "title": "Study candidate", "kind": "agent",
                           "when_to_use": "Measuring candidate skills.", "body": "You are measured.",
                           "skills": ["review-checklist"]}),
        ("approve_skill", {"slug": "study-candidate"})])
    assert "promoted" in out["approve_skill"]
    from openbrainstore.backends import get_backend
    with get_backend() as b:
        prof = [r for r in catalog.list_items(b, U, status="promoted") if r["slug"] == "study-candidate"]
    assert prof and prof[0]["kind"] == "agent" and "review-checklist" in str(prof[0].get("skills"))

    out = _call(url, keys["reviewer"], [("approve_skill", {"slug": "review-checklist"})])
    assert not approve_tools & out["tools"]                 # default scopes: hidden
    assert "catalog:approve" in out["approve_skill"]        # and refused if called anyway


def test_people_never_get_the_approve_tools(tmp_path, monkeypatch):
    """Full-access callers (a person's OAuth session, local stdio) decide with `obs catalog`:
    the key-only tools are left out of their tool list and refuse if called."""
    import importlib

    import openbrainstore.server as server_mod
    monkeypatch.setenv("OBS_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("OBS_CATALOG", "all")            # catalog on for every account
    server_mod = importlib.reload(server_mod)
    assert server_mod.KEY_ONLY_TOOLS <= {t.name for t in asyncio.run(server_mod.mcp.list_tools())}
    names = {t.name for t in asyncio.run(server_mod._list_tools_for_caller())}
    assert "propose_skill" in names and not server_mod.KEY_ONLY_TOOLS & names
    with pytest.raises(ValueError, match="obs catalog promote"):
        server_mod.approve_skill("anything")


# ---- obs keys: the CLI is core's only place to manage keys ----

def _cli(capsys, *argv) -> dict | list:
    import json

    from openbrainstore import cli
    cli.main(["keys", "--user", U, *argv])
    return json.loads(capsys.readouterr().out)


def test_cli_manages_keys(store, capsys, monkeypatch):
    out = _cli(capsys, "create", "--name", "nightly", "--scopes", "memory:read,catalog:read", "--days", "30")
    full, key_id = out["key"], out["record"]["id"]
    assert agent_keys.KEY_RE.match(full) and out["record"]["scopes"] == ["memory:read", "catalog:read"]
    listed = _cli(capsys, "list")
    assert [k["id"] for k in listed] == [key_id] and full not in str(listed)
    upd = _cli(capsys, "update", key_id, "--name", "nightly job", "--scopes", "memory:read")
    assert upd["changed"] and upd["record"]["history"][-1]["via"] == "cli"
    assert _cli(capsys, "revoke", key_id) == {"revoked": True}
    assert store.verify(full) is None


def test_cli_binds_only_live_profiles(store, capsys, monkeypatch):
    if config.backend_name() != "sqlite":
        pytest.skip("the profile check is backend-independent; run once")
    from openbrainstore import cli
    from openbrainstore.backends import get_backend
    monkeypatch.setenv("OBS_CATALOG", "1")
    with pytest.raises(SystemExit, match="no live agent profile"):
        cli.main(["keys", "--user", U, "create", "--name", "x", "--agent", "reviewer"])
    with get_backend() as b:
        catalog.add_version(b, U, "reviewer", "Reviewer", "code review agent", "You review code.",
                            kind="agent", promote=True)
    rec = _cli(capsys, "create", "--name", "reviewer bot", "--agent", "reviewer")["record"]
    assert rec["agent"] == "reviewer"
    with pytest.raises(SystemExit, match="no live agent profile"):
        cli.main(["keys", "--user", U, "update", rec["id"], "--agent", "deployer"])
    with pytest.raises(SystemExit, match="1-60 characters"):    # store validation, as a CLI error
        cli.main(["keys", "--user", U, "update", rec["id"], "--name", ""])
    monkeypatch.setenv("OBS_CATALOG", "")
    with pytest.raises(SystemExit, match="need the skill catalog"):
        cli.main(["keys", "--user", U, "create", "--name", "x", "--agent", "reviewer"])

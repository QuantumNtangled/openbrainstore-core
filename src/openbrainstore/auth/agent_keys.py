"""Agent API keys: credentials for headless agents, owned by a user account
(docs/specs/agent-keys-and-profiles.md).

Format obs_sk_<keyid>_<secret>. The full key is returned once at creation; only a
SHA-256 hash and the last four characters are stored. The table sits outside RLS
on purpose: a key is resolved BEFORE the tenant is known (same as oauth_tokens),
so every list/revoke here filters by user_id in application code.

SQLite keeps keys in their own keys.db: projections.db is disposable (rebuildable
from blobs) and keys are not."""

import hashlib
import hmac
import json
import re
import secrets
import time
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone

from .. import config

PREFIX = "obs_sk_"
KEY_RE = re.compile(r"^obs_sk_([0-9a-f]{12})_([0-9a-f]{48})$")
SCOPES = ("memory:read", "memory:write", "memory:delete", "export",
          "catalog:read", "catalog:propose", "catalog:approve", "episodes:write")
DEFAULT_SCOPES = ("memory:read", "memory:write", "catalog:read", "catalog:propose", "episodes:write")
EXPIRY_DAYS = (30, 90, 365)
MAX_ACTIVE_KEYS = 25
TOUCH_EVERY_S = 300
MAX_HISTORY = 20


@dataclass
class KeyRecord:
    id: str
    user_id: str
    name: str
    agent: str
    scopes: list[str] = field(default_factory=list)
    last4: str = ""
    created_at: str = ""
    expires_at: float = 0.0
    last_used_at: str | None = None
    revoked_at: str | None = None
    created_via: str = "web"
    updated_at: str | None = None
    history: list[dict] = field(default_factory=list)

    def public(self) -> dict:
        """Safe to show the owner: never includes the secret or its hash."""
        d = asdict(self)
        d["masked"] = f"{PREFIX}{self.id}_••••{self.last4}"
        d["expires"] = datetime.fromtimestamp(self.expires_at, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        d["expired"] = self.expires_at < time.time()
        d.pop("user_id")
        return d


def _now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _hash(full_key: str) -> str:
    return hashlib.sha256(full_key.encode("utf-8")).hexdigest()


_SCHEMA = """
CREATE TABLE IF NOT EXISTS api_keys (
  id TEXT PRIMARY KEY, user_id TEXT NOT NULL, name TEXT NOT NULL, agent TEXT NOT NULL,
  scopes TEXT NOT NULL, secret_hash TEXT NOT NULL, last4 TEXT NOT NULL, created_at TEXT NOT NULL,
  expires_at DOUBLE PRECISION NOT NULL, last_used_at TEXT, revoked_at TEXT, created_via TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_api_keys_user ON api_keys (user_id);
"""
# Added after the first release (key editing, slice 3b).
_MIGRATIONS = (("updated_at", "TEXT"), ("history", "TEXT NOT NULL DEFAULT '[]'"))

_COLS = ("id, user_id, name, agent, scopes, last4, created_at, expires_at, last_used_at, "
         "revoked_at, created_via, updated_at, history")


class KeyStore:
    """Shared logic; subclasses supply _run(sql, params) -> list[dict] and _commit()."""

    _touched: dict[str, float] = {}

    def _row(self, r: dict) -> KeyRecord:
        return KeyRecord(id=r["id"], user_id=r["user_id"], name=r["name"], agent=r["agent"],
                         scopes=json.loads(r["scopes"]), last4=r["last4"], created_at=r["created_at"],
                         expires_at=float(r["expires_at"]), last_used_at=r["last_used_at"],
                         revoked_at=r["revoked_at"], created_via=r["created_via"],
                         updated_at=r["updated_at"], history=json.loads(r["history"] or "[]"))

    @staticmethod
    def _clean(name: str | None = None, agent: str | None = None,
               scopes: list[str] | None = None) -> dict:
        """Validated values for whichever of name/agent/scopes were given."""
        out: dict = {}
        if name is not None:
            out["name"] = " ".join(name.split())
            if not 1 <= len(out["name"]) <= 60:
                raise ValueError("give the key a name of 1-60 characters")
        if agent is not None:
            if agent and not re.match(r"^[a-z0-9][a-z0-9-]{1,62}$", agent):
                raise ValueError("bad agent profile name")
            out["agent"] = agent
        if scopes is not None:
            out["scopes"] = list(dict.fromkeys(scopes))
            if not out["scopes"] or [s for s in out["scopes"] if s not in SCOPES]:
                raise ValueError(f"scopes must be a non-empty subset of: {', '.join(SCOPES)}")
        return out

    def create(self, user_id: str, name: str, agent: str = "", scopes: list[str] | None = None,
               days: int = 90, created_via: str = "web") -> tuple[KeyRecord, str]:
        clean = self._clean(name or "", agent or "", scopes if scopes is not None else list(DEFAULT_SCOPES))
        name, agent, scopes = clean["name"], clean["agent"], clean["scopes"]
        if days not in EXPIRY_DAYS:
            raise ValueError(f"expiry must be one of {EXPIRY_DAYS} days")
        if len([k for k in self.list(user_id) if not k.revoked_at and k.expires_at > time.time()]) >= MAX_ACTIVE_KEYS:
            raise ValueError(f"this account already has {MAX_ACTIVE_KEYS} active keys; revoke one first")
        key_id, secret = secrets.token_hex(6), secrets.token_hex(24)
        full = f"{PREFIX}{key_id}_{secret}"
        rec = KeyRecord(id=key_id, user_id=user_id, name=name, agent=agent or "", scopes=scopes,
                        last4=secret[-4:], created_at=_now_iso(),
                        expires_at=time.time() + days * 86400, created_via=created_via)
        self._run(f"INSERT INTO api_keys ({_COLS}, secret_hash) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                  (rec.id, rec.user_id, rec.name, rec.agent, json.dumps(rec.scopes), rec.last4,
                   rec.created_at, rec.expires_at, None, None, rec.created_via, None, "[]",
                   _hash(full)))
        self._commit()
        return rec, full

    def verify(self, full_key: str) -> KeyRecord | None:
        """The active key record for a presented key, or None. Never raises on bad input."""
        m = KEY_RE.match(full_key or "")
        if not m:
            return None
        rows = self._run(f"SELECT {_COLS}, secret_hash FROM api_keys WHERE id = ?", (m.group(1),))
        if not rows or not hmac.compare_digest(rows[0]["secret_hash"], _hash(full_key)):
            return None
        rec = self._row(rows[0])
        if rec.revoked_at or rec.expires_at < time.time():
            return None
        return rec

    def touch(self, key_id: str) -> None:
        last = self._touched.get(key_id, 0.0)
        if time.time() - last < TOUCH_EVERY_S:
            return
        self._touched[key_id] = time.time()
        self._run("UPDATE api_keys SET last_used_at = ? WHERE id = ?", (_now_iso(), key_id))
        self._commit()

    def get(self, user_id: str, key_id: str) -> KeyRecord | None:
        rows = self._run(f"SELECT {_COLS} FROM api_keys WHERE id = ? AND user_id = ?", (key_id, user_id))
        return self._row(rows[0]) if rows else None

    def update(self, user_id: str, key_id: str, name: str | None = None, agent: str | None = None,
               scopes: list[str] | None = None, via: str = "web") -> tuple[KeyRecord, bool]:
        """Change an active key's name, profile or scopes; None leaves a field as it is.
        Expiry never changes. Returns (record, changed); a save that changes nothing
        writes nothing."""
        rec = self.get(user_id, key_id)
        if rec is None or rec.revoked_at or rec.expires_at < time.time():
            raise ValueError("no active key with that id")
        clean = self._clean(name, agent, scopes)
        entry: dict = {}
        for f in ("name", "agent"):
            if f in clean and clean[f] != getattr(rec, f):
                entry[f] = [getattr(rec, f), clean[f]]
        if "scopes" in clean:
            added = [s for s in clean["scopes"] if s not in rec.scopes]
            removed = [s for s in rec.scopes if s not in clean["scopes"]]
            if added or removed:
                entry["scopes"] = {"added": added, "removed": removed}
        if not entry:
            return rec, False
        for f, v in clean.items():
            setattr(rec, f, v)
        rec.updated_at = _now_iso()
        rec.history = (rec.history + [{"at": rec.updated_at, "via": via, **entry}])[-MAX_HISTORY:]
        self._run("UPDATE api_keys SET name = ?, agent = ?, scopes = ?, updated_at = ?, history = ? "
                  "WHERE id = ? AND user_id = ?",
                  (rec.name, rec.agent, json.dumps(rec.scopes), rec.updated_at,
                   json.dumps(rec.history), key_id, user_id))
        self._commit()
        return rec, True

    def list(self, user_id: str) -> list[KeyRecord]:
        rows = self._run(f"SELECT {_COLS} FROM api_keys WHERE user_id = ? ORDER BY created_at DESC", (user_id,))
        return [self._row(r) for r in rows]

    def revoke(self, user_id: str, key_id: str) -> bool:
        rows = self._run("SELECT id FROM api_keys WHERE id = ? AND user_id = ? AND revoked_at IS NULL",
                         (key_id, user_id))
        if not rows:
            return False
        self._run("UPDATE api_keys SET revoked_at = ? WHERE id = ? AND user_id = ?",
                  (_now_iso(), key_id, user_id))
        self._commit()
        return True


class SqliteKeyStore(KeyStore):
    def __init__(self) -> None:
        import sqlite3
        config.data_dir().mkdir(parents=True, exist_ok=True)
        self.conn = sqlite3.connect(config.data_dir() / "keys.db")
        self.conn.row_factory = sqlite3.Row
        self.conn.executescript(_SCHEMA)
        have = {r[1] for r in self.conn.execute("PRAGMA table_info(api_keys)")}
        for col, ddl in _MIGRATIONS:
            if col not in have:
                self.conn.execute(f"ALTER TABLE api_keys ADD COLUMN {col} {ddl}")
        self.conn.commit()

    def _run(self, sql, params=()):
        cur = self.conn.execute(sql, params)
        return [dict(r) for r in cur.fetchall()] if cur.description else []

    def _commit(self):
        self.conn.commit()


class PostgresKeyStore(KeyStore):
    def __init__(self) -> None:
        from psycopg.rows import dict_row

        from ..backends.postgres_backend import _connect_with_wsl_wake

        self.conn = _connect_with_wsl_wake(config.pg_dsn())
        self.conn.row_factory = dict_row
        with self.conn.cursor() as cur:
            cur.execute(_SCHEMA)
            for col, ddl in _MIGRATIONS:
                cur.execute(f"ALTER TABLE api_keys ADD COLUMN IF NOT EXISTS {col} {ddl}")
        self.conn.commit()

    def _run(self, sql, params=()):
        with self.conn.cursor() as cur:
            cur.execute(sql.replace("?", "%s"), params)
            return [dict(r) for r in cur.fetchall()] if cur.description else []

    def _commit(self):
        self.conn.commit()


def get_key_store() -> KeyStore:
    return PostgresKeyStore() if config.backend_name() == "postgres" else SqliteKeyStore()

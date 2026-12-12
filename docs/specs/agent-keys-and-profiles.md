# Spec: Agent keys and agent profiles

**Status:** shipped in 0.2.0. Keys need HTTP mode with `OBS_AUTH=oauth`; profiles need the
skill catalog (`OBS_CATALOG`).

## Why

Interactive clients (Claude desktop, Claude Code, Codex) sign in with GitHub OAuth, so they
act as the user. Headless agents (LangGraph graphs, CI jobs, scheduled agents) can't
complete a browser login, and without a credential of their own the catalog can't tell
agents apart, so every agent sees the same index. Agent keys give headless agents a
credential. Agent profiles decide which skills each agent gets.

## Who sees what

| caller | credential | catalog index |
|---|---|---|
| your interactive sessions | GitHub OAuth token (subject `gh_<id>`) | **shared** skills: those not assigned to any profile |
| your interactive session, as a role | OAuth token + `agent_startup(agent="reviewer")` | that profile's skills + shared skills |
| a headless agent | agent key bound to profile P | **P's skills + shared skills**, automatically. The key's binding is authoritative; the `agent` argument is ignored. |
| a headless agent | agent key with no profile | shared skills |

- **Profiles restrict.** Assigning a skill to one or more profiles hides it from everyone
  else. A skill nobody has assigned stays shared.
- **`get_skill` applies the same rule for keys.** An agent can't fetch another profile's
  skill by guessing its ref. Your own OAuth sessions can fetch anything in your account.
- Local stdio and unauthenticated loopback HTTP have no caller identity: they act as
  `OBS_USER` with full access, as before.

## Agent profiles

- A profile is a catalog item of kind `agent`. Its body is the agent's role definition,
  served inline at startup (capped at 2,000 characters). It also carries a versioned list
  of the skill slugs it gets, stored as `skills:` in the version frontmatter and projected
  into the `catalog_items.skills` column.
- Profiles are versioned, promoted and retired exactly like other items
  (`obs catalog promote|retire`). Changing a profile's skills writes a new version.
  Sessions pin the profile version they started with.
- Profiles never appear in the index as fetchable skills. A session either is that agent
  or isn't.
- Sessions record `agent` and `key_id`, so `obs catalog stats` can show who actually used
  each item.

## Agent keys

**Format:** `obs_sk_<keyid>_<secret>`, where `keyid` is 12 hex characters and the secret
is 48 hex characters. The full key is printed once. Only its SHA-256 hash and last four
characters are stored. The `obs_sk_` prefix makes leaked keys easy to scan for.

**Table `api_keys`:** id, user_id, name, agent (profile slug or empty), scopes (JSON),
secret_hash, last4, created_at, expires_at (unix seconds), last_used_at, revoked_at,
created_via, updated_at, history (JSON).

- The table sits outside RLS. A key is resolved before the tenant is known, the same
  reason the OAuth token table is outside RLS. Every list, change or revoke is scoped by
  `user_id` in application code.
- On SQLite it lives in its own `keys.db` in `OBS_DATA_DIR`, never in the disposable
  projection database. On Postgres the app role creates it on first use, and adds the
  newer columns itself (`ADD COLUMN IF NOT EXISTS`, which it can run because it owns the
  table).
- Keys are credentials, not projections: they are not rebuilt from blobs and are not part
  of `export`. Back them up with the database.

**Auth path:** `load_access_token` recognizes the `obs_sk_` prefix before the OAuth token
lookup. It verifies the hash, then rejects keys that are revoked or expired (401). It
returns an `AccessToken` with:
- `subject` = the account
- `scopes=["memory"]`, so MCP's own scope check passes
- `expires_at` = the key's expiry
- `claims={"act": {"sub": "key:<id>", "agent": <profile>, "name": <label>}, "obs_scopes": [...]}`

`last_used_at` is written at most once every 5 minutes per key. A memory a key writes
records `key:<key name>` as its source.

**Scopes** are enforced in each tool, and only for key callers. OAuth sessions keep full
access.

| scope | tools | default |
|---|---|---|
| `memory:read` | recall, list_memories, graph, get_memory_schema | on |
| `memory:write` | remember, update, link | on |
| `memory:delete` | forget | off |
| `export` | export | off |
| `catalog:read` | agent_startup, get_skill | on |
| `catalog:propose` | propose_skill | on |
| `catalog:approve` | approve_skill, reject_skill, retire_skill | off |
| `episodes:write` | log_episode | on |

**The tool list follows the key's scopes.** A key caller's `tools/list` omits tools its
scopes don't allow, so an agent isn't offered `forget` only to have the call refused.
Calls are still checked in each tool.

**Rules:**
- Expiry is required: 30, 90 or 365 days. It can't be extended; a key that runs out is
  replaced, so keys keep rotating.
- Each account can hold at most 25 active keys.
- Agents can never create keys. Keys are managed with `obs keys` on the server, by whoever
  operates it.
- Promoting, rejecting and retiring catalog items (agent profiles included) is done with
  `obs catalog`, except by an agent key given `catalog:approve`, for review pipelines you
  run yourself (for example a score check on held-out tasks). Those tools
  (`approve_skill`, `reject_skill`, `retire_skill`) are key-only: full-access callers
  (OAuth sessions, local stdio) never see them and are refused if they call one. Each
  decision is recorded in the item's history as `key:<key name>`.
- `propose_skill` takes `skills` for kind `agent`, so a pipeline can propose its own
  profile's skill list. Like any proposal it's a draft until approved.

## CLI

```
obs keys [--user ACCOUNT] create --name N [--agent SLUG] [--days 30|90|365] [--scopes a,b]
obs keys [--user ACCOUNT] list
obs keys [--user ACCOUNT] update <id> [--name N] [--agent SLUG] [--scopes a,b]
obs keys [--user ACCOUNT] revoke <id>
```

- `--user` is the account the key acts for. On an OAuth server that's `gh_<GitHub user
  id>`, the same tenant your own sign-in uses; it defaults to `OBS_USER`.
- `create` prints the full key once. `list` never shows secrets.
- `--agent` must name a live (promoted) agent profile. `--agent ""` unbinds.
- `update` changes a key's name, profile or scopes. Omitted fields are unchanged; a save
  that changes nothing writes nothing. Only active keys can change. A key whose profile was
  retired keeps that binding until it's changed, so renaming such a key doesn't fail.
- Changes apply on the agent's next request: the key record is read on every request. A
  running catalog session keeps its index until its next `agent_startup`, but `get_skill`
  follows the current binding, so it can't fetch the old profile's private skills. Clients
  usually list tools when they connect, so after a scope change the tool list updates when
  the agent reconnects; enforcement is immediate.
- Each change is kept in the key's `history`: a JSON list (newest last, capped at 20) of
  `{at, via, name: [old, new], agent: [old, new], scopes: {added, removed}}`, holding only
  the parts that changed.

## Not included

- per-key memory quota or write budget
- per-key rate limits beyond the existing per-token limiter
- OAuth client-credentials exchange
- keys without OAuth (a keys-only auth mode for servers that don't use GitHub sign-in)
- per-OAuth-client (desktop vs Codex) profile mapping

## Tests

- key store: create, verify, revoke, expiry, update and its history, and validation, on
  both backends; a SQLite `keys.db` from before key editing is migrated
- provider: resolving an `obs_sk_` key, and a revoked key resolving to nothing
- `obs keys`: create, list, update, revoke; binding only live profiles
- a real OAuth-mode server process called over streamable HTTP with
  `Authorization: Bearer obs_sk_…`: a key bound to a profile gets that profile's index; a
  key without `memory:write` can't `remember` and isn't offered it; rebinding a key takes
  effect on its next request; a revoked key gets 401; `catalog:approve` keys approve,
  reject and retire under their own name; every tool declares the scope it needs

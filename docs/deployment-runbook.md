# Automailic Deployment Runbook (v0)

**Status:** Live · **Owns:** Domain 14 goal-post item **G8** · **Audience:** an operator who is *not*
the author, standing Automailic up for a real client.

This is the zero-to-hardened-server procedure. It is the companion to
[14-deployment-readiness.md](../tasks/roadmap/14-deployment-readiness.md) (the goal post) and
[secret-security.md](secret-security.md) (the trust-boundary model). Where a step closes a specific
goal-post item, it is tagged `[Gn]`.

> **The one rule that makes everything else safe:** *a non-loopback bind requires a session and TLS.*
> The server enforces this itself — it refuses to start plaintext on a public interface, and it
> requires an authenticated session on every `/api/*` call when bound off-loopback. You cannot
> accidentally deploy the authless localhost posture to a reachable address.

---

## 0. Before you touch a server

Decide three things:

1. **Single-tenant or multi-tenant?** v0's validated target is **single-tenant per deployment** (one
   client, one workspace). Multi-tenant on one instance works (tenant isolation is enforced at the
   request layer — `[G3]`), but run one instance per client unless you have a reason not to.
2. **Where does the encryption root live?** Pick a `KeyProvider` tier (§3). For any real deployment
   this is **env-injected KMS key or OS keychain — not the file floor** `[G6]` (secret-security §9.3).
3. **Where does TLS terminate?** Either Automailic serves TLS directly (`--ssl-certfile/--ssl-keyfile`)
   or a reverse proxy terminates it and forwards to a loopback bind. Both are fine; §4 covers each.

---

## 1. Host & process hardening  (secret-security §9.1–9.2)

These are **deployment** controls, not application code — and they are load-bearing, because at-rest
encryption does **not** defend against code running *as the service*.

- [ ] Run the daemon as a **low-privilege account that does not own its own code.** Code owned by
  `root`/deploy, world-non-writable. Editing the code then requires privilege escalation. `[§9.1]`
- [ ] Ship as a **read-only container image or signed package on a read-only mount.** Changing code
  means a rebuild through the pipeline, not a silent edit. `[§9.2]`
- [ ] Scope the service account tightly; wire EDR / anomaly detection. `[§9.4]`
- [ ] Keep the **operational key file out of the backup set** (it already is — backups exclude it; see §6).

---

## 2. Authentication & the trust boundary  `[G1 G2 G3]`

Nothing to build — verify the posture:

- [ ] The server binds **off-loopback** (`host` in saved config is e.g. `0.0.0.0`), which automatically
  sets `require_session=True`. Every `/api/*` call now needs a valid session; identity, tenant, and
  roles come from that session, **never** from `X-Actor-Roles` / `X-Tenant-Id` / `X-Actor-User-Id`
  client headers. `[G1 G2]`
- [ ] A session is **pinned to one tenant**: a request whose `X-Tenant-Id` disagrees with the session
  is a 403. Cross-tenant access is impossible by header change. `[G3]` (proven by
  `tests/test_tenant_isolation_routes.py`.)
- [ ] CSRF: state-changing requests require the double-submit `X-CSRF-Token` companion to the session
  cookie. The first-party UI does this automatically.
- [ ] **Trusted-proxy escape hatch stays OFF** unless an SSO-terminating proxy sets identity — and then
  only with the documented, off-by-default setting.

Login is OAuth via the configured mail provider (`/api/auth/oauth/{provider}`); the pre-session login
screen reads `/api/auth/descriptor` (auth-exempt) to learn which providers are available. A fresh
server with no mailbox signs operators in through an env-configured Entra app
(`AUTOMAILIC_ENTRA_CLIENT_ID` / `AUTOMAILIC_ENTRA_TENANT_ID`, see container-deployment.md §2).
- [ ] Microsoft sign-in is **pinned** to trusted Entra app(s) + directory: give every app
  registration a directory (tenant) ID, because an app set to `common` cannot sign in work/school
  accounts. This blocks the "nOAuth" attack, where another tenant forges a `mail` attribute.

---

## 3. The encryption root (`KeyProvider`)  `[G6]`

Resolved in this order (`security/keyprovider.py`). **Choose one of the top two for production.**

| Tier | How to select | Use when |
|------|---------------|----------|
| **Env-injected master key** | `AUTOMAILIC_MASTER_KEY=<base64 32-byte>` supplied by the orchestrator / cloud KMS, **off the data volume** | Cloud / container deploys. Stealing the DB or disk does **not** yield the root. **Preferred.** |
| **OS keychain** | `AUTOMAILIC_KEY_PROVIDER=keychain` (needs the optional `keyring` dep) | A single hardened host (macOS Keychain / Windows Credential Locker / Linux libsecret). |
| `0600` key file | *(default if neither set)* | Local / single-operator floor only — **not** for a client deploy. |
| in-memory | `:memory:` / Postgres-without-vault / tests | n/a for production. |

- [ ] Production uses **env-injected or keychain**, per secret-security §9.3 — these keep the root in a
  secure element, log every decrypt, and (TPM/KMS) bound offline extraction. `[G6 §9.3]`
- [ ] On **Postgres**, the async driver wraps secrets through the vault
  (`AsyncEncryptingPersistenceDriver`, via `bootstrap.build_async_encrypting_persistence`). Confirm the
  store holds **no plaintext secrets** (`tests/test_pg_at_rest.py` proves the invariant). `[G6]`
- [ ] Upstream secrets can also be **env-injected** and resolved env-first: `AUTOMAILIC_LLM_API_KEY`,
  `AUTOMAILIC_EMBEDDING_API_KEY`, and `AUTOMAILIC_SECRET__<KEY>` — these never need to land in the DB.

---

## 4. TLS  `[G4]`

The server **refuses to bind plaintext HTTP on a non-loopback interface** (`cli.py` guard). Two valid
shapes:

**A. Automailic terminates TLS**
```
automailic serve --ssl-certfile /etc/automailic/tls/fullchain.pem \
                --ssl-keyfile  /etc/automailic/tls/privkey.pem
```
(Host is taken from saved config; if no cert is supplied for a remote bind, the start is refused.)

**B. Reverse proxy terminates TLS**, forwarding plain HTTP to Automailic:
- [ ] Start with **`--tls-terminated-by-proxy`** (or `AUTOMAILIC_TLS_TERMINATED_BY_PROXY=1`). This
  is required: without it, a `127.0.0.1` bind behind the proxy keeps the trusted-localhost posture
  (no session, no rate limits). Every request then arrives from the proxy, and a request with no
  `Origin` header (curl, a script) gets operator authority. In proxy mode, sessions and rate limits
  are always enforced and cookies are marked `Secure`, whatever the bind address.
- Bind to `127.0.0.1` when the proxy is on the same host, or `0.0.0.0` in a container behind a
  cloud ingress (Azure Container Apps / App Service forward plain HTTP).
- Terminate TLS at nginx/Caddy/cloud LB.
- [ ] Set `--forwarded-allow-ips <proxy-ip-or-cidr>` to your proxy's address. **Never `*` on a public
  bind**: the server warns if you do, because it lets clients spoof `X-Forwarded-*`.

Containers and Azure: see [container-deployment.md](container-deployment.md).

---

## 5. Rate limiting & request caps  `[G4]`

Active automatically in server mode (`require_session=True`). Defaults (`api/rate_limit.py`):
- chat/agent endpoints: 60 req/min per principal, 120 req/min per IP
- auth endpoints: 10 req/min per principal, 20 req/min per IP
- request body cap: 10 MiB (413 on exceed); 429 with `Retry-After` on trip

- [ ] Confirm the defaults suit the client's load; adjust if needed before go-live.

---

## 6. Audit & backup  `[G5]`

- [ ] **Audit trail** is on: config writes, agent send actions, approvals, and **secret decrypts** emit
  append-only `AuditRecord`s (`audit.py`; closes secret-security §9.4). Export via `GET /api/audit`.
  Wire it to your log sink / retention. `[G5]`
- [ ] **Backups:** the backup engine snapshots program + content (rate-limited auto-snapshot;
  export/import tools exist). Backups are **encrypted** and **exclude the operational key file** by
  design — verify a restore on a staging box before go-live. (Confidentiality proven by
  `tests/test_backup.py`.)

---

## 7. Rotation (break-glass)  (secret-security §9 rotation runbook)

Admin-gated tools `security.rotate_kek` / `security.rotate_dek` (or ops helpers
`bootstrap.rotate_operational_root` / `rotate_tenant_dek`):

- **Admin with host access departed (may have copied the key file)** → `rotate_kek`: mints a fresh
  operational root, re-wraps every tenant DEK; the old file/copy goes inert. *(If the root is
  env/KMS-injected, rotate it at the source and restart instead.)*
- **A tenant's DEK may be exposed** → `rotate_dek` for that tenant.
- **Rotation protects forward only** — it cannot un-leak an already-copied secret. Treat an insider
  departure as a **rotate-everything-at-the-source** checklist (mailbox passwords, LLM/embedding API
  keys, MCP secrets), not just a key re-wrap.
- Run `rotate_kek` on a **healthy process** and verify success; a crash mid-rotation may require
  restore-from-backup.

---

## 8. Live-credential validation  `[G7]`  — *operator completes this with real providers*

Before declaring the deployment done, run each connection path your client uses against a **real**
provider once, and record the result + any manual steps here:

| Path | Run? | Result / notes (fill in) |
|------|------|--------------------------|
| Single-user **Gmail** (refresh-token / service-account paste) | ☐ | |
| Single-user **Microsoft Graph** (Azure app + delegated) | ☐ | |
| **Google Workspace** (domain-wide delegation in Admin Console) | ☐ | |

> These are paste/credential flows today (in-app OAuth consent is a v1+ polish item). Capture every
> manual Admin-Console step so the next operator doesn't rediscover it.

---

## 9. Go-live checklist (the one-screen summary)

- [ ] Host hardening: non-owner service account, read-only delivery, EDR `[§9.1–9.4]`
- [ ] Off-loopback bind (or `--tls-terminated-by-proxy`) ⇒ session enforced; no header-trust; tenant-pinned `[G1 G2 G3]`
- [ ] Microsoft sign-in pinned to your Entra directory + app (no `common` app registrations)
- [ ] Encryption root = env-injected/keychain (not file); Postgres at-rest verified `[G6]`
- [ ] TLS served or proxy-terminated; `--forwarded-allow-ips` set, never `*` `[G4]`
- [ ] Rate limits reviewed `[G4]`
- [ ] Audit export wired; encrypted backup + restore rehearsed `[G5]`
- [ ] Rotation tools tested on staging
- [ ] Live-credential dry runs recorded (§8) `[G7]`

When these are green, the headline in 14-deployment-readiness.md is true: an operator can stand this
up for a client without being a liability. (Gmail **plugin** install is separate — `[G9]`, Lane F.)

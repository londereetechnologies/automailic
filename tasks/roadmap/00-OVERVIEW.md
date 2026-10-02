# Automailic Hardening Roadmap — Overview & Index

**Status:** Draft · **Created:** 2026-06-19 · **Source:** Five-agent audit of the codebase at HEAD of `email-representation`

This roadmap turns the findings of the application audit into an executable, swarm-friendly
plan. It is segmented into **ten independent domains**, each with its own file. Domains are
drawn along **code-ownership lines** so that two domains can be worked in parallel chats —
each fanning out into its own agent swarm — with minimal file-edit collision.

> How to use this: open one domain file per chat. That chat reads its file, decomposes the
> tasks, and spawns a swarm to implement them. The **Cross-domain coordination** section in
> each file lists the seams that must be agreed before parallel work starts.

---

## 1. Aggregated audit findings (the why behind this roadmap)

The audit's one-paragraph verdict: **the core agentic engine is genuinely solid** — the agent
runtime (multi-turn loop, lock-based concurrency, approval pause/resume), the rules engine, and
the HITL approval gate are real, enforced end-to-end, and tested. What is thin is **everything
around the edges that makes it a mail client and a platform**:

- **Autonomous mail ingestion — core LANDED (2026-06-19, uncommitted).** The supervisor, Graph
  webhook route + subscription lifecycle, and Graph/IMAP `poll_changes` are built and green. Mail
  now enters autonomously when `mail_watch_enabled` is on. **Remaining:** IMAP IDLE, Gmail
  historyId, durable-wake reconciliation, multi-worker lock-queue. → **Domain 01**
- **No realtime.** No SSE/WebSocket; the frontend polls every 3s; the Stop button is inert. →
  **Domain 02**
- **Extensibility is one-third real.** MCP works (but runs unsandboxed OS commands); skills are
  prompt-only; "widget plugins" don't exist as a concept. → **Domain 03**
- **Rules engine has silent correctness bugs.** Dead-letter effects, a `custom` condition that
  always returns False, an unenforced `dry_run`, a budget-merge that ignores min-clamp. →
  **Domain 04**
- **Mail-client feature gaps.** No compose/forward/search UI, no signatures, no contacts, no
  calendar, no schedule/undo send, IMAP polls instead of IDLE. → **Domain 05**
- **Attachment reading is stubbed** for PDF/Office/OCR. → **Domain 06**
- **Frontend is a single 1,925-line file** consuming ~25 of ~55 backend endpoints. → **Domain 07**
- **Docs actively mislead** in several places (wrong event-schema shapes, ghost API routes,
  ~1,100 unchecked phase checkboxes for shipped work). → **Domain 08**

A full evidence table (file:line) lives at the top of each domain file.

---

## 2. The ten domains

| # | Domain | Primary code owned | Parallel-safe with | Risk if deferred |
|---|--------|--------------------|--------------------|------------------|
| 01 | [Mail Ingestion & Sync](01-mail-ingestion-and-sync.md) | `ingest/`, driver watch/poll seams, webhook routes | 03, 04, 06, 08 | **Product premise** — no autonomous agent without it |
| 02 | [Realtime & Runtime](02-realtime-and-runtime.md) | `agent_runtime.py`, events streaming, SSE endpoint | 01, 04, 06 | Most visible UX roughness; no cancel |
| 03 | [Platform Extensibility & Security](03-platform-extensibility-and-security.md) | `mcp_runtime.py`, `skill_import.py`, `plugin_api.py`, `custom_tools.py` | 01, 02, 05, 06 | **Security** — arbitrary code execution surface |
| 04 | [Rules Engine Correctness](04-rules-engine-correctness.md) | `rules.py`, `unique_content.py`, effect handlers | 01, 02, 06 | Config silently lies to the operator |
| 05 | [Mail Client Features](05-mail-client-features.md) | `email_tools.py`, `email.py`, drivers (compose/contacts/calendar) | 03, 04, 06 | Doesn't feel like a mail client |
| 06 | [Attachment & Media Processing](06-attachment-and-media-processing.md) | `attachment_tools.py`, `email_rendering.py` | 01–05, 08 | Agent can't read PDFs/Office files |
| 07 | [Frontend & UX](07-frontend-and-ux.md) | `frontend/`, endpoint wiring | (depends on 02/05 contracts) | Demo shell, not shippable |
| 08 | [Docs & DevEx](08-docs-and-devex.md) | `docs/`, `tasks/` | all | New contributors misled |
| 09 | [RAG Retrieval, Indexing & Agentic QA](09-rag-retrieval-and-qa.md) | `rag/` (new), vector store in persistence, `search.query` ranking, chat QA tools | 05, 06, 08 (coordinate 01, 04) | Search stays keyword-only; no QA, no index-at-ingest |
| 10 | [User Management & Multi-Tenancy](10-user-management-and-multi-tenancy.md) | `domain.py` (groups/views/claim), `identity.py` dedup, metadata class classifier, automation scoping | 06, 08 (coordinate 01, 04, 02, 03, 07) | **Product premise** — N replies to one DL message; reverberation loops; no personal vs global separation |
| 14 | [Deployment Readiness & Trust Boundary](14-deployment-readiness.md) | `api/app.py` auth seam, `api/auth.py` (new), `audit.py` (new), `security/`, deployment runbook | 07, 08 (coordinate 03, 10) | **Liability gate** — server trusts the network: no auth, RBAC reads client headers, no audit trail. Blocks any remote deployment |

> Domains 11–13 (agentic spreadsheets, operator task queues, alerts & visibility) have their own
> files and are product extensions. **Domain 14 is the deployment-readiness gate** — the explicit
> finish line for "deploy at a client without being a liability." See that file for the goal post.

**Dependency note:** Domain 07 (Frontend) consumes contracts produced by 02 (SSE/cancel) and 05
(compose/search). Start 07 after those contracts are frozen, or run it against the documented
contract and integrate last. **Domain 10 is architectural:** its canonical-conversation keying
(T10.1) is load-bearing — freeze the ingestion seam (Domain 01) before parallel work starts. All
other domains are mutually parallel-safe.

---

## 3. Suggested sequencing (across releases)

**Release 1 — "It actually runs the agent on inbound mail."**
- Domain 01 (ingestion supervisor + Graph webhook + IMAP IDLE) — *blocker*
- Domain 02 (SSE + cancel endpoint) — *blocker*
- Domain 03 task group S (MCP sandboxing) — *security, do before any 3rd-party server*

**Release 2 — "It's trustworthy and feels like a client."**
- Domain 04 (rules correctness — dead-letter effects, custom/dry_run)
- Domain 05 task group A (compose/forward/search tools + outbound signatures)
- Domain 06 (PDF/Office/OCR)
- Domain 07 task group A (compose UI, search UI, conversation controls)

**Release 3 — "Platform & polish."**
- Domain 03 remainder (skills code execution, widget plugin surface)
- Domain 05 remainder (contacts, calendar, schedule send)
- Domain 07 remainder (multi-account, attachment rendering)
- Domain 08 (docs) — runs continuously, lands each release

---

## 4. How to run a domain as a swarm

Each domain file ends with a **Swarm fan-out plan**: a recommended split of the domain's tasks
into N agents that can run concurrently, plus the integration order. The pattern per chat:

1. Open the domain file; confirm the **Cross-domain coordination** seams are frozen.
2. Spawn one agent per fan-out lane (the file names them). Give each agent its task IDs, key
   files, and success criteria verbatim from the file.
3. Run agents in **worktree isolation** if lanes touch overlapping files; otherwise plain
   parallel agents are fine (the file flags which).
4. Integrate in the documented order, run the domain's verification command, update the
   checkboxes in the domain file.

**Global conventions for every task:**
- Tests live in `tests/`, run with `PYTHONPATH=src python -m pytest`. Every task ships with tests.
- No task is "done" until its **success criteria** are met *and* the existing suite is green.
- Match surrounding code idiom (the audit found the codebase internally consistent — keep it so).
- Update `tasks/implementation-plan.md` (the one well-maintained tracker) when a task lands.

---

## 5. Domain file template (what each file contains)

1. **Aggregated findings** — the audit evidence for this domain (file:line).
2. **Current state & maturity** — what exists, what's a stub.
3. **Key files** — the code this domain owns.
4. **Tasks** — each with: ID, specification, motivation, key files, success criteria, test plan,
   estimated size.
5. **Cross-domain coordination** — seams to freeze with other domains.
6. **Swarm fan-out plan** — how to split into concurrent agents + integration order.
7. **Checklist** — task IDs as checkboxes for tracking.

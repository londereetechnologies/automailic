# Security policy

## Reporting a vulnerability

Please report security issues **privately** through GitHub's
[private vulnerability reporting](../../security/advisories/new) ("Report a vulnerability" on the
repository's Security tab). Do not open a public issue for a suspected vulnerability.

Include what you found, how to reproduce it, and the impact you expect. We aim to acknowledge
reports within a few days and will keep you informed while a fix is prepared. We are happy to
credit reporters in the release notes unless you would rather stay anonymous.

## Supported versions

Automailic is pre-1.0. Security fixes land on `main` and in the next release; older releases are
not patched.

## Known limitations (by design, for now)

Automailic currently targets a **single operator on their own machine**. Before you run it
anywhere else, know that:

- **The web API does not authenticate callers.** Tenant, user and roles are read from request
  headers. Anyone who can reach the port can act as the operator. Keep the server bound to
  `127.0.0.1` (the default) and do not put it behind a public URL or a shared network.
- **There is no rate limiting on the HTTP API,** so an exposed server could be used to spend your
  model credits.
- **Secrets are encrypted at rest only on SQLite.** The Postgres driver does not yet wrap secrets
  through the vault.

These are tracked as the release gate for hosted deployments in
[`tasks/roadmap/14-deployment-readiness.md`](tasks/roadmap/14-deployment-readiness.md); reports
that restate them are welcome as pull requests rather than advisories.

## What is in scope

Issues that break the local trust model are in scope, for example: content in an incoming email
that makes the agent act without approval, approval previews that differ from what is actually
sent, secrets leaking into model context, logs or backups, sandbox escapes in rendered email, or
the network guard on `file.fetch` being bypassed.

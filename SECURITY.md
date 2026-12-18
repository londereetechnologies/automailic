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

Automailic has two postures, and which one applies is decided by how it is started:

- **Trusted localhost** (bound to `127.0.0.1`, no proxy flag). This is the single-operator
  default. The API does not require sign-in; the host/Origin guard stops browser-based attacks
  (DNS rebinding, cross-site requests), but **any local process can act as the operator.** Do not
  put this posture behind a reverse proxy.
- **Server mode** (any non-loopback bind, or `--tls-terminated-by-proxy`, as in the container
  image). Every `/api/*` call needs a session obtained by provider sign-in. Identity, tenant and
  roles come from the session, never from request headers. Microsoft sign-in is pinned to the
  configured Entra app + directory. Rate limits, request-size caps, CSRF and an audit trail are on.

Remaining limitations before an internet-facing deployment: Google sign-in is not yet pinned to
a Google client ID, and live-credential validation (runbook §8) is the operator's to complete.
See [`docs/deployment-runbook.md`](docs/deployment-runbook.md),
[`docs/container-deployment.md`](docs/container-deployment.md) and
[`tasks/roadmap/14-deployment-readiness.md`](tasks/roadmap/14-deployment-readiness.md).

## What is in scope

Issues that break the local trust model are in scope, for example: content in an incoming email
that makes the agent act without approval, approval previews that differ from what is actually
sent, secrets leaking into model context, logs or backups, sandbox escapes in rendered email, or
the network guard on `file.fetch` being bypassed.

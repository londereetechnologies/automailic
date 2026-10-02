"""Read-only admin views behind the ``admin:read`` and ``mail:search`` bridge scopes.

This is the server side of using a Claude Code session as the operator's admin console
(``docs/claude-admin-console.md``). It is HTTP-free, so the routes in ``api/routes/bridge.py``
and the tests share one implementation.

Two rules hold throughout:

* **Visibility.** An app acts as its owner and sees only what its ``ConversationAccess``
  allows. For an app token that is the owner's own mailboxes, never org_admin reach. Search
  filters are narrowed to those mailboxes before they reach ``SearchService``, and a mailbox
  (or its program) outside them is left out of every view.
* **No secrets.** Every view is a projection that copies known-safe fields: flags such as
  "credentials configured", counts, names and timestamps. Credential values, secret refs,
  headers and environment never ride along.
"""

from __future__ import annotations

from collections.abc import Iterable
from datetime import datetime
from typing import Any

from automailic.domain import RuleScopeKind, utc_now
from automailic.program import parse_scope_ref
from automailic.visibility import SYSTEM_MAILBOX_ID, ConversationAccess

#: How many program errors or warnings a status report lists before only counting them.
_ISSUE_LIMIT = 5
#: How many open alerts a status report lists.
_ALERT_LIMIT = 10
_SEVERITY_ORDER = {"critical": 0, "warning": 1, "notice": 2, "info": 3}
# Providers whose mailboxes need no stored credential.
_CREDENTIAL_FREE_PROVIDERS = {"system"}
# A mailbox credential bundle's key names its mailbox (as in api/config_authority.py).
_MAILBOX_BUNDLE_PREFIX = "secure_input.bundle.mailbox."


def narrow_search_filter(args: dict[str, Any], access: ConversationAccess) -> dict[str, Any] | None:
    """Confine a search filter to the mailboxes ``access`` may read; ``None`` when none remain.

    ``SearchService`` reads an empty ``mailbox_ids`` as "every mailbox", so a restricted caller
    always gets an explicit, non-empty list: what it asked for, intersected with what it may see.
    """
    if access.unrestricted:
        return dict(args)
    allowed = {mailbox_id for mailbox_id in access.mailbox_ids if mailbox_id != SYSTEM_MAILBOX_ID}
    requested = {str(item).strip() for item in args.get("mailbox_ids") or [] if str(item).strip()}
    mailbox_ids = sorted(requested & allowed) if requested else sorted(allowed)
    if not mailbox_ids:
        return None
    return {**args, "mailbox_ids": mailbox_ids}


def scope_visible(scope: Any, access: ConversationAccess) -> bool:
    """Whether the caller may read the program at ``scope`` (a ``RuleScope`` or a scope ref).

    The organization program is readable by every admin reader; a mailbox program only when the
    caller may see that mailbox; a personal program only by its owner."""
    if isinstance(scope, str):
        try:
            scope = parse_scope_ref(scope)
        except ValueError:
            return False
    kind = getattr(scope, "kind", None)
    ref = str(getattr(scope, "ref", None) or "")
    if kind == RuleScopeKind.GLOBAL:
        return True
    if kind == RuleScopeKind.MAILBOX:
        return access.can_see_mailbox(ref)
    if kind == RuleScopeKind.USER:
        return access.unrestricted or ref == access.user_id
    return False


def _iso(value: datetime | None) -> str | None:
    return value.isoformat() if value is not None else None


def _short(text: Any, limit: int = 240) -> str | None:
    if text is None:
        return None
    value = " ".join(str(text).split())
    return value if len(value) <= limit else value[: limit - 1] + "…"


def _assistant_view(runtime: Any) -> dict[str, Any] | None:
    if runtime is None:
        return None
    return {
        "status": str(runtime.status),
        "ready": runtime.ready,
        "provider": str(runtime.provider) if runtime.provider is not None else None,
        "model": runtime.model,
        "base_url": runtime.base_url,
        "api_key_configured": runtime.secret_configured,
        "blocked_reason": runtime.blocked_reason,
        "waiting_for_secure_input": len(runtime.pending_secure_inputs or []),
    }


def _watch_view(state: Any, now: datetime) -> dict[str, Any] | None:
    if state is None:
        return None
    minutes = None
    if state.last_polled_at is not None:
        minutes = max(0, int((now - state.last_polled_at).total_seconds() // 60))
    return {
        "enabled": state.enabled,
        "last_polled_at": _iso(state.last_polled_at),
        "minutes_since_poll": minutes,
        "consecutive_failures": state.consecutive_failures,
        "last_error": _short(state.last_error),
        "push_subscription": state.subscription is not None,
    }


def _secret_mailbox(summary: dict[str, Any]) -> str | None:
    """The mailbox a pending secret belongs to, if it is a mailbox credential."""
    mailbox_id = (summary.get("metadata") or {}).get("mailbox_id")
    if isinstance(mailbox_id, str) and mailbox_id:
        return mailbox_id
    bundle_key = str(summary.get("bundle_key") or "")
    if bundle_key.startswith(_MAILBOX_BUNDLE_PREFIX):
        return bundle_key[len(_MAILBOX_BUNDLE_PREFIX):] or None
    return None


def _secret_view(summary: dict[str, Any]) -> dict[str, Any]:
    metadata = summary.get("metadata") or {}
    mailbox_id = _secret_mailbox(summary)
    return {
        "request_id": summary.get("request_id"),
        "field_name": summary.get("field_name"),
        "description": summary.get("description"),
        "for": f"mailbox {mailbox_id}" if mailbox_id else metadata.get("scope") or "workspace",
        "bundle_key": summary.get("bundle_key"),
    }


def _alert_view(alert: Any) -> dict[str, Any]:
    return {
        "id": alert.id,
        "severity": str(alert.severity),
        "category": alert.category,
        "state": str(alert.state),
        # Alert titles and reasons can quote an email's subject or sender.
        "title": alert.title,
        "reason": alert.reason,
        "count": alert.count,
        "last_seen": _iso(alert.last_seen),
        "conversation_id": alert.source.conversation_id,
    }


def _alert_sort_key(alert: Any) -> tuple[int, float]:
    return (_SEVERITY_ORDER.get(str(alert.severity), 9), -alert.last_seen.timestamp())


async def admin_status(
    *,
    tenant_id: str,
    user_id: str,
    access: ConversationAccess,
    persistence: Any,
    setup_service: Any,
    readiness: dict[str, Any],
    watch_store: Any | None = None,
    mail_watch_enabled: bool | None = None,
    pending_approvals: int = 0,
    alerts: Iterable[Any] = (),
    tls: dict[str, Any] | None = None,
    now: datetime | None = None,
) -> dict[str, Any]:
    """One read of the workspace's health: server, assistant, mailboxes and mail flow,
    automation programs, installed skills and MCP servers, and what is waiting for the operator.

    ``problems`` restates everything that needs attention as plain sentences; an empty list
    means nothing was found wrong. ``alerts`` must already be filtered to what the caller may see.
    """
    now = now or utc_now()
    problems: list[str] = []
    setup = await setup_service.get_status(tenant_id)

    server = {key: readiness.get(key) for key in ("status", "ready", "version", "mode", "checks")}
    runtime = setup.agent_runtime_bootstrap
    assistant = _assistant_view(runtime)
    assistant_blocked = runtime is not None and not runtime.ready and str(runtime.status) != "disabled"
    if readiness.get("status") != "ok":
        failing = [
            name
            for name, check in (readiness.get("checks") or {}).items()
            if isinstance(check, dict) and check.get("status") not in {"ok", None}
            # An idle agent runtime is the assistant problem below, not a second one.
            and not (name == "agent_runtime" and assistant_blocked)
        ]
        if failing or not assistant_blocked:
            problems.append(f"server is {readiness.get('status')}" + (f" ({', '.join(failing)})" if failing else ""))
    if assistant_blocked:
        reason = f": {runtime.blocked_reason}" if runtime.blocked_reason else ""
        problems.append(f"assistant is not ready ({runtime.status}){reason}")

    if mail_watch_enabled is False:
        problems.append("mail watch is off on this server, so new mail is not being picked up")
    addresses = {mailbox.id: mailbox.address for mailbox in await persistence.list_mailboxes(tenant_id)}
    mailboxes: list[dict[str, Any]] = []
    for item in setup.mailboxes:
        mailbox_id = str(item.get("mailbox_id") or "")
        if not mailbox_id or mailbox_id == SYSTEM_MAILBOX_ID or not access.can_see_mailbox(mailbox_id):
            continue
        provider = item.get("provider")
        label = addresses.get(mailbox_id) or mailbox_id
        state = await watch_store.get(tenant_id, mailbox_id) if watch_store is not None else None
        watch = _watch_view(state, now)
        mailboxes.append(
            {
                "mailbox_id": mailbox_id,
                "address": addresses.get(mailbox_id),
                "provider": provider,
                "credentials_configured": bool(item.get("configured")),
                "waiting_for_secure_input": len(item.get("pending_secure_inputs") or []),
                "mail_watch": watch,
            }
        )
        if not item.get("configured") and provider not in _CREDENTIAL_FREE_PROVIDERS:
            problems.append(f"mailbox {label} has no stored credentials: reconnect it in automailic")
        if watch is None:
            if mail_watch_enabled and watch_store is not None:
                problems.append(
                    f"mailbox {label} has never been polled: if it was added after the server started, restart the server"
                )
        elif not watch["enabled"]:
            problems.append(f"mailbox {label}: mail watch is disabled")
        elif watch["last_error"]:
            problems.append(
                f"mailbox {label}: mail watch failing ({watch['consecutive_failures']} in a row): {watch['last_error']}"
            )

    programs: list[dict[str, Any]] = []
    for entry in await setup_service.list_program_scopes(tenant_id):
        ref = str(entry.get("scope") or "")
        if not scope_visible(ref, access):
            continue
        document = await setup_service.get_program_document(tenant_id, scope=ref, actor_user_id=user_id)
        errors = [str(issue) for issue in document.get("errors") or []]
        warnings = [str(issue) for issue in document.get("warnings") or []]
        programs.append(
            {
                "scope": ref,
                "title": document.get("title"),
                "step_count": document.get("step_count"),
                "error_count": len(errors),
                "warning_count": len(warnings),
                "errors": errors[:_ISSUE_LIMIT],
                "warnings": warnings[:_ISSUE_LIMIT],
            }
        )
        if errors:
            problems.append(f"{document.get('title') or ref} has {len(errors)} error(s); first: {errors[0]}")

    skills = [{"id": skill.get("id"), "name": skill.get("name")} for skill in setup.skills]
    mcp_servers: list[dict[str, Any]] = []
    for server_summary in setup.mcp_servers:
        auth = server_summary.get("auth") or {}
        view = {
            "id": server_summary.get("id"),
            "name": server_summary.get("name") or server_summary.get("display_name"),
            "transport": server_summary.get("transport"),
            "enabled": server_summary.get("enabled"),
            # "workspace": one sign-in for everyone; "per_user": each person signs in, and
            # auth_status is a roll-up (connected: someone is signed in; needs_sign_in: nobody yet).
            "connection": server_summary.get("connection") or auth.get("connection") or "workspace",
            "auth_status": auth.get("status"),
        }
        mcp_servers.append(view)
        if view["enabled"] is False:
            continue
        label = view["name"] or view["id"]
        if view["auth_status"] == "error":
            detail = f": {_short(auth.get('error'), 160)}" if auth.get("error") else ""
            problems.append(f"MCP server {label} has a sign-in problem{detail}")
        elif view["connection"] != "per_user" and view["auth_status"] == "needs_sign_in":
            problems.append(f"MCP server {label} needs sign-in: use its Sign in alert in automailic")
        elif view["connection"] != "per_user" and view["auth_status"] == "expired":
            problems.append(f"MCP server {label}: the sign-in expired; reconnect it in automailic")

    # Secrets automailic is waiting for (never their values): each can be entered through a
    # one-time link (request_secret_entry). Another user's mailbox credential is not listed.
    secrets_needed = [
        _secret_view(summary)
        for summary in setup.pending_secure_inputs
        if (mailbox_id := _secret_mailbox(summary)) is None or access.can_see_mailbox(mailbox_id)
    ]

    # The "setup complete" switch (setup/onboarding.py): shown, never flipped, from here. Once
    # the first-rule tutorial is behind the user, recommend it every time until it is marked.
    onboarding = dict(getattr(setup, "onboarding", None) or {})
    setup_view = {
        "complete": bool(onboarding.get("setup_complete")),
        "completed_at": onboarding.get("setup_completed_at"),
        "first_rule_tutorial": onboarding.get("first_rule_tutorial"),
        "recommend_marking_complete": bool(onboarding.get("recommend_setup_complete")),
    }
    recommendations = [str(onboarding["recommendation"])] if onboarding.get("recommendation") else []
    # Local HTTPS (automailic.tls): until this computer trusts automailic's local certificate,
    # browsers warn. Only the person can fix it (the system asks them), so recommend, never do.
    tls_view = None
    if tls and tls.get("managed"):
        tls_view = {key: tls.get(key) for key in ("state", "trusted", "platform", "can_trust_here", "scope")}
        if tls.get("state") == "not_trusted":
            recommendations.append(
                "Browsers on this computer warn that automailic isn't private. In automailic, click 'Trust automailic "
                "on this computer', or run `automailic tls trust` in your own terminal; the computer asks you to confirm."
            )

    open_alerts = sorted(alerts, key=_alert_sort_key)
    critical = [alert for alert in open_alerts if str(alert.severity) == "critical"]
    if critical:
        problems.append(f"{len(critical)} critical alert(s), e.g. {_short(critical[0].title, 120)}")

    return {
        "checked_at": now.isoformat(),
        "tenant_id": tenant_id,
        "problems": problems,
        "recommendations": recommendations,
        "setup": setup_view,
        "tls": tls_view,
        "server": server,
        "assistant": assistant,
        "mailboxes": mailboxes,
        "automation_programs": programs,
        "skills": skills,
        "mcp_servers": mcp_servers,
        "registered_tool_count": len(setup.registered_tools),
        "attention": {
            "pending_approvals": pending_approvals,
            "secrets_needed": secrets_needed,
            "open_alerts": len(open_alerts),
            "alerts": [_alert_view(alert) for alert in open_alerts[:_ALERT_LIMIT]],
        },
    }

"""The Connections screen (docs/connections.md): every tool server, mailbox and Claude Code
app automailic is connected to, as the caller may see it — whether each works, which account
it uses and what it may do without asking.

- ``GET  /api/connections`` → ``{"tools": [...], "mailboxes": [...], "apps": [...], "generated_at"}``
- ``POST /api/connections/mcp/{server_id}/check`` → ``{"connection": <tool row>}`` (re-check now)
- ``POST /api/connections/mailboxes/{mailbox_id}/check`` → ``{"mailbox": <mailbox row>}``

Sign in / Reconnect / Disconnect reuse ``/api/mcp/servers/{id}/oauth/start|disconnect``
(routes/mcp_oauth.py); Revoke reuses ``/api/bridge/apps/{id}/revoke`` (routes/bridge.py).

A caller-scoped, secret-free projection: never credential values, secret refs, headers, env,
tokens or URLs (a remote server is shown by its host alone), and error text is scrubbed of
URLs and anything token-shaped. A GET never opens a connection: statuses come from what is
already known — the sign-in status, tool health, the mail watch, and the last "Check now".
It is a trust-and-access panel, not a settings screen: nothing here changes configuration.
"""

from __future__ import annotations

import inspect
import logging
import re
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any
from urllib.parse import urlsplit

from fastapi import Header, HTTPException, Request

from automailic.api._constants import SYSTEM_MAILBOX_ID
from automailic.api.visibility import MAILBOX_NOT_VISIBLE_DETAIL, ConversationVisibility
from automailic.domain import RuleScopeKind, utc_now
from automailic.persistence.base import PersistenceNotFoundError
from automailic.rules import RuleEffects, RuleEvaluationResult, apply_tool_policies, step_id_for
from automailic.tool_framework import (
    FileSendPolicy,
    ToolHealth,
    approval_after_rules,
    file_send_approval,  # --- file send policy ---
    sends_files_out,
)

logger = logging.getLogger(__name__)

# The last "Check now" result per connection (non-secret: ok, when, a scrubbed reason).
LAST_CHECK_KEY_PREFIX = "connections.last_check."

READ_ONLY_SHARED = "Only an admin can change the shared connection"
READ_ONLY_PERSONAL = "Only the person who signed in can change this connection"
READ_ONLY_MAILBOX = "Only the mailbox's owner or an admin can reconnect it"

_CONNECTIONS = ("workspace", "per_user")
_AUTHS = ("none", "token", "oauth")
_STATES = ("connected", "needs_sign_in", "expired", "error", "not_applicable")

# What an app's scopes let it do, in the operator's words (automailic.bridge.scopes).
_SCOPE_WORDS = {
    "conversations:read": "read conversations",
    "messages:write": "post messages",
    "files:read": "download files",
    "files:write": "upload files",
    "tasks:work": "work on tasks you hand it",
    "approvals:read": "see what is waiting for approval",
    "approvals:decide": "approve or deny actions",
    "mail:search": "search your mail",
    "admin:read": "read workspace health and automation",
}

_PROVIDER_LABELS = {
    "microsoft_graph": "Microsoft 365",
    "graph": "Microsoft 365",
    "gmail": "Gmail",
    "gmail_api": "Gmail",
    "imap": "Email (IMAP)",
    "imap_smtp": "Email (IMAP)",
    "local": "Sandbox mailbox",
}


# ---------------------------------------------------------------------------
# Scrubbing: what may leave the server
# ---------------------------------------------------------------------------

_URL_RE = re.compile(r"\b[a-z][a-z0-9+.\-]*://[^\s'\"<>]+", re.IGNORECASE)
_SCHEME_AUTH_RE = re.compile(r"\b(bearer|basic)\s+[^\s,;]+", re.IGNORECASE)
_KEY_VALUE_RE = re.compile(
    r"\b(password|passwd|pwd|secret|client[_-]?secret|api[_-]?key|access[_-]?key|authorization|"
    r"access[_-]?token|refresh[_-]?token|id[_-]?token|token)(\s*[=:]\s*)(\"[^\"]*\"|'[^']*'|[^\s,;&]+)",
    re.IGNORECASE,
)
_OPAQUE_RE = re.compile(r"[A-Za-z0-9_\-+/=.~]{32,}")
_HIDDEN = "[hidden]"


def _clip(text: str, limit: int) -> str:
    return text if len(text) <= limit else text[: limit - 1].rstrip() + "…"


def _host_of(url: str) -> str:
    try:
        parts = urlsplit(url)
        host = parts.hostname
        port = parts.port
    except ValueError:
        return "[link]"
    if not host:
        return "[link]"
    host = f"[{host}]" if ":" in host else host
    return f"{host}:{port}" if port else host


def scrub_error(value: Any, limit: int = 200) -> str | None:
    """A problem as one line an operator may read: URLs shrink to their host, and credentials
    (``Bearer …``, ``password=…``, anything long and token-shaped) are hidden."""
    if value is None:
        return None
    text = " ".join(str(value).split())
    if not text:
        return None
    text = _URL_RE.sub(lambda match: _host_of(match.group(0)), text)
    text = _SCHEME_AUTH_RE.sub(lambda match: f"{match.group(1)} {_HIDDEN}", text)
    text = _KEY_VALUE_RE.sub(lambda match: f"{match.group(1)}{match.group(2)}{_HIDDEN}", text)
    text = _OPAQUE_RE.sub(_HIDDEN, text)
    return _clip(text, limit)


def _text(value: Any, limit: int) -> str | None:
    if value is None:
        return None
    text = " ".join(str(value).split())
    return _clip(text, limit) if text else None


def _iso(value: Any) -> str | None:
    if isinstance(value, datetime):
        return value.isoformat()
    if isinstance(value, str) and value.strip():
        return value.strip()[:40]
    return None


def _ts(value: str | None) -> float | None:
    if not value:
        return None
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00")).timestamp()
    except ValueError:
        return None


def _latest(*values: str | None) -> str | None:
    best: tuple[float, str] | None = None
    for value in values:
        stamp = _ts(value)
        if stamp is not None and (best is None or stamp > best[0]):
            best = (stamp, value)  # type: ignore[assignment]
    return best[1] if best else None


def _newer(a: str | None, b: str | None) -> bool:
    """Whether ``a`` is at least as recent as ``b`` (anything beats nothing)."""
    ta, tb = _ts(a), _ts(b)
    if ta is None:
        return False
    return tb is None or ta >= tb


def _humanize(name: str) -> str:
    words = re.sub(r"[_\-]+", " ", name).strip()
    return words[:1].upper() + words[1:] if words else name


_SENTENCE_END_RE = re.compile(r"[.!?](?=\s)")
_ABBREVIATIONS = ("e.g.", "i.e.", "etc.", "vs.", "incl.", "approx.")


def _first_sentence(text: Any, limit: int) -> str | None:
    """A tool description's first sentence (servers wrap their text mid-sentence)."""
    for paragraph in re.split(r"\n\s*\n", str(text or "")):
        flat = " ".join(paragraph.split())
        if not flat:
            continue
        for match in _SENTENCE_END_RE.finditer(flat):
            head = flat[: match.end()]
            if head.lower().endswith(_ABBREVIATIONS) or re.search(r"\b[A-Za-z]\.$", head):
                continue  # "e.g." or an initial, not the end of a sentence
            return _clip(head, limit)
        return _clip(flat, limit)
    return None


def _runs_on(manifest: Any) -> tuple[str, bool]:
    """Where a tool server runs, for people: "On this computer" or the remote host alone."""
    if str(manifest.transport) == "stdio":
        return "On this computer", True
    try:
        parts = urlsplit(manifest.url or "")
        host = parts.hostname
        port = parts.port
    except ValueError:
        host, port = None, None
    if not host:
        return "Online", False
    host = f"[{host}]" if ":" in host else host
    return (f"{host}:{port}" if port else host), False


# ---------------------------------------------------------------------------
# Last "Check now" results
# ---------------------------------------------------------------------------


def _check_key(kind: str, ref: str) -> str:
    return f"{LAST_CHECK_KEY_PREFIX}{kind}.{ref}"


async def _load_check(persistence: Any, tenant: str, kind: str, ref: str) -> dict[str, Any] | None:
    raw = await persistence.get_config(tenant, _check_key(kind, ref))
    return dict(raw) if isinstance(raw, dict) else None


async def _save_check(
    persistence: Any, tenant: str, kind: str, ref: str, *, ok: bool, error: Any = None, reason: Any = None
) -> dict[str, Any]:
    record = {
        "ok": bool(ok),
        "checked_at": utc_now().isoformat(),
        "error": None if ok else scrub_error(error),
        "reason": _text(reason, 40),
    }
    await persistence.set_config(tenant, _check_key(kind, ref), record)
    return record


# ---------------------------------------------------------------------------
# The caller and what runs without asking
# ---------------------------------------------------------------------------


@dataclass
class _Caller:
    request: Request
    tenant: str
    runtime: Any
    access: Any
    # The person: the session's user, else (trusted host, no session) the operator.
    user_id: str | None
    # The session's user only — None is the trusted local caller (describe_connection's word).
    session_user_id: str | None
    # May connect / disconnect / check the workspace's shared connections: the trusted host,
    # an org_admin or the workspace owner (McpOAuthManager.is_connection_manager).
    workspace_manager: bool
    addresses: dict[str, str] = field(default_factory=dict)

    @property
    def has_session(self) -> bool:
        return self.session_user_id is not None


def _in_force(effects: RuleEffects | None, policies: list[Any], tool_name: str) -> RuleEffects:
    """A step's effects with the call-time tool policies overlaid — what the approval gate sees
    for ``tool_name`` (RulesEngine.evaluate_rules → apply_tool_policies)."""
    result = RuleEvaluationResult(merged_effects=effects or RuleEffects.empty())
    return apply_tool_policies(result, policies, tool_name).merged_effects


@dataclass
class _ApprovalSource:
    kind: str  # "workflow" | "step" | "policy"
    name: str | None
    program: str
    # The step's own effects (None: the program's tool policies alone) …
    effects: RuleEffects | None
    # … and the tool policies in force where it applies (org, then its mailbox program's).
    policies: list[Any]


class _ApprovalIndex:
    """What the approval gate decides for each tool (tool_framework.approval_after_rules):
    the default for a message no step applies to (the tool's own setting, then the
    organization program's tool policies), and the live workflows, program steps and mailbox
    tool policies that flip it."""

    def __init__(self, org_policies: list[Any], sources: list[_ApprovalSource]) -> None:
        self._org_policies = org_policies
        self._sources = sources

    def describe(self, definition: Any, file_policy: FileSendPolicy | None = None) -> dict[str, Any]:
        base = definition.default_requires_approval
        default = approval_after_rules(definition, _in_force(None, self._org_policies, definition.name), base)
        exceptions: list[dict[str, Any]] = []
        for source in self._sources:
            effects = _in_force(source.effects, source.policies, definition.name)
            if approval_after_rules(definition, effects, base) == default:
                continue
            entry: dict[str, Any] = {"kind": source.kind, "program": source.program}
            if source.name:
                entry["name"] = source.name
            if entry not in exceptions:
                exceptions.append(entry)
        described = {
            "runs_without_asking": not default,
            "set_by": {"kind": "policy", "program": "Organization program"} if default != base else None,
            "exceptions": exceptions,
        }
        # --- file send policy --- an outside tool that takes files: does a call that gives it
        # one wait for a person (tool_framework.file_send_approval — the gate's own rule)?
        if file_policy is not None:
            described["files"] = self._describe_files(definition, base, file_policy)
        return described

    def _describe_files(self, definition: Any, base: bool, policy: FileSendPolicy) -> dict[str, Any]:
        def decide(effects: RuleEffects) -> Any:
            return file_send_approval(definition, effects, approval_after_rules(definition, effects, base), policy)

        default = decide(_in_force(None, self._org_policies, definition.name))
        allowed_by: dict[str, Any] | None = None
        if not default.requires_approval:
            allowed_by = {
                "workflow": {"kind": "policy", "program": "Organization program"},
                "tool": {"kind": "admin", "scope": "tool"},
                "server": {"kind": "admin", "scope": "server"},
            }.get(str(default.allowed_by))
        exceptions: list[dict[str, Any]] = []
        for source in self._sources:
            if decide(_in_force(source.effects, source.policies, definition.name)).requires_approval == default.requires_approval:
                continue
            entry: dict[str, Any] = {"kind": source.kind, "program": source.program}
            if source.name:
                entry["name"] = source.name
            if entry not in exceptions:
                exceptions.append(entry)
        return {"asks_first": default.requires_approval, "allowed_by": allowed_by, "exceptions": exceptions}
    # --- end file send policy ---


async def _approval_index(caller: _Caller) -> _ApprovalIndex:
    setup = caller.runtime.setup_service
    live_steps: dict[tuple[str, str], str] = {}
    try:
        for brief in await setup.list_workflows(caller.tenant):
            if brief.get("status") != "live":
                continue
            for step in brief.get("steps") or []:
                ref = str(step.get("scope") or "org")
                live_steps[(ref, step_id_for(str(step.get("name") or "")))] = str(brief.get("name") or "")
    except Exception:  # noqa: BLE001 - workflow names are a nicety; steps still show
        logger.debug("connections: could not read workflows for %s", caller.tenant, exc_info=True)
    sources: list[_ApprovalSource] = []
    try:
        programs = await caller.runtime.rules_engine.list_programs(caller.tenant)
    except Exception:  # noqa: BLE001 - an unreadable program must not take the screen down
        logger.warning("connections: could not read programs for %s", caller.tenant, exc_info=True)
        programs = []
    # The org program applies to every message; its tool policies set each tool's default.
    org_policies = [policy for program in programs if program.scope.kind == RuleScopeKind.GLOBAL for policy in program.policies]
    for program in programs:
        scope = program.scope
        if scope.kind == RuleScopeKind.GLOBAL:
            ref, label, policies = "org", "Organization program", org_policies
        else:
            if not caller.access.can_see_mailbox(str(scope.ref)):
                continue
            ref = f"mailbox:{scope.ref}"
            label = f"Mailbox program ({caller.addresses.get(str(scope.ref)) or scope.ref})"
            policies = [*org_policies, *program.policies]
            if program.policies:  # this mailbox's own tool policies, for all of its mail
                sources.append(_ApprovalSource(kind="policy", name=None, program=label, effects=None, policies=policies))
        for step in program.steps:
            if not step.enabled or step.dry_run or not step.in_force():
                continue
            workflow = live_steps.get((ref, step.id))
            sources.append(
                _ApprovalSource(
                    kind="workflow" if workflow else "step",
                    name=workflow or step.name,
                    program=label,
                    effects=step.effects,
                    policies=policies,
                )
            )
    return _ApprovalIndex(org_policies, sources)


# ---------------------------------------------------------------------------
# Rows
# ---------------------------------------------------------------------------


def _tool_entry(
    definition: Any, index: _ApprovalIndex, server_id: str, file_policy: FileSendPolicy | None = None
) -> dict[str, Any]:
    prefix = f"{server_id}."
    short = definition.name[len(prefix):] if definition.name.startswith(prefix) else definition.name
    title = (definition.annotations or {}).get("title") if isinstance(definition.annotations, dict) else None
    return {
        "name": definition.name,
        "label": _clip(str(title).strip(), 80) if title and str(title).strip() else _humanize(short),
        "description": _first_sentence(definition.description, 160),
        "available": bool(definition.enabled) and definition.health == ToolHealth.HEALTHY,
        "read_only": not definition.side_effects,
        **index.describe(definition, file_policy),
    }


async def _describe(caller: _Caller, manifest: Any) -> dict[str, Any]:
    """The connection facts for one server: ``McpOAuthManager.describe_connection`` when this
    build has it (per-user sign-ins), else the same shape from the workspace-level status."""
    manager = caller.runtime.setup_service.mcp_oauth
    raw: dict[str, Any] | None = None
    describe = getattr(manager, "describe_connection", None)
    if callable(describe):
        try:
            result = describe(caller.tenant, manifest.id, user_id=caller.session_user_id)
            if inspect.isawaitable(result):
                result = await result
            raw = dict(result) if isinstance(result, dict) else None
        except Exception:  # noqa: BLE001 - fall back to the workspace-level status
            logger.warning("connections: describe_connection failed for %s/%s", caller.tenant, manifest.id, exc_info=True)
    if raw is None:
        summary = await manager.auth_summary(caller.tenant, manifest)
        raw = {
            "connection": "workspace",
            "auth": {"oauth": "oauth", "headers": "token"}.get(str(summary.get("type")), "none"),
            "state": summary.get("status"),
            "account": summary.get("account"),
            "checked_at": summary.get("last_checked_at"),
            "error": summary.get("error"),
            "can_manage": caller.workspace_manager,
            "connected_users": None,
        }
    connection = raw.get("connection") if raw.get("connection") in _CONNECTIONS else "workspace"
    users = raw.get("connected_users")
    return {
        "connection": connection,
        "auth": raw.get("auth") if raw.get("auth") in _AUTHS else "none",
        "state": raw.get("state") if raw.get("state") in _STATES else "not_applicable",
        "account": _text(raw.get("account"), 120),
        "checked_at": _iso(raw.get("checked_at")),
        "error": scrub_error(raw.get("error")),
        # A shared connection is the workspace managers' to check even when it has no sign-in
        # or key to manage (describe_connection's can_manage is about the credential).
        "can_manage": bool(raw.get("can_manage")) or (connection == "workspace" and caller.workspace_manager),
        "connected_users": users if isinstance(users, int) and not isinstance(users, bool) else None,
    }


def _tool_status(
    *, enabled: bool, described: dict[str, Any], available: int, last: dict[str, Any] | None, needs_secret: bool
) -> tuple[str, str | None, str | None]:
    """(status, error, checked_at): what the row says, most pressing first."""
    state = described["state"]
    error = described["error"]
    last_at = last.get("checked_at") if last else None
    checked_at = _latest(described["checked_at"], last_at)
    if not enabled:
        return "disabled", None, checked_at
    # Waiting for a sign-in: there is no connection to have checked (an earlier check, or the
    # time it was connected, belongs to the sign-in that is gone).
    if state == "needs_sign_in":
        return "needs_sign_in", error, None
    if state == "expired":
        return "reconnect", error, described["checked_at"]
    if needs_secret and described["auth"] != "oauth":
        return "needs_secret", None, checked_at
    if last is not None and _newer(last_at, described["checked_at"]):
        if not last.get("ok"):
            return "error", last.get("error") or error, checked_at
        if state != "error":
            return "connected", None, checked_at
    if state == "error":
        return "error", error, checked_at
    if state == "connected":
        return "connected", error, checked_at
    if available:
        return "connected", None, checked_at
    return "not_connected", None, checked_at


def _tool_actions(row: dict[str, Any]) -> list[str]:
    if not row["can_manage"] or row["status"] == "disabled":
        return []
    if row["auth"] != "oauth":
        return ["check", "ask_assistant"] if row["status"] in ("needs_secret", "not_connected", "error") else ["check"]
    actions: list[str] = []
    if row["status"] == "reconnect":
        actions.append("reconnect")
    elif row["state"] != "connected" and row["status"] in ("needs_sign_in", "error"):
        actions.append("sign_in")
    if row["state"] == "connected":
        actions.append("check")
    if row["state"] in ("connected", "expired"):
        actions.append("disconnect")
    # Everyone's own sign-ins to a per-user tool (…/oauth/disconnect?all_users=true): only for
    # whoever manages the workspace's connections — the people describe_connection tells
    # how many are connected.
    if row["connection"] == "per_user" and (row["connected_users"] or 0) > 0:
        actions.append("disconnect_all")
    return actions


async def _tool_row(
    caller: _Caller,
    manifest: Any,
    index: _ApprovalIndex,
    *,
    secret_servers: set[str],
) -> dict[str, Any]:
    runtime = caller.runtime
    manager = runtime.setup_service.mcp_oauth
    described = await _describe(caller, manifest)
    registered = runtime.tool_registry.list_tools(caller.tenant, tags=[f"mcp_server:{manifest.id}"])
    # --- file send policy --- tools that take files also say whether files go without asking.
    tools = [
        _tool_entry(
            definition,
            index,
            manifest.id,
            await runtime.tool_registry.file_send_policy(caller.tenant, definition) if sends_files_out(definition) else None,
        )
        for definition in registered
    ]
    available = sum(1 for tool in tools if tool["available"])
    last = await _load_check(runtime.persistence, caller.tenant, "mcp", manifest.id)
    status, error, checked_at = _tool_status(
        enabled=bool(manifest.enabled),
        described=described,
        available=available,
        last=last,
        needs_secret=manifest.id in secret_servers,
    )
    runs_on, local = _runs_on(manifest)
    provider_host = None
    if described["auth"] == "oauth":
        provider_host = _text(manager.provider_host_for(await manager.get_status(caller.tenant, manifest.id), manifest), 120)
    row: dict[str, Any] = {
        "kind": "mcp",
        "id": manifest.id,
        "name": _text(await manager.display_name(caller.tenant, manifest), 80) or manifest.id,
        "runs_on": runs_on,
        "local": local,
        "enabled": bool(manifest.enabled),
        **described,
        "status": status,
        "error": error,
        "checked_at": checked_at,
        "provider_host": provider_host,
        "tool_count": len(registered) or len(manifest.tools),
        "available_tool_count": available,
        "tools": tools,
    }
    row["read_only_reason"] = (
        None if row["can_manage"] else (READ_ONLY_SHARED if row["connection"] == "workspace" else READ_ONLY_PERSONAL)
    )
    row["actions"] = _tool_actions(row)
    return row


def _is_system(mailbox: Any) -> bool:
    return mailbox.id == SYSTEM_MAILBOX_ID or mailbox.provider == "system" or bool((mailbox.settings or {}).get("system_mailbox"))


def _mailbox_status(
    *, pending_secret: bool, watch: Any, last: dict[str, Any] | None
) -> tuple[str, str | None, str | None]:
    """(status, error, checked_at) from the mail watch and the last "Check now" — no live
    connection. A watch the supervisor stopped on an auth error needs a reconnect."""
    if pending_secret:
        return "needs_sign_in", None, last.get("checked_at") if last else None
    polled = _iso(getattr(watch, "last_polled_at", None)) if watch is not None else None
    last_at = last.get("checked_at") if last else None
    if watch is not None and not watch.enabled and watch.last_error:
        return "reconnect", scrub_error(watch.last_error), _latest(polled, last_at)
    if last is not None and _newer(last_at, polled):
        if last.get("ok"):
            return "connected", None, last_at
        if last.get("reason") == "no_credential":
            return "needs_sign_in", None, last_at
        return "error", last.get("error"), last_at
    if watch is not None and watch.consecutive_failures and watch.last_error:
        return "error", scrub_error(watch.last_error), _latest(polled, last_at)
    if polled:
        return "connected", None, polled
    return "unknown", None, None


async def _watch_state(deps: Any, tenant: str, mailbox_id: str) -> Any:
    store = getattr(deps, "watch_store", None)
    if store is None:
        return None
    try:
        return await store.get(tenant, mailbox_id)
    except Exception:  # noqa: BLE001 - an unreadable watch state reads as "not checked yet"
        logger.debug("connections: unreadable watch state for %s/%s", tenant, mailbox_id, exc_info=True)
        return None


async def _mailbox_row(
    deps: Any, visibility: ConversationVisibility, caller: _Caller, mailbox: Any, *, secret_mailboxes: set[str]
) -> dict[str, Any]:
    watch = await _watch_state(deps, caller.tenant, mailbox.id)
    last = await _load_check(caller.runtime.persistence, caller.tenant, "mailbox", mailbox.id)
    status, error, checked_at = _mailbox_status(pending_secret=mailbox.id in secret_mailboxes, watch=watch, last=last)
    try:
        await visibility.require_mailbox_authority(caller.request, caller.tenant, mailbox)
        can_manage = True
    except HTTPException:
        can_manage = False
    provider = str(mailbox.provider or "")
    actions = ["check"]
    server_sign_in = mailbox.settings.get("server_sign_in")  # automailic.mailbox_connect
    if can_manage and status in ("needs_sign_in", "reconnect", "error"):
        owned = caller.user_id is not None and mailbox.user_id == caller.user_id
        actions.append("sign_in" if server_sign_in and owned else "ask_assistant")
    return {
        "kind": "mailbox",
        "id": mailbox.id,
        "address": _text(mailbox.address, 200),
        "provider": provider,
        "server_sign_in": server_sign_in,
        "provider_label": _PROVIDER_LABELS.get(provider.lower(), _humanize(provider) or "Mailbox"),
        "owned": bool(caller.user_id) and mailbox.user_id == caller.user_id,
        "status": status,
        "error": error,
        "checked_at": checked_at,
        "can_manage": can_manage,
        "read_only_reason": None if can_manage else READ_ONLY_MAILBOX,
        "actions": actions,
    }


def _scope_summary(scopes: list[str]) -> tuple[list[dict[str, str]], str]:
    items: list[dict[str, str]] = []
    for scope in scopes:
        base = scope.partition("@")[0]
        label = _SCOPE_WORDS.get(base, base)
        if not any(item["label"] == label for item in items):
            items.append({"scope": base, "label": label})
    words = [item["label"] for item in items]
    if not words:
        return items, "Has no access."
    listed = words[0] if len(words) == 1 else ", ".join(words[:-1]) + " and " + words[-1]
    return items, f"Can {listed}."


async def _app_rows(request: Request, caller: _Caller) -> list[dict[str, Any]]:
    bridge = getattr(request.app.state, "bridge", None) or getattr(caller.runtime, "bridge", None)
    if bridge is None or not caller.user_id:
        return []
    now = utc_now()
    rows: list[dict[str, Any]] = []
    for registration in await bridge.apps.list(caller.tenant, include_revoked=False):
        if registration.created_by != caller.user_id:
            continue  # the apps the caller registered (they act as the caller)
        scopes, summary = _scope_summary(list(registration.scopes or []))
        expires = registration.token_expires_at
        try:
            expired = expires is not None and expires <= now
        except TypeError:  # a naive timestamp from older data: read it as UTC
            expired = expires.replace(tzinfo=now.tzinfo) <= now
        rows.append(
            {
                "kind": "app",
                "id": registration.id,
                "name": _text(registration.name, 80) or registration.id,
                "app_kind": str(registration.kind),
                "scopes": scopes,
                "summary": summary,
                "last_used_at": _iso(registration.last_seen_at),
                "created_at": _iso(registration.created_at),
                "status": "expired" if expired else "active",
                "can_manage": True,
                "read_only_reason": None,
                "actions": ["revoke"],
            }
        )
    return rows


# --- connections: chat parity --- module level (were nested in ``register``, unchanged) so the
# assistant's connections.list / connections.check (setup/connection_tools.py) run the very same
# read model and Check now as this screen.


async def _pending_secrets(caller: _Caller) -> tuple[set[str], set[str]]:
    """Servers and mailboxes still waiting for a secret typed into a secure form."""
    servers: set[str] = set()
    mailboxes: set[str] = set()
    try:
        requests = await caller.runtime.setup_service.list_secure_input_requests(caller.tenant)
    except Exception:  # noqa: BLE001
        logger.debug("connections: could not read secure-input requests", exc_info=True)
        return servers, mailboxes
    for item in requests:
        metadata = item.metadata or {}
        if isinstance(metadata.get("server_id"), str):
            servers.add(metadata["server_id"])
        if isinstance(metadata.get("mailbox_id"), str):
            mailboxes.add(metadata["mailbox_id"])
    return servers, mailboxes


async def _run_mcp_check(
    caller: _Caller, manifest: Any, row: dict[str, Any], *, actor: str = "api.connections.check"
) -> None:
    """Re-check one server with the code that already does it: the background sign-in
    check (refresh ahead of expiry) for a hosted sign-in, then a refresh — connect and
    discover the tools — which also finds a rejected sign-in or a server that won't start."""
    setup = caller.runtime.setup_service
    manager = setup.mcp_oauth
    persistence = caller.runtime.persistence
    if row["auth"] == "oauth":
        if row["state"] != "connected":
            return  # nothing to check until someone signs in (the row already says so)
        if row["connection"] == "per_user":
            # One person's own sign-in: renew it ahead of expiry (or find it dead). The
            # server's tools are shared, so there is nothing more to rediscover for them.
            if caller.user_id:
                await manager.check_server(
                    caller.tenant, manifest, next_check_in=manager.check_interval_s(), subject=caller.user_id
                )
            return
        outcome = await manager.check_server(caller.tenant, manifest, next_check_in=manager.check_interval_s())
        if outcome in ("expired", "not_connected"):
            return  # the sign-in status now carries it (Reconnect)
        if outcome == "error":
            doc = await manager.get_status(caller.tenant, manifest.id)
            await _save_check(persistence, caller.tenant, "mcp", manifest.id, ok=False, error=doc.get("error"))
            return
    try:
        result = await setup.refresh_mcp_server(caller.tenant, manifest.id, actor=actor)
    except Exception as exc:  # noqa: BLE001 - report it on the row, never as a 500
        logger.warning("connections: checking %s/%s failed", caller.tenant, manifest.id, exc_info=True)
        result = {"connected": False, "error": str(exc) or type(exc).__name__}
    if result.get("status") == "needs_sign_in":
        return  # the sign-in status says what to do next
    connected = bool(result.get("connected"))
    await _save_check(
        persistence,
        caller.tenant,
        "mcp",
        manifest.id,
        ok=connected,
        error=None if connected else (result.get("error") or result.get("message") or "The server didn't respond."),
    )


# --- end connections: chat parity ---


# ---------------------------------------------------------------------------
# Routes
# ---------------------------------------------------------------------------


def register(app, deps):
    visibility = ConversationVisibility(deps)

    async def _caller(request: Request, tenant: str) -> _Caller:
        # ``tenant`` has already been through deps.get_tenant_id (session-pinned).
        runtime = deps.get_runtime(request)
        access = await visibility.access(request, tenant)
        session = getattr(request.state, "session_record", None)
        session_user_id = session.user_id if session is not None else None
        user_id = session_user_id
        if user_id is None:
            try:
                user_id = await deps._acting_user_id(tenant)
            except HTTPException:
                user_id = None
        if session_user_id is None:
            workspace_manager = True  # the trusted single-user host keeps the access it had
        else:
            is_manager = getattr(runtime.setup_service.mcp_oauth, "is_connection_manager", None)
            try:
                workspace_manager = (
                    bool(await is_manager(tenant, session_user_id)) if callable(is_manager) else bool(access.unrestricted)
                )
            except Exception:  # noqa: BLE001 - a lookup failure grants nothing
                workspace_manager = False
        mailboxes = await deps.async_persistence.list_mailboxes(tenant)
        return _Caller(
            request=request,
            tenant=tenant,
            runtime=runtime,
            access=access,
            user_id=user_id,
            session_user_id=session_user_id,
            workspace_manager=workspace_manager,
            addresses={mailbox.id: mailbox.address for mailbox in mailboxes},
        )

    async def _manifest(caller: _Caller, server_id: str) -> Any:
        try:
            return await caller.runtime.setup_service.mcp_oauth.load_manifest(caller.tenant, server_id)
        except Exception as exc:  # McpOAuthNotFoundError (or an unreadable manifest)
            raise HTTPException(status_code=404, detail=f"no tool server {server_id!r}") from exc

    async def _one_tool_row(caller: _Caller, manifest: Any) -> dict[str, Any]:
        secret_servers, _ = await _pending_secrets(caller)
        return await _tool_row(caller, manifest, await _approval_index(caller), secret_servers=secret_servers)

    async def _visible_mailbox(caller: _Caller, mailbox_id: str) -> Any:
        try:
            mailbox = await deps.async_persistence.get_mailbox(caller.tenant, mailbox_id)
        except PersistenceNotFoundError as exc:
            raise HTTPException(status_code=404, detail="mailbox not found") from exc
        if _is_system(mailbox):
            raise HTTPException(status_code=404, detail="mailbox not found")
        if not caller.access.can_see_mailbox(mailbox.id):
            raise HTTPException(status_code=403, detail=MAILBOX_NOT_VISIBLE_DETAIL)
        return mailbox

    @app.get("/api/connections")
    async def list_connections(
        request: Request,
        tenant_id: str = Header(default=None, alias="X-Tenant-Id"),
    ) -> dict[str, object]:
        resolved_tenant_id = await deps.get_tenant_id(request, tenant_id)
        caller = await _caller(request, resolved_tenant_id)
        index = await _approval_index(caller)
        secret_servers, secret_mailboxes = await _pending_secrets(caller)
        setup = caller.runtime.setup_service
        tools = [
            await _tool_row(caller, manifest, index, secret_servers=secret_servers)
            for manifest in await setup.list_mcp_servers(resolved_tenant_id)
        ]
        tools.sort(key=lambda row: str(row["name"]).lower())
        mailboxes = [
            await _mailbox_row(deps, visibility, caller, mailbox, secret_mailboxes=secret_mailboxes)
            for mailbox in await deps.async_persistence.list_mailboxes(resolved_tenant_id)
            if not _is_system(mailbox) and caller.access.can_see_mailbox(mailbox.id)
        ]
        return {
            "tools": tools,
            "mailboxes": mailboxes,
            "apps": await _app_rows(request, caller),
            "generated_at": utc_now().isoformat(),
        }

    @app.post("/api/connections/mcp/{server_id}/check")
    async def check_mcp_connection(
        server_id: str,
        request: Request,
        tenant_id: str = Header(default=None, alias="X-Tenant-Id"),
    ) -> dict[str, object]:
        resolved_tenant_id = await deps.get_tenant_id(request, tenant_id)
        caller = await _caller(request, resolved_tenant_id)
        manifest = await _manifest(caller, server_id)
        row = await _one_tool_row(caller, manifest)
        if not row["can_manage"]:
            raise HTTPException(status_code=403, detail=row["read_only_reason"] or READ_ONLY_SHARED)
        if manifest.enabled:
            await _run_mcp_check(caller, manifest, row)
            manifest = await _manifest(caller, server_id)  # a refresh may have re-marked it
        return {"connection": await _one_tool_row(caller, manifest)}

    @app.post("/api/connections/mailboxes/{mailbox_id}/check")
    async def check_mailbox_connection(
        mailbox_id: str,
        request: Request,
        tenant_id: str = Header(default=None, alias="X-Tenant-Id"),
    ) -> dict[str, object]:
        resolved_tenant_id = await deps.get_tenant_id(request, tenant_id)
        caller = await _caller(request, resolved_tenant_id)
        mailbox = await _visible_mailbox(caller, mailbox_id)
        result = await caller.runtime.setup_service.healthcheck_mailbox(resolved_tenant_id, mailbox.id)
        ok = bool(result.get("ok"))
        await _save_check(
            caller.runtime.persistence,
            resolved_tenant_id,
            "mailbox",
            mailbox.id,
            ok=ok,
            error=result.get("error"),
            reason=result.get("reason"),
        )
        _, secret_mailboxes = await _pending_secrets(caller)
        row = await _mailbox_row(deps, visibility, caller, mailbox, secret_mailboxes=secret_mailboxes)
        watch = await _watch_state(deps, resolved_tenant_id, mailbox.id)
        if ok and row["can_manage"] and watch is not None and (not watch.enabled or watch.last_error):
            # It works again: bring the mail watch the supervisor stopped back to life (as a
            # fresh sign-in does), then report the row with the restarted watch.
            from automailic.api.routes.mail import _restart_watch_if_connected  # noqa: PLC0415

            await _restart_watch_if_connected(deps, resolved_tenant_id, mailbox.id, result)
            row = await _mailbox_row(deps, visibility, caller, mailbox, secret_mailboxes=secret_mailboxes)
        return {"mailbox": row}

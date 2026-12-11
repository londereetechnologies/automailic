"""Scope vocabulary for app tokens, and the route allowlist they unlock.

An *app token* (see :mod:`automailic.bridge.apps`) is an ordinary automailic session minted
for a registered external app — a local Claude Code, say — that carries ``app_id`` and a
list of **scopes**. It acts as the human who registered it (same tenant, same mailboxes),
but only on the routes its scopes map to below. Everything else answers 403, so an app
token can never change configuration, send mail, or reach the operator's admin surfaces.
Two opt-in scopes (both off by default) make it a read-only admin console:
``mail:search`` searches the owner's mailboxes, and ``admin:read`` reads health, setup and
automation programs through bridge-owned read-only views (``automailic.bridge.admin``).

A scope may be *qualified* to one conversation or one task — ``files:read@conversation:c1``,
``tasks:work@task:t9`` — which is how a spawned headless worker gets a token that can only
see its own conversation's files and complete its own task.
"""

from __future__ import annotations

import re
from collections.abc import Iterable
from dataclasses import dataclass

SCOPE_CONVERSATIONS_READ = "conversations:read"
SCOPE_MESSAGES_WRITE = "messages:write"
SCOPE_FILES_READ = "files:read"
SCOPE_FILES_WRITE = "files:write"
SCOPE_TASKS_WORK = "tasks:work"
SCOPE_APPROVALS_READ = "approvals:read"
SCOPE_APPROVALS_DECIDE = "approvals:decide"
SCOPE_MAIL_SEARCH = "mail:search"
SCOPE_ADMIN_READ = "admin:read"
SCOPE_MAIL_TRIAGE = "mail:triage"

#: Every scope an app may be granted, in canonical (display) order.
ALL_SCOPES: tuple[str, ...] = (
    SCOPE_CONVERSATIONS_READ,
    SCOPE_MESSAGES_WRITE,
    SCOPE_FILES_READ,
    SCOPE_FILES_WRITE,
    SCOPE_TASKS_WORK,
    SCOPE_APPROVALS_READ,
    SCOPE_APPROVALS_DECIDE,
    SCOPE_MAIL_SEARCH,
    SCOPE_ADMIN_READ,
    SCOPE_MAIL_TRIAGE,
)

#: The admin-console scopes (docs/claude-admin-console.md): opt-in, never granted by default.
ADMIN_CONSOLE_SCOPES: tuple[str, ...] = (SCOPE_MAIL_SEARCH, SCOPE_ADMIN_READ, SCOPE_MAIL_TRIAGE)

#: What a new app gets unless the operator says otherwise. ``approvals:decide`` is OFF by
#: default: approvals stay a human decision made in automailic unless explicitly delegated.
DEFAULT_SCOPES: tuple[str, ...] = (
    SCOPE_CONVERSATIONS_READ,
    SCOPE_MESSAGES_WRITE,
    SCOPE_FILES_READ,
    SCOPE_FILES_WRITE,
    SCOPE_TASKS_WORK,
    SCOPE_APPROVALS_READ,
)

SCOPE_DESCRIPTIONS: dict[str, str] = {
    SCOPE_CONVERSATIONS_READ: "List conversations and read their timelines (email content is labelled untrusted).",
    SCOPE_MESSAGES_WRITE: "Post a message into a conversation — this wakes the automailic agent there.",
    SCOPE_FILES_READ: "List and download a conversation's files (/mail attachments, /workspace outputs).",
    SCOPE_FILES_WRITE: "Upload files into a conversation's /workspace.",
    SCOPE_TASKS_WORK: "See, claim, complete and fail delegated tasks.",
    SCOPE_APPROVALS_READ: "See which agent actions are waiting for human approval.",
    SCOPE_APPROVALS_DECIDE: "Approve or deny pending agent actions (off by default).",
    SCOPE_MAIL_SEARCH: "Search the owner's mailboxes and read matching messages, labelled untrusted (off by default).",
    SCOPE_ADMIN_READ: (
        "Read workspace health, setup and automation programs, and explain how a message was handled; "
        "the owner must be an org admin or the workspace owner (off by default)."
    ),
}

SCOPE_DESCRIPTIONS[SCOPE_MAIL_TRIAGE] = (
    "Count and select across the owner's whole mailbox, and REQUEST batch actions (archive, move, "
    "spam, mark, star, unsubscribe, undo): each runs only after the owner approves it in automailic "
    "(off by default)."
)

_QUALIFIER_KINDS = ("conversation", "task")


def normalize_scopes(scopes: Iterable[str] | None) -> list[str]:
    """Validate and canonicalize a scope list (unknown base scopes raise ``ValueError``).

    Qualified scopes (``files:read@conversation:c1``) are kept verbatim after validating the
    base scope and the qualifier kind. Order: canonical base order, qualified after plain.
    """
    if scopes is None:
        return list(DEFAULT_SCOPES)
    seen: dict[str, None] = {}
    for raw in scopes:
        scope = str(raw).strip()
        if not scope:
            continue
        base, _, qualifier = scope.partition("@")
        if base not in ALL_SCOPES:
            raise ValueError(f"unknown scope {base!r}; valid scopes: {', '.join(ALL_SCOPES)}")
        if qualifier:
            if base in ADMIN_CONSOLE_SCOPES:
                # The console scopes are the operator's; a token for one conversation or task (a
                # delegated worker doing the mail agent's work) never holds them.
                raise ValueError(f"{base} can't be limited to one conversation or task")
            kind, _, ref = qualifier.partition(":")
            if kind not in _QUALIFIER_KINDS or not ref:
                raise ValueError(f"invalid scope qualifier in {scope!r} (use @conversation:<id> or @task:<id>)")
        seen[scope] = None
    order = {name: index for index, name in enumerate(ALL_SCOPES)}
    return sorted(seen, key=lambda item: (order[item.partition("@")[0]], "@" in item, item))


def qualified(scope: str, *, conversation_id: str | None = None, task_id: str | None = None) -> str:
    """Build a qualified scope string (exactly one of ``conversation_id`` / ``task_id``)."""
    if conversation_id is not None:
        return f"{scope}@conversation:{conversation_id}"
    if task_id is not None:
        return f"{scope}@task:{task_id}"
    return scope


def has_scope(
    granted: Iterable[str] | None,
    scope: str,
    *,
    conversation_id: str | None = None,
    task_id: str | None = None,
    any_variant: bool = False,
) -> bool:
    """Whether ``granted`` satisfies ``scope`` (optionally for one conversation / task).

    An unqualified grant satisfies every qualified check. ``any_variant`` accepts any
    qualified grant of the base scope (for list routes that filter their own results).
    """
    granted_set = set(granted or ())
    if scope in granted_set:
        return True
    if any_variant and any(item.partition("@")[0] == scope for item in granted_set):
        return True
    if conversation_id is not None and qualified(scope, conversation_id=conversation_id) in granted_set:
        return True
    if task_id is not None and qualified(scope, task_id=task_id) in granted_set:
        return True
    return False


def qualifier_refs(granted: Iterable[str] | None, scope: str, kind: str) -> set[str] | None:
    """The ids a (possibly qualified) scope is limited to; ``None`` when granted unqualified."""
    refs: set[str] = set()
    for item in granted or ():
        base, _, qualifier = item.partition("@")
        if base != scope:
            continue
        if not qualifier:
            return None
        q_kind, _, ref = qualifier.partition(":")
        if q_kind == kind and ref:
            refs.add(ref)
    return refs


# ----------------------------------------------------------------------------------------
# Route allowlist for app tokens
# ----------------------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class _RouteRule:
    method: str
    pattern: re.Pattern[str]
    scopes: tuple[str, ...]  # any one of these satisfies the route
    # How the scope is matched: "plain" (unqualified grant required), "conversation" /
    # "task" (qualified grant for the path's id accepted), "any" (any variant: the route
    # filters its own results), "none" (any valid app token).
    match: str


def _rule(method: str, pattern: str, scopes: tuple[str, ...], match: str) -> _RouteRule:
    return _RouteRule(method, re.compile(pattern), scopes, match)


_C = r"(?P<conversation_id>[^/]+)"
_T = r"(?P<task_id>[^/]+)"
# Literal routes that share a prefix with ``/api/conversations/{id}`` must never be mistaken for
# a conversation id (``pending-approvals`` is NOT mailbox-checked, so it stays out of reach).
_LEGACY_LITERALS = ("pending-approvals",)
_C_LEGACY = r"(?P<conversation_id>(?!(?:" + "|".join(_LEGACY_LITERALS) + r")$)[^/]+)"

# Order matters: literal segments ("pending-approvals") before the {id} catch-alls.
_APP_ROUTE_RULES: tuple[_RouteRule, ...] = (
    # Existing conversation routes that enforce the owner's mailbox access (the bridge's own
    # routes below cover listing, files and approvals with the same check).
    _rule("GET", rf"^/api/conversations/{_C_LEGACY}$", (SCOPE_CONVERSATIONS_READ,), "conversation"),
    _rule("POST", rf"^/api/conversations/{_C_LEGACY}/chat$", (SCOPE_MESSAGES_WRITE,), "conversation"),
    _rule("POST", rf"^/api/conversations/{_C_LEGACY}/approve$", (SCOPE_APPROVALS_DECIDE,), "plain"),
    _rule("POST", rf"^/api/conversations/{_C_LEGACY}/deny$", (SCOPE_APPROVALS_DECIDE,), "plain"),
    # The bridge's own app-facing surface.
    _rule("GET", r"^/api/bridge/whoami$", (), "none"),
    # Signing out: an app token may revoke its own registration (and so itself), nothing else.
    _rule("POST", r"^/api/bridge/whoami/revoke$", (), "none"),
    _rule("GET", r"^/api/bridge/events$", (SCOPE_TASKS_WORK, SCOPE_APPROVALS_READ), "any"),
    _rule("GET", r"^/api/bridge/approvals$", (SCOPE_APPROVALS_READ,), "plain"),
    _rule("GET", r"^/api/bridge/tasks$", (SCOPE_TASKS_WORK,), "any"),
    _rule("GET", rf"^/api/bridge/tasks/{_T}$", (SCOPE_TASKS_WORK,), "task"),
    _rule("POST", rf"^/api/bridge/tasks/{_T}/claim$", (SCOPE_TASKS_WORK,), "task"),
    _rule("POST", rf"^/api/bridge/tasks/{_T}/complete$", (SCOPE_TASKS_WORK,), "task"),
    _rule("POST", rf"^/api/bridge/tasks/{_T}/fail$", (SCOPE_TASKS_WORK,), "task"),
    _rule("GET", r"^/api/bridge/conversations$", (SCOPE_CONVERSATIONS_READ,), "plain"),
    _rule("GET", rf"^/api/bridge/conversations/{_C}$", (SCOPE_CONVERSATIONS_READ,), "conversation"),
    _rule("GET", rf"^/api/bridge/conversations/{_C}/files$", (SCOPE_FILES_READ,), "conversation"),
    _rule("GET", rf"^/api/bridge/conversations/{_C}/files/content$", (SCOPE_FILES_READ,), "conversation"),
    _rule("POST", rf"^/api/bridge/conversations/{_C}/files$", (SCOPE_FILES_WRITE,), "conversation"),
    _rule("POST", rf"^/api/bridge/conversations/{_C}/messages$", (SCOPE_MESSAGES_WRITE,), "conversation"),
    # The admin console (docs/claude-admin-console.md): read-only, bridge-owned views. The
    # routes narrow to the owner's mailboxes themselves; admin:read also checks the owner's role.
    _rule("POST", r"^/api/bridge/search$", (SCOPE_MAIL_SEARCH,), "plain"),
    _rule("POST", r"^/api/bridge/search/read$", (SCOPE_MAIL_SEARCH,), "plain"),
    _rule("GET", r"^/api/bridge/admin/status$", (SCOPE_ADMIN_READ,), "plain"),
    _rule("GET", r"^/api/bridge/admin/program$", (SCOPE_ADMIN_READ,), "plain"),
    _rule("POST", r"^/api/bridge/admin/program/explain$", (SCOPE_ADMIN_READ,), "plain"),
    # Whole-mailbox triage: counts and selections are read here; a batch or undo is only a
    # REQUEST, which automailic puts in front of the owner as an approval card.
    _rule("POST", r"^/api/bridge/triage/stats$", (SCOPE_MAIL_TRIAGE,), "plain"),
    _rule("POST", r"^/api/bridge/triage/select$", (SCOPE_MAIL_TRIAGE,), "plain"),
    _rule("GET", r"^/api/bridge/triage/selections/(?P<selection_id>[A-Za-z0-9_\-]+)$", (SCOPE_MAIL_TRIAGE,), "plain"),
    _rule("GET", r"^/api/bridge/triage/batches$", (SCOPE_MAIL_TRIAGE,), "plain"),
    _rule("POST", r"^/api/bridge/triage/batch$", (SCOPE_MAIL_TRIAGE,), "plain"),
    _rule("POST", r"^/api/bridge/triage/undo$", (SCOPE_MAIL_TRIAGE,), "plain"),
    _rule("POST", r"^/api/bridge/triage/combine$", (SCOPE_MAIL_TRIAGE,), "plain"),
    # Folders: listing reads; creating one adds an empty folder (no approval, as in the app).
    _rule("GET", r"^/api/bridge/triage/folders$", (SCOPE_MAIL_TRIAGE,), "plain"),
    _rule("POST", r"^/api/bridge/triage/folders$", (SCOPE_MAIL_TRIAGE,), "plain"),
    _rule("POST", r"^/api/bridge/triage/plan$", (SCOPE_MAIL_TRIAGE,), "plain"),
    _rule("POST", r"^/api/bridge/triage/plan-program$", (SCOPE_MAIL_TRIAGE,), "plain"),
    _rule("GET", r"^/api/bridge/triage/plans$", (SCOPE_MAIL_TRIAGE,), "plain"),
    _rule("POST", r"^/api/bridge/triage/apply$", (SCOPE_MAIL_TRIAGE,), "plain"),
    # A one-time link for the operator to type a pending secret into automailic (never via the app).
    _rule("POST", r"^/api/bridge/admin/secret-link$", (SCOPE_ADMIN_READ,), "plain"),
)


def app_route_denial(method: str, path: str, granted: Iterable[str] | None) -> str | None:
    """Why an app token may NOT call ``method path`` — or ``None`` when it may.

    Only the routes above are reachable with an app token; each needs one of its scopes.
    """
    granted_list = list(granted or ())
    method = method.upper()
    if method == "HEAD":
        method = "GET"
    for rule in _APP_ROUTE_RULES:
        if rule.method != method:
            continue
        match = rule.pattern.match(path)
        if match is None:
            continue
        if rule.match == "none":
            return None
        params = match.groupdict()
        for scope in rule.scopes:
            if rule.match == "plain" and has_scope(granted_list, scope):
                return None
            if rule.match == "any" and has_scope(granted_list, scope, any_variant=True):
                return None
            if rule.match == "conversation" and has_scope(
                granted_list, scope, conversation_id=params.get("conversation_id")
            ):
                return None
            if rule.match == "task" and has_scope(granted_list, scope, task_id=params.get("task_id")):
                return None
        needed = " or ".join(f"'{scope}'" for scope in rule.scopes)
        return f"this app token lacks the {needed} scope for {method} {path}"
    return f"{method} {path} is not available to app tokens"

"""Device sign-in: connect a CLI, coding agent or other client to an automailic server it can't
reach through a browser, in the style of OAuth 2.0 Device Authorization (RFC 8628).

1. The client calls ``POST /api/auth/device/start`` (no session yet). It gets a ``device_code``
   that only it knows, and a short ``user_code`` to show a person.
2. A person who is signed in to automailic opens ``/device``, **types** the user code (it is never
   a clickable link, so nobody can be tricked into approving someone else's device), checks the
   client's name and kind, and picks the scopes it gets.
3. The client polls ``POST /api/auth/device/token``. Once approved, that call registers an app
   for the approver, mints its token and returns it. That is the only time the token exists in
   plaintext: it is never stored, so an approved-but-uncollected request holds no secret.

Where things live:

* Pending requests sit in the config store under a reserved pseudo-tenant
  (:data:`DEVICE_TENANT`), because nobody knows the tenant until a person approves. They are
  keyed by the SHA-256 of the device code and of the user code, and expire after
  :data:`REQUEST_TTL`. Before approval they hold only what the client said about itself.
* The token belongs to whoever approved: their tenant, their user, their mailboxes, and at most
  the scopes they ticked. App scopes are still checked against the owner's live roles when used.

Client-agnostic on purpose: ``client_kind`` is a free label (``cli``, ``claude_code``, ``mobile``…)
shown to the approver. HTTP-free: the routes live in ``api/routes/device_auth.py``.
"""

from __future__ import annotations

import hashlib
import html
import secrets
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any

from automailic.bridge.scopes import (
    ADMIN_CONSOLE_SCOPES,
    ALL_SCOPES,
    DEFAULT_SCOPES,
    SCOPE_APPROVALS_DECIDE,
    SCOPE_DESCRIPTIONS,
    normalize_scopes,
)
from automailic.domain import utc_now

#: Reserved config-store tenant for requests nobody has approved yet. Not a real workspace.
DEVICE_TENANT = "__device_auth__"
REQUEST_TTL = timedelta(minutes=10)
POLL_INTERVAL_S = 5
#: Each too-fast poll pushes the client's interval up by this much (RFC 8628 §3.5).
SLOW_DOWN_STEP_S = 5
MAX_PENDING = 500

_CODE_KEY = "device.code."
_USER_KEY = "device.user."
#: No vowels (no accidental words) and no look-alikes (0/O, 1/I/L).
_USER_CODE_ALPHABET = "BCDFGHJKMNPQRSTVWXZ"
_USER_CODE_LENGTH = 8
MAX_CLIENT_NAME = 80
MAX_CLIENT_KIND = 32

STATUS_PENDING = "pending"
STATUS_APPROVED = "approved"
STATUS_DENIED = "denied"


def _digest(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


def normalize_user_code(raw: str | None) -> str:
    """``"bcdf-ghjk"`` / ``"BCDF GHJK"`` → ``"BCDFGHJK"``; anything outside the alphabet dropped."""
    return "".join(ch for ch in str(raw or "").upper() if ch in _USER_CODE_ALPHABET)[:_USER_CODE_LENGTH]


def display_user_code(code: str) -> str:
    return f"{code[:4]}-{code[4:]}" if len(code) == _USER_CODE_LENGTH else code


def _clean(value: Any, limit: int) -> str:
    return " ".join(str(value or "").split())[:limit]


def _expired(record: dict[str, Any], now: datetime) -> bool:
    try:
        return datetime.fromisoformat(str(record["expires_at"])) <= now
    except (KeyError, ValueError):
        return True


def requestable_scopes(requested: list[str] | None) -> list[str]:
    """The scopes a client may ask for: plain (unqualified) known scopes; default when none."""
    if not requested:
        return list(DEFAULT_SCOPES)
    plain = [scope for scope in requested if "@" not in str(scope)]
    return normalize_scopes(plain) or list(DEFAULT_SCOPES)


@dataclass(slots=True)
class StartedRequest:
    device_code: str
    user_code: str
    expires_in: int
    interval: int


class DeviceAuthError(Exception):
    """A device request can't proceed; ``code`` is an RFC 8628 error string."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message


class DeviceAuthStore:
    """Pending device requests in the config store (works on SQLite and Postgres, any replica)."""

    def __init__(self, persistence: Any) -> None:
        self._persistence = persistence

    async def _get(self, key: str) -> dict[str, Any] | None:
        try:
            record = await self._persistence.get_config(DEVICE_TENANT, key)
        except Exception:  # noqa: BLE001 - a missing row is "unknown", whatever the driver raises
            return None
        return record if isinstance(record, dict) else None

    async def _drop(self, record: dict[str, Any]) -> bool:
        removed = await self._persistence.delete_config(DEVICE_TENANT, _CODE_KEY + record["device_hash"])
        await self._persistence.delete_config(DEVICE_TENANT, _USER_KEY + record["user_code"])
        return bool(removed)

    async def prune(self, now: datetime | None = None) -> int:
        """Remove expired requests; returns how many are still live."""
        now = now or utc_now()
        live = 0
        for key in await self._persistence.list_config_keys(DEVICE_TENANT, prefix=_CODE_KEY):
            record = await self._get(key)
            if record is None or _expired(record, now):
                await self._persistence.delete_config(DEVICE_TENANT, key)
                if record is not None and record.get("user_code"):
                    await self._persistence.delete_config(DEVICE_TENANT, _USER_KEY + record["user_code"])
            else:
                live += 1
        return live

    async def start(
        self,
        *,
        client_name: str,
        client_kind: str,
        scopes: list[str] | None,
        requester_ip: str | None,
        now: datetime | None = None,
    ) -> StartedRequest:
        now = now or utc_now()
        name = _clean(client_name, MAX_CLIENT_NAME)
        kind = _clean(client_kind, MAX_CLIENT_KIND).lower() or "cli"
        if not name:
            raise DeviceAuthError("invalid_request", "client_name is required")
        try:
            requested = requestable_scopes(scopes)
        except ValueError as exc:
            raise DeviceAuthError("invalid_scope", str(exc)) from exc
        if await self.prune(now) >= MAX_PENDING:
            raise DeviceAuthError("slow_down", "too many sign-in requests are waiting; try again in a few minutes")
        device_code = secrets.token_urlsafe(32)
        for _attempt in range(8):
            user_code = "".join(secrets.choice(_USER_CODE_ALPHABET) for _ in range(_USER_CODE_LENGTH))
            if await self._get(_USER_KEY + user_code) is None:
                break
        else:  # pragma: no cover - 19^8 codes against at most MAX_PENDING live ones
            raise DeviceAuthError("slow_down", "could not allocate a code; try again")
        expires_at = now + REQUEST_TTL
        record = {
            "device_hash": _digest(device_code),
            "user_code": user_code,
            "client_name": name,
            "client_kind": kind,
            "requested_scopes": requested,
            "requester_ip": _clean(requester_ip, 64) or None,
            "status": STATUS_PENDING,
            "interval": POLL_INTERVAL_S,
            "created_at": now.isoformat(),
            "expires_at": expires_at.isoformat(),
            "last_poll_at": None,
        }
        await self._persistence.set_config(DEVICE_TENANT, _CODE_KEY + record["device_hash"], record)
        await self._persistence.set_config(DEVICE_TENANT, _USER_KEY + user_code, {"device_hash": record["device_hash"]})
        return StartedRequest(device_code, user_code, int(REQUEST_TTL.total_seconds()), POLL_INTERVAL_S)

    async def find_by_user_code(self, raw_code: str, *, now: datetime | None = None) -> dict[str, Any] | None:
        """The live, still-pending request behind a typed user code, or ``None``."""
        code = normalize_user_code(raw_code)
        if len(code) != _USER_CODE_LENGTH:
            return None
        pointer = await self._get(_USER_KEY + code)
        if pointer is None:
            return None
        record = await self._get(_CODE_KEY + str(pointer.get("device_hash")))
        if record is None or _expired(record, now or utc_now()):
            return None
        return record if record.get("status") == STATUS_PENDING else None

    async def decide(
        self,
        raw_code: str,
        *,
        approve: bool,
        tenant_id: str | None = None,
        user_id: str | None = None,
        scopes: list[str] | None = None,
        now: datetime | None = None,
    ) -> dict[str, Any] | None:
        """Approve (for ``tenant_id``/``user_id`` with ``scopes``) or deny a pending request.
        Returns the updated record, or ``None`` when the code is unknown, expired or decided."""
        now = now or utc_now()
        record = await self.find_by_user_code(raw_code, now=now)
        if record is None:
            return None
        if approve:
            if not tenant_id or not user_id:
                raise ValueError("an approval needs the approver's tenant and user")
            granted = normalize_scopes([scope for scope in (scopes or []) if "@" not in scope])
            if not granted:
                raise ValueError("pick at least one scope")
            record.update(
                status=STATUS_APPROVED,
                tenant_id=tenant_id,
                user_id=user_id,
                granted_scopes=granted,
                decided_at=now.isoformat(),
            )
        else:
            record.update(status=STATUS_DENIED, decided_at=now.isoformat())
        await self._persistence.set_config(DEVICE_TENANT, _CODE_KEY + record["device_hash"], record)
        # The user code is spent either way: it can't be approved twice or re-typed.
        await self._persistence.delete_config(DEVICE_TENANT, _USER_KEY + record["user_code"])
        return record

    async def poll(self, device_code: str, *, now: datetime | None = None) -> dict[str, Any]:
        """The approved request, removed so it can be redeemed only once. Raises
        :class:`DeviceAuthError` (``authorization_pending``, ``slow_down``, ``access_denied``,
        ``expired_token``) otherwise."""
        now = now or utc_now()
        if not device_code or len(device_code) > 128:
            raise DeviceAuthError("invalid_grant", "unknown device code")
        record = await self._get(_CODE_KEY + _digest(device_code))
        if record is None:
            raise DeviceAuthError("expired_token", "this sign-in request is unknown or has expired; start again")
        if _expired(record, now):
            await self._drop(record)
            raise DeviceAuthError("expired_token", "this sign-in request has expired; start again")
        status = record.get("status")
        if status == STATUS_DENIED:
            await self._drop(record)
            raise DeviceAuthError("access_denied", "the request was denied in automailic")
        if status == STATUS_APPROVED:
            # Delete-then-mint: of two racing polls only the one that removed the row proceeds.
            if not await self._drop(record):
                raise DeviceAuthError("expired_token", "this sign-in request was already redeemed")
            return record
        last = record.get("last_poll_at")
        interval = int(record.get("interval") or POLL_INTERVAL_S)
        record["last_poll_at"] = now.isoformat()
        too_fast = False
        if last:
            try:
                too_fast = (now - datetime.fromisoformat(str(last))).total_seconds() < interval
            except ValueError:
                too_fast = False
        if too_fast:
            record["interval"] = interval + SLOW_DOWN_STEP_S
        await self._persistence.set_config(DEVICE_TENANT, _CODE_KEY + record["device_hash"], record)
        if too_fast:
            raise DeviceAuthError("slow_down", f"poll no more than every {record['interval']} seconds")
        raise DeviceAuthError("authorization_pending", "waiting for someone to approve the request in automailic")


# ---------------------------------------------------------------------------------------------
# Pages (served at /device; phone-width first)
# ---------------------------------------------------------------------------------------------

#: Never cached, never framed, nothing loaded. Forms post only to ourselves. The referrer policy is
#: ``same-origin``, not ``no-referrer``: under ``no-referrer`` browsers send ``Origin: null`` on the
#: form posts, which the host guard (rightly) refuses as cross-site. These URLs hold no secrets.
PAGE_HEADERS = {
    "Cache-Control": "no-store",
    "Referrer-Policy": "same-origin",
    "X-Content-Type-Options": "nosniff",
    "Content-Security-Policy": (
        "default-src 'none'; style-src 'unsafe-inline'; form-action 'self'; frame-ancestors 'none'; base-uri 'none'"
    ),
}

_STYLE = (
    "*{box-sizing:border-box}body{font:16px/1.5 system-ui,sans-serif;margin:0;background:#f6f7f9;color:#1d2433}"
    "main{max-width:32rem;margin:0 auto;padding:1.25rem}"
    ".card{background:#fff;border-radius:12px;padding:1.25rem;box-shadow:0 1px 3px rgba(0,0,0,.12);margin-top:6vh}"
    "h1{font-size:1.25rem;margin:0 0 .5rem}p{margin:.5rem 0}"
    "label{display:block;font-weight:600;margin:1rem 0 .25rem}"
    "input[type=text]{width:100%;padding:.7rem;font:600 1.4rem/1.2 ui-monospace,monospace;letter-spacing:.12em;"
    "text-transform:uppercase;text-align:center;border:1px solid #c5cbd6;border-radius:8px}"
    ".scope{display:flex;gap:.6rem;align-items:flex-start;padding:.6rem 0;margin:0;font-weight:400;"
    "border-top:1px solid #e6e9ef}"
    ".scope input{margin-top:.3rem;width:1.15rem;height:1.15rem;flex:none}.scope b{display:block}"
    ".scope span{color:#5a6475;font-size:.9rem}"
    ".who{background:#f0f3f8;border-radius:8px;padding:.75rem;margin:.75rem 0;word-break:break-word}"
    ".actions{display:flex;gap:.75rem;flex-wrap:wrap;margin-top:1.25rem}"
    "button{flex:1 1 8rem;min-height:2.75rem;padding:.6rem 1.2rem;font:inherit;font-weight:600;border:0;"
    "border-radius:8px;background:#1f5eff;color:#fff}button.secondary{background:#e6e9ef;color:#1d2433}"
    ".note{color:#5a6475;font-size:.9rem}.warn{color:#9a3412}"
    "@media (prefers-color-scheme:dark){body{background:#111418;color:#e6e9ef}.card{background:#1b2027}"
    "input[type=text]{background:#111418;color:#e6e9ef;border-color:#3a4250}.who{background:#232a33}"
    ".scope{border-color:#2c333d}.scope span,.note{color:#9aa4b5}button.secondary{background:#2c333d;color:#e6e9ef}"
    ".warn{color:#fdba74}}"
)


def _page(title: str, body: str) -> str:
    return (
        "<!doctype html><html lang='en'><head><meta charset='utf-8'>"
        "<meta name='viewport' content='width=device-width,initial-scale=1'>"
        f"<meta name='referrer' content='same-origin'><title>{html.escape(title)}</title>"
        f"<style>{_STYLE}</style></head><body><main><div class='card'>{body}</div></main></body></html>"
    )


def _csrf_field(csrf: str) -> str:
    return f"<input type='hidden' name='csrf' value='{html.escape(csrf)}'>"


def code_page(csrf: str, *, error: str | None = None) -> str:
    problem = f"<p class='warn' role='alert'>{html.escape(error)}</p>" if error else ""
    return _page(
        "Connect a device to automailic",
        "<h1>Connect a device to automailic</h1>"
        "<p class='note'>Type the code the device or app is showing you. Only do this for a device you "
        "started yourself: approving gives it access to your automailic.</p>"
        f"{problem}<form method='post' action='/device'>{_csrf_field(csrf)}"
        "<label for='code'>Code</label>"
        "<input id='code' name='user_code' type='text' inputmode='text' autocomplete='one-time-code' "
        "autocapitalize='characters' spellcheck='false' maxlength='12' placeholder='XXXX-XXXX' required autofocus>"
        "<div class='actions'><button type='submit'>Continue</button></div></form>",
    )


def _scope_label(scope: str) -> str:
    return SCOPE_DESCRIPTIONS.get(scope, scope)


def _ago(created_at: Any, now: datetime) -> str:
    try:
        seconds = max(0, int((now - datetime.fromisoformat(str(created_at))).total_seconds()))
    except (TypeError, ValueError):
        return ""
    if seconds < 60:
        return " just now"
    minutes = seconds // 60
    return f" {minutes} minute{'s' if minutes != 1 else ''} ago"


def confirm_page(csrf: str, record: dict[str, Any], *, approver: str, now: datetime | None = None) -> str:
    requested = set(record.get("requested_scopes") or DEFAULT_SCOPES)
    rows = []
    for scope in ALL_SCOPES:
        checked = " checked" if scope in requested and scope != SCOPE_APPROVALS_DECIDE else ""
        extra = ""
        if scope in ADMIN_CONSOLE_SCOPES or scope == SCOPE_APPROVALS_DECIDE:
            extra = " (off unless you need it)"
        rows.append(
            f"<label class='scope'><input type='checkbox' name='scope' value='{html.escape(scope)}'{checked}>"
            f"<div><b>{html.escape(scope)}{extra}</b><span>{html.escape(_scope_label(scope))}</span></div></label>"
        )
    asked = ", ".join(sorted(requested)) or "the defaults"
    origin = f" from {html.escape(record['requester_ip'])}" if record.get("requester_ip") else ""
    when = _ago(record.get("created_at"), now or utc_now())
    return _page(
        "Approve this device?",
        "<h1>Approve this device?</h1>"
        f"<div class='who'><b>{html.escape(record.get('client_name') or 'Unnamed client')}</b><br>"
        f"<span class='note'>Kind: {html.escape(record.get('client_kind') or 'unknown')} · requested{origin}{when}</span></div>"
        "<p class='warn'>Only approve if you started this sign-in yourself, just now. If someone sent you "
        "this code, deny it.</p>"
        f"<p>It will act as <b>{html.escape(approver)}</b>, with only the access you tick below. "
        "Sending mail and changing settings always stay with you in automailic.</p>"
        f"<p class='note'>It asked for: {html.escape(asked)}.</p>"
        f"<form method='post' action='/device/decide'>{_csrf_field(csrf)}"
        f"<input type='hidden' name='user_code' value='{html.escape(record['user_code'])}'>"
        f"{''.join(rows)}"
        "<div class='actions'><button type='submit' name='decision' value='approve'>Approve</button>"
        "<button type='submit' name='decision' value='deny' class='secondary'>Deny</button></div></form>",
    )


def message_page(title: str, text: str) -> str:
    return _page(title, f"<h1>{html.escape(title)}</h1><p>{html.escape(text)}</p>")

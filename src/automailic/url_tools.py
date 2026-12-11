"""``web.call_url`` — a small, guarded primitive for invoking a URL.

The agent finds links itself (in headers / the email body) and decides what to do with them;
this tool just *calls* one. Built first for one-click unsubscribe, but deliberately generic: a
GET, or the RFC 8058 one-click POST. It is SSRF-guarded (refuses private/loopback hosts, same
rule as the remote-image fetch) and side-effecting, so it rides the normal approval gate — an
outbound request the operator can see before it fires.
"""

from __future__ import annotations

import logging
import urllib.parse
from typing import Any, Literal

from automailic.tool_framework import (
    SKILL_GATED_TAG,
    ToolCategory,
    ToolDefinition,
    ToolExecutionContext,
    ToolRegistry,
    ToolSource,
)
from automailic.tool_schema import ToolInput

logger = logging.getLogger(__name__)

_MAX_REDIRECTS = 5
_MAX_SNIPPET = 600


class CallUrlInput(ToolInput):
    url: str
    # "get" for a normal click-through; "post_one_click" for an RFC 8058 List-Unsubscribe
    # one-click endpoint (POSTs `List-Unsubscribe=One-Click`).
    method: Literal["get", "post_one_click"] = "get"


async def call_url(args: dict[str, Any], context: ToolExecutionContext) -> dict[str, Any]:
    url = str(args.get("url") or "").strip()
    method = str(args.get("method") or "get")
    if not url:
        return {"ok": False, "error": "url is required"}
    # SSRF guard: http(s) only, no embedded credentials, and the host must RESOLVE only to
    # public addresses (a name pointing at 127.0.0.1 / 169.254.169.254 / 10.x is refused,
    # as are numeric forms like 2130706433). Redirects are followed by hand so every hop is
    # re-checked, and the address actually connected to is verified after each request.
    from automailic.net_guard import UnsafeUrlError, _check_connected_peer, check_fetch_url_resolved  # noqa: PLC0415

    try:
        await check_fetch_url_resolved(url)
    except UnsafeUrlError as exc:
        return {"ok": False, "url": url, "error": f"refused: target is not a public http(s) URL ({exc})"}
    try:
        import httpx
    except ImportError:  # pragma: no cover - httpx is a runtime dependency
        return {"ok": False, "url": url, "error": "HTTP client unavailable"}
    try:
        current = url
        async with httpx.AsyncClient(timeout=10.0, follow_redirects=False) as client:
            for _hop in range(_MAX_REDIRECTS + 1):
                host, port, _allow = await check_fetch_url_resolved(current)
                if method == "post_one_click" and current == url:
                    response = await client.post(
                        current,
                        content=b"List-Unsubscribe=One-Click",
                        headers={"Content-Type": "application/x-www-form-urlencoded"},
                    )
                else:
                    response = await client.get(current)
                _check_connected_peer(response, host, port, frozenset())
                location = response.headers.get("location")
                if response.is_redirect and location:
                    current = urllib.parse.urljoin(current, location)
                    continue
                break
            else:
                return {"ok": False, "url": url, "method": method, "error": "too many redirects"}
        snippet = (response.text or "")[:_MAX_SNIPPET]
        return {
            "ok": response.status_code < 400,
            "url": url,
            "method": method,
            "status_code": response.status_code,
            "final_url": str(response.url),
            "snippet": snippet,
        }
    except UnsafeUrlError as exc:
        return {"ok": False, "url": url, "method": method, "error": f"refused: {exc}"}
    except Exception as exc:  # network failure, invalid URL, TLS error, etc.
        return {"ok": False, "url": url, "method": method, "error": f"request error: {exc}"}


async def register_builtin_url_tools(
    tool_registry: ToolRegistry,
    tenant_id: str,
    *,
    persist: bool = False,
) -> list[ToolDefinition]:
    definition = ToolDefinition(
        id="builtin_web_call_url",
        tenant_id=tenant_id,
        name="web.call_url",
        description=(
            "Call a URL you've found (e.g. an unsubscribe link). `method`='get' for a normal "
            "click-through; 'post_one_click' for an RFC 8058 List-Unsubscribe one-click endpoint. "
            "Public http(s) only — private/loopback hosts are refused (a malicious-link tell). "
            "Returns status_code + a short response snippet. This performs a real outbound "
            "request, so it needs approval. Don't call links from senders you suspect are "
            "spam/phishing — that confirms a live address; block the sender instead."
        ),
        source=ToolSource.BUILTIN,
        category=ToolCategory.AUTOMATION,
        side_effects=True,
        requires_approval=True,
        tags=[SKILL_GATED_TAG],
    )
    registered = await tool_registry.register_tool(
        definition,
        executor=call_url,
        input_model=CallUrlInput,
        persist=persist,
    )
    return [registered]

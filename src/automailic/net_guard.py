"""SSRF guards for outbound HTTP to URLs that arrive in untrusted mail.

Shared by the unsubscribe HTTP path (``email_tools``) and the opt-in remote
inline-image fetch (``conversation_manager``). The rule is the same everywhere:
never let attacker-supplied mail drive a request to a private/loopback/link-local
host (cloud metadata endpoints, internal services, etc.).
"""

from __future__ import annotations

import asyncio
import ipaddress
import re
import socket
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from urllib.parse import urljoin, urlparse, urlsplit


def _ip_blocked(ip: ipaddress.IPv4Address | ipaddress.IPv6Address) -> bool:
    return (
        ip.is_private
        or ip.is_loopback
        or ip.is_link_local
        or ip.is_reserved
        or ip.is_unspecified
        or ip.is_multicast
    )


def is_private_host(host: str) -> bool:
    """True when *host* is a literal private/loopback address or ``localhost``.

    String-only check (no DNS) — matches the original unsubscribe guard. Use
    :func:`is_safe_remote_url` when the host may be a DNS name resolving to a
    private address.
    """
    normalized = host.strip("[]").lower()
    if normalized == "localhost" or normalized.endswith(".localhost"):
        return True
    try:
        ip = ipaddress.ip_address(normalized)
    except ValueError:
        return False
    return _ip_blocked(ip)


def is_safe_remote_url(url: str) -> bool:
    """True when *url* is an ``http(s)`` URL whose host resolves only to public IPs.

    Resolves the hostname and rejects if ANY resolved address is private — this
    defeats a public DNS name that points at an internal address (DNS rebinding).
    Callers should also disable redirect-following so a 302 can't escape the check.
    """
    parsed = urlparse(url)
    if parsed.scheme not in ("http", "https"):
        return False
    host = parsed.hostname
    if not host or is_private_host(host):
        return False
    port = parsed.port or (443 if parsed.scheme == "https" else 80)
    try:
        infos = socket.getaddrinfo(host, port, proto=socket.IPPROTO_TCP)
    except socket.gaierror:
        return False
    if not infos:
        return False
    for info in infos:
        address = info[4][0]
        try:
            ip = ipaddress.ip_address(address.split("%", 1)[0])
        except ValueError:
            return False
        if _ip_blocked(ip):
            return False
    return True


async def fetch_remote_image_bytes(
    url: str, *, max_bytes: int = 5_000_000, timeout: float = 10.0
) -> tuple[bytes, str] | None:
    """SSRF-guarded, bounded fetch of a remote image. Returns ``(bytes, content_type)``
    or ``None`` on any failure / non-image / oversize response.

    Redirects are disabled so a 302 can't escape the host check. Shared by the opt-in
    remote-image proxy (``api/app.py``) so the browser never connects to the sender's
    host directly — the same-origin proxy fetches the bytes server-side.
    """
    if not is_safe_remote_url(url):
        return None
    try:
        import httpx
    except ImportError:  # pragma: no cover - httpx is a runtime dependency
        return None
    try:
        async with httpx.AsyncClient(timeout=timeout, follow_redirects=False) as client:
            response = await client.get(url)
            response.raise_for_status()
            content_type = response.headers.get("content-type", "")
            if not content_type.lower().startswith("image/"):
                return None
            data = response.content
            if len(data) > max_bytes:
                return None
            return data, content_type.split(";", 1)[0].strip()
    except Exception:  # noqa: BLE001
        return None


# --- guarded download (file.fetch) ----------------------------------------------------
#
# ``guarded_download`` is the SSRF-safe GET behind the ``file.fetch`` tool: http(s) only, no
# userinfo, every host (the first URL and each redirect hop, max 5) must resolve only to
# public addresses unless its ``host:port`` is explicitly allowlisted (tenant config
# ``file.fetch.allowed_private_hosts`` — tests and the local demo hub), the connected peer is
# re-checked after connect (defeats DNS rebinding between our lookup and the socket), the
# body is streamed and aborted past ``max_bytes``, and the whole fetch has one deadline.
# No proxy / .netrc / env credentials are used (``trust_env=False``).

FETCH_MAX_BYTES = 25 * 1024 * 1024
FETCH_TIMEOUT_S = 30.0
FETCH_MAX_REDIRECTS = 5
FETCH_USER_AGENT = "automailic-file-fetch/1.0"
_REDIRECT_STATUSES = frozenset({301, 302, 303, 307, 308})
# NAT64 well-known prefix: 64:ff9b::/96 embeds an IPv4 address in the low 32 bits.
_NAT64_PREFIX = ipaddress.ip_network("64:ff9b::/96")


class UnsafeUrlError(ValueError):
    """The URL (or a redirect hop) is not an allowed public http(s) target."""


class DownloadError(RuntimeError):
    """The download failed: an HTTP error status, a transport error, or the deadline."""


class DownloadTooLargeError(DownloadError):
    """The response body is larger than the allowed maximum (nothing is kept)."""


def fetch_ip_blocked(ip: ipaddress.IPv4Address | ipaddress.IPv6Address) -> bool:
    """Stricter than :func:`_ip_blocked`: anything not globally routable is refused, and an
    IPv6 address that embeds an IPv4 one (mapped, 6to4, Teredo, NAT64) is judged by it."""
    if _ip_blocked(ip) or not ip.is_global:
        return True
    if isinstance(ip, ipaddress.IPv6Address):
        embedded: list[ipaddress.IPv4Address] = []
        if ip.ipv4_mapped is not None:
            embedded.append(ip.ipv4_mapped)
        if ip.sixtofour is not None:
            embedded.append(ip.sixtofour)
        if ip.teredo is not None:
            embedded.extend(ip.teredo)
        if ip in _NAT64_PREFIX:
            embedded.append(ipaddress.IPv4Address(int(ip) & 0xFFFFFFFF))
        return any(_ip_blocked(v4) or not v4.is_global for v4 in embedded)
    return False


def parse_host_port_allowlist(entries: object) -> frozenset[str]:
    """Normalise an allowlist config value (a list, or a comma/space separated string) of
    ``host[:port]`` entries — ``127.0.0.1:8765``, ``[::1]:8765``, ``localhost:*``, ``host`` —
    to lower-cased ``host:port`` / ``host:*`` keys (a bare host means any port)."""
    if isinstance(entries, str):
        raw = [part for part in re.split(r"[\s,]+", entries) if part]
    elif isinstance(entries, (list, tuple, set, frozenset)):
        raw = [str(part).strip() for part in entries if str(part).strip()]
    else:
        return frozenset()
    keys: set[str] = set()
    for entry in raw:
        entry = entry.strip().lower()
        if "://" in entry:  # tolerate a pasted URL: keep its authority
            entry = urlsplit(entry).netloc.rsplit("@", 1)[-1]
        if entry.startswith("["):
            host, _, rest = entry[1:].partition("]")
            port = rest[1:] if rest.startswith(":") else "*"
        elif entry.count(":") == 1:
            host, port = entry.split(":", 1)
        else:  # a bare host, or a bare IPv6 literal
            host, port = entry, "*"
        host = host.strip()
        port = port.strip() or "*"
        if host and (port == "*" or port.isdigit()):
            keys.add(f"{host}:{int(port) if port != '*' else '*'}")
    return frozenset(keys)


def _effective_port(parts) -> int:
    try:
        port = parts.port
    except ValueError as exc:
        raise UnsafeUrlError(f"invalid port in URL: {exc}") from exc
    return port if port is not None else (443 if parts.scheme.lower() == "https" else 80)


def host_port_allowlisted(host: str, port: int, allowlist: frozenset[str]) -> bool:
    host = host.strip("[]").lower()
    return f"{host}:{port}" in allowlist or f"{host}:*" in allowlist


def check_fetch_url(url: str, *, allowed_private_hosts: frozenset[str] = frozenset()) -> tuple[str, int, bool]:
    """Static checks (no DNS): http(s), no userinfo, a host, a valid port, and — unless the
    ``host:port`` is allowlisted — not ``localhost`` nor a private/reserved IP literal.

    Returns ``(host, port, allowlisted)``; raises :class:`UnsafeUrlError`.
    """
    if not isinstance(url, str) or not url.strip():
        raise UnsafeUrlError("a URL is required")
    if any(ch.isspace() or ord(ch) < 0x20 or ord(ch) == 0x7F for ch in url.strip()):
        raise UnsafeUrlError("the URL contains whitespace or control characters")
    parts = urlsplit(url.strip())
    if parts.scheme.lower() not in ("http", "https"):
        raise UnsafeUrlError(f"only http(s) URLs can be fetched (got {parts.scheme or 'no'} scheme)")
    if "@" in parts.netloc or parts.username is not None or parts.password is not None:
        raise UnsafeUrlError("URLs with embedded credentials (user:pass@host) are refused")
    host = (parts.hostname or "").strip().lower()
    if not host:
        raise UnsafeUrlError("the URL has no host")
    port = _effective_port(parts)
    if host_port_allowlisted(host, port, allowed_private_hosts):
        return host, port, True
    if is_private_host(host):
        raise UnsafeUrlError(f"refused: {host} is a private/loopback address")
    try:
        literal = ipaddress.ip_address(host.strip("[]").split("%", 1)[0])
    except ValueError:
        literal = None
    if literal is not None and fetch_ip_blocked(literal):
        raise UnsafeUrlError(f"refused: {host} is not a public address")
    return host, port, False


async def check_fetch_url_resolved(url: str, *, allowed_private_hosts: frozenset[str] = frozenset()) -> tuple[str, int, bool]:
    """:func:`check_fetch_url` plus DNS: every address the host resolves to must be public
    (an allowlisted ``host:port`` skips this)."""
    host, port, allowlisted = check_fetch_url(url, allowed_private_hosts=allowed_private_hosts)
    if allowlisted:
        return host, port, True
    try:
        infos = await asyncio.get_running_loop().getaddrinfo(host.strip("[]"), port, proto=socket.IPPROTO_TCP)
    except (socket.gaierror, UnicodeError, OSError) as exc:
        raise UnsafeUrlError(f"cannot resolve {host}: {exc}") from exc
    if not infos:
        raise UnsafeUrlError(f"cannot resolve {host}")
    for info in infos:
        try:
            ip = ipaddress.ip_address(str(info[4][0]).split("%", 1)[0])
        except ValueError as exc:
            raise UnsafeUrlError(f"{host} resolved to an unparseable address") from exc
        if fetch_ip_blocked(ip):
            raise UnsafeUrlError(f"refused: {host} resolves to a private/non-public address ({ip})")
    return host, port, False


def _check_connected_peer(response: object, host: str, port: int, allowed_private_hosts: frozenset[str]) -> None:
    """Re-check the address we actually connected to (DNS may have changed since the lookup)."""
    if host_port_allowlisted(host, port, allowed_private_hosts):
        return
    extensions = getattr(response, "extensions", None) or {}
    stream = extensions.get("network_stream") if isinstance(extensions, dict) else None
    if stream is None:
        return
    try:
        address = stream.get_extra_info("server_addr")
    except Exception:  # noqa: BLE001 - best effort; the pre-connect DNS check already ran
        return
    if not address:
        return
    try:
        ip = ipaddress.ip_address(str(address[0]).split("%", 1)[0])
    except (ValueError, TypeError, IndexError):
        return
    if fetch_ip_blocked(ip):
        raise UnsafeUrlError(f"refused: {host} connected to a non-public address ({ip})")


@dataclass(slots=True)
class FetchedResource:
    """The body and response metadata of a completed :func:`guarded_download`."""

    data: bytes
    content_type: str
    content_disposition: str | None
    source_url: str
    final_url: str
    status_code: int
    redirects: list[str] = field(default_factory=list)


async def guarded_download(
    url: str,
    *,
    allowed_private_hosts: frozenset[str] = frozenset(),
    max_bytes: int = FETCH_MAX_BYTES,
    timeout: float = FETCH_TIMEOUT_S,
    max_redirects: int = FETCH_MAX_REDIRECTS,
    user_agent: str = FETCH_USER_AGENT,
    check_redirect: Callable[[str], Awaitable[None]] | None = None,
) -> FetchedResource:
    """SSRF-guarded, size-capped GET of *url* (see the section comment above).

    ``check_redirect`` (optional) is awaited with each redirect target before it is
    requested and may refuse it by raising :class:`UnsafeUrlError`.

    Raises :class:`UnsafeUrlError` for a refused target (first URL or any redirect hop),
    :class:`DownloadTooLargeError` past ``max_bytes`` and :class:`DownloadError` otherwise.
    """
    import httpx  # noqa: PLC0415 - runtime dependency, imported where used (as above)

    source_url = url.strip() if isinstance(url, str) else url
    current = source_url
    redirects: list[str] = []
    try:
        async with asyncio.timeout(timeout):
            async with httpx.AsyncClient(
                follow_redirects=False,
                trust_env=False,
                timeout=httpx.Timeout(timeout),
                headers={"User-Agent": user_agent, "Accept": "*/*"},
            ) as client:
                for _hop in range(max_redirects + 1):
                    host, port, _ = await check_fetch_url_resolved(current, allowed_private_hosts=allowed_private_hosts)
                    async with client.stream("GET", current) as response:
                        _check_connected_peer(response, host, port, allowed_private_hosts)
                        status = response.status_code
                        if status in _REDIRECT_STATUSES:
                            location = response.headers.get("location")
                            if not location:
                                raise DownloadError(f"HTTP {status} redirect from {host} without a Location header")
                            current = urljoin(current, location.strip())
                            redirects.append(current)
                            if check_redirect is not None:
                                await check_redirect(current)
                            continue
                        if status < 200 or status >= 300 or status in (204, 205):
                            raise DownloadError(f"HTTP {status} from {host}; nothing was downloaded")
                        declared = response.headers.get("content-length")
                        if declared and declared.strip().isdigit() and int(declared) > max_bytes:
                            raise DownloadTooLargeError(
                                f"the file is {int(declared):,} bytes, over the {max_bytes:,}-byte limit; nothing was saved"
                            )
                        chunks: list[bytes] = []
                        total = 0
                        async for chunk in response.aiter_bytes():
                            total += len(chunk)
                            if total > max_bytes:
                                raise DownloadTooLargeError(
                                    f"the download exceeded the {max_bytes:,}-byte limit; nothing was saved"
                                )
                            chunks.append(chunk)
                        return FetchedResource(
                            data=b"".join(chunks),
                            content_type=response.headers.get("content-type", ""),
                            content_disposition=response.headers.get("content-disposition"),
                            source_url=source_url,
                            final_url=str(current),
                            status_code=status,
                            redirects=redirects,
                        )
                raise DownloadError(f"too many redirects (more than {max_redirects}); nothing was downloaded")
    except TimeoutError as exc:
        raise DownloadError(f"the download timed out after {timeout:g} s; nothing was saved") from exc
    except httpx.HTTPError as exc:
        raise DownloadError(f"request failed: {type(exc).__name__}: {exc}") from exc

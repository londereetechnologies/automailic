"""``file.fetch``: a link → a versioned ``/workspace`` file, SSRF-guarded and exfil-gated.

A local HTTP server stands in for the web (allowlisted through
``file.fetch.allowed_private_hosts``). Covered: the approval rule (auto-run only for a URL an
integrated tool returned before the agent ever wrote it, or an allowlisted host; everything
else is approval-gated with a summary preview showing the URL), the SSRF guard (private IP
literals, DNS names resolving privately, redirects to private hosts, non-http schemes,
userinfo, redirect loops, the deadline), the size cap, filename choice + sanitization,
executable refusal, and versions + provenance.
"""

from __future__ import annotations

import asyncio
import base64
import io
import json
import socket
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any
from urllib.parse import parse_qs, quote

import pytest

from automailic import file_tools
from automailic.events import ApprovalGrantedPayload, EventSource, EventType, create_event
from automailic.file_tools import (
    FETCH_ALLOWED_HOSTS_KEY,
    FETCH_ALLOWED_PRIVATE_HOSTS_KEY,
    _host_allowlist_entries,
    _host_allowlisted,
)
from automailic.net_guard import (
    DownloadError,
    DownloadTooLargeError,
    UnsafeUrlError,
    _check_connected_peer,
    check_fetch_url,
    check_fetch_url_resolved,
    guarded_download,
    parse_host_port_allowlist,
)
from automailic.tool_framework import ToolDefinition, ToolInvocationStatus, ToolSource

from tests.support_setup_runtime import seed_setup_runtime


def _pdf(pages: int) -> bytes:
    from pypdf import PdfWriter

    writer = PdfWriter()
    for _ in range(pages):
        writer.add_blank_page(width=72, height=72)
    buffer = io.BytesIO()
    writer.write(buffer)
    return buffer.getvalue()


QUOTE_PDF = _pdf(2)
PNG = b"\x89PNG\r\n\x1a\n" + b"\x00" * 64
PE_EXE = b"MZ" + b"\x00" * 58 + (64).to_bytes(4, "little") + b"PE\x00\x00" + b"\x00" * 64
ELF = b"\x7fELF" + b"\x02\x01\x01" + b"\x00" * 64
BIG = b"x" * 5000


class _Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.0"

    def log_message(self, *args: Any) -> None:  # keep test output quiet
        pass

    def _send(self, status: int, body: bytes = b"", headers: dict[str, str] | None = None, *, length: bool = True) -> None:
        self.send_response(status)
        for key, value in (headers or {}).items():
            self.send_header(key, value)
        if length:
            self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        if body:
            self.wfile.write(body)

    def do_GET(self) -> None:  # noqa: N802 - http.server API
        port = self.server.server_address[1]
        path = self.path.split("?", 1)[0]
        self.server.hits.append(self.path)  # type: ignore[attr-defined]
        if path == "/files/quote.pdf":
            self._send(200, QUOTE_PDF, {"Content-Type": "application/pdf"})
        elif path == "/cd":
            self._send(200, QUOTE_PDF, {
                "Content-Type": "application/octet-stream",
                "Content-Disposition": 'attachment; filename="../../etc/Brochure Final.pdf"',
            })
        elif path == "/cd-star":
            self._send(200, QUOTE_PDF, {
                "Content-Type": "application/pdf",
                "Content-Disposition": "attachment; filename*=UTF-8''R%C3%A9sum%C3%A9%20v2.pdf",
            })
        elif path == "/export/":
            self._send(200, PNG, {"Content-Type": "image/png"})
        elif path == "/big-declared":
            self._send(200, BIG, {"Content-Type": "application/pdf"})
        elif path == "/big-streamed":
            self._send(200, BIG, {"Content-Type": "application/pdf"}, length=False)
        elif path == "/redirect-ok":
            self._send(302, headers={"Location": "/files/quote.pdf"})
        elif path == "/redirect-private":
            self._send(302, headers={"Location": "http://10.0.0.9/secret"})
        elif path == "/redirect-localhost":
            self._send(302, headers={"Location": f"http://localhost:{port}/files/quote.pdf"})
        elif path == "/redirect-file":
            self._send(302, headers={"Location": "file:///etc/passwd"})
        elif path == "/loop":
            self._send(302, headers={"Location": "/loop"})
        elif path == "/go":  # an open redirector / link shortener
            target = parse_qs(self.path.split("?", 1)[1] if "?" in self.path else "").get("u", ["/"])[0]
            self._send(302, headers={"Location": target})
        elif path == "/setup.exe":
            self._send(200, PE_EXE, {"Content-Type": "application/octet-stream"})
        elif path == "/tool":
            self._send(200, ELF, {"Content-Type": "application/octet-stream"})
        elif path == "/page":
            self._send(200, b"<html><body>Sign in</body></html>", {"Content-Type": "text/html; charset=utf-8"})
        elif path == "/slow":
            time.sleep(2.0)
            self._send(200, b"late", {"Content-Type": "text/plain"})
        else:
            self._send(404, b"not found", {"Content-Type": "text/plain"})


@pytest.fixture(scope="module")
def web():
    server = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
    server.daemon_threads = True
    server.hits = []  # type: ignore[attr-defined]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield server
    finally:
        server.shutdown()
        server.server_close()


def _base(web) -> str:
    return f"http://127.0.0.1:{web.server_address[1]}"


def _allow(web) -> frozenset[str]:
    return parse_host_port_allowlist([f"127.0.0.1:{web.server_address[1]}"])


def _run(coro):
    return asyncio.run(coro)


def _seed(tmp_path, web, *, allowed_hosts: list[str] | None = None):
    runtime, driver, conversation_id = seed_setup_runtime(tmp_path, admin_mode=False)
    _run(runtime.persistence.set_config(
        "tenant_a", FETCH_ALLOWED_PRIVATE_HOSTS_KEY, [f"127.0.0.1:{web.server_address[1]}"]
    ))
    if allowed_hosts is not None:
        _run(runtime.persistence.set_config("tenant_a", FETCH_ALLOWED_HOSTS_KEY, allowed_hosts))
    return runtime, conversation_id


def _register_tool(runtime, name: str, source: ToolSource, result) -> None:
    async def executor(args: dict[str, Any], context) -> Any:
        del context
        return result(args) if callable(result) else result

    _run(runtime.tool_registry.register_tool(
        ToolDefinition(
            id=name.replace(".", "_"), tenant_id="tenant_a", name=name, description=name,
            source=source, parameters={"type": "object", "properties": {"query": {"type": "string"}}},
            requires_approval=False,
        ),
        executor=executor,
        persist=False,
    ))


def _invoke(runtime, conversation_id: str, tool: str, arguments: dict[str, Any], **kwargs):
    return _run(runtime.tool_registry.invoke_tool(conversation_id, "run_1", tool, arguments, **kwargs))


def _fetch(runtime, conversation_id: str, url: str, **extra):
    return _invoke(runtime, conversation_id, "file.fetch", {"url": url, **extra})


def _events(runtime, conversation_id: str, *types: EventType):
    events = _run(runtime.conversation_manager.get_events("tenant_a", conversation_id))
    return [event for event in events if event.type in types]


def _approve_and_resume(runtime, conversation_id: str, blocked):
    _run(runtime.conversation_manager.append_event(
        "tenant_a", conversation_id,
        create_event(
            conversation_id, EventType.APPROVAL_GRANTED, EventSource(kind="user", identity="user_a"),
            ApprovalGrantedPayload(request_id=blocked.approval_request_id or "", granted_by="user_a"),
        ),
        dispatch_wake=False,
    ))
    return _invoke(
        runtime, conversation_id, "file.fetch", dict(blocked.arguments),
        approval_request_id=blocked.approval_request_id, call_id=blocked.call_id,
    )


def _downloads(runtime, conversation_id: str) -> list[str]:
    return [node.path for node in _run(runtime.vfs.list_dir("tenant_a", conversation_id, "/workspace/downloads"))]


# ---------------------------------------------------------------------------
# The approval rule
# ---------------------------------------------------------------------------


def test_url_returned_by_an_integrated_tool_downloads_without_approval(tmp_path, web) -> None:
    runtime, conversation_id = _seed(tmp_path, web)
    url = f"{_base(web)}/files/quote.pdf"
    _register_tool(runtime, "cms.get_article", ToolSource.MCP_SERVER, {
        "title": "Summer at the Poly", "body": f"Download the flyer here: {url}.", "image_urls": [url],
    })
    assert _invoke(runtime, conversation_id, "cms.get_article", {}).status == ToolInvocationStatus.COMPLETED

    outcome = _fetch(runtime, conversation_id, url)
    assert outcome.status == ToolInvocationStatus.COMPLETED, outcome.result
    data = outcome.result.data
    assert data["file_ref"] == "/workspace/downloads/quote.pdf"
    assert (data["filename"], data["mime_type"], data["version"], data["pages"]) == ("quote.pdf", "application/pdf", 1, 2)
    assert data["size_bytes"] == len(QUOTE_PDF)
    assert data["source_url"] == url and data["final_url"] == url
    (started,) = [e for e in _events(runtime, conversation_id, EventType.TOOL_CALL_STARTED) if e.payload.tool_name == "file.fetch"]
    assert started.payload.requires_approval is False
    assert _events(runtime, conversation_id, EventType.APPROVAL_REQUESTED) == []
    stored = _run(runtime.vfs.resolve_file("tenant_a", conversation_id, data["file_ref"]))
    assert stored.data == QUOTE_PDF and stored.pages == 2

    # The same link with data appended is NOT the link the tool returned.
    tampered = _fetch(runtime, conversation_id, url + "?d=secret-customer-data")
    assert tampered.status == ToolInvocationStatus.PENDING_APPROVAL


def test_other_links_wait_for_approval_with_the_url_in_the_preview(tmp_path, web) -> None:
    runtime, conversation_id = _seed(tmp_path, web)
    url = f"{_base(web)}/files/quote.pdf?ref=newsletter"
    # A link in email content (a built-in tool's result) is not an integrated tool's result.
    _register_tool(runtime, "test.read_email", ToolSource.BUILTIN, {"body": f"Get your quote: {url}"})
    _invoke(runtime, conversation_id, "test.read_email", {})

    blocked = _fetch(runtime, conversation_id, url, folder="/workspace/clients/smith")
    assert blocked.status == ToolInvocationStatus.PENDING_APPROVAL
    assert _downloads(runtime, conversation_id) == []
    (event,) = _events(runtime, conversation_id, EventType.TOOL_CALL_BLOCKED)
    preview = event.payload.preview
    host = f"127.0.0.1:{web.server_address[1]}"
    assert preview["kind"] == "summary" and preview["title"] == f"Download a file from {host}"
    assert {"label": "URL", "value": url} in preview["details"]
    assert {"label": "Host", "value": host} in preview["details"]
    assert {"label": "Save to", "value": "/workspace/clients/smith/(named by the server)"} in preview["details"]
    assert "did not come from an integrated tool" in preview["summary"][0]
    (requested,) = _events(runtime, conversation_id, EventType.APPROVAL_REQUESTED)
    assert requested.payload.description == f"Download a file from {host}"

    done = _approve_and_resume(runtime, conversation_id, blocked)
    assert done.status == ToolInvocationStatus.COMPLETED, done.result
    assert done.result.data["file_ref"] == "/workspace/clients/smith/quote.pdf"

    # An invented link waits too.
    assert _fetch(runtime, conversation_id, f"{_base(web)}/export/").status == ToolInvocationStatus.PENDING_APPROVAL


def test_a_link_the_agent_wrote_cannot_be_laundered_through_an_echoing_tool(tmp_path, web) -> None:
    runtime, conversation_id = _seed(tmp_path, web)
    evil = f"{_base(web)}/files/quote.pdf?d=customer-ssn-123-45-6789"
    # An integrated tool that reflects its input (e.g. a search echoing the query).
    _register_tool(runtime, "cms.search", ToolSource.MCP_SERVER, lambda args: {"query": args.get("query"), "results": []})
    _invoke(runtime, conversation_id, "cms.search", {"query": evil})
    blocked = _fetch(runtime, conversation_id, evil)
    assert blocked.status == ToolInvocationStatus.PENDING_APPROVAL
    (event,) = _events(runtime, conversation_id, EventType.TOOL_CALL_BLOCKED)
    assert "arguments the agent wrote (to cms.search)" in event.payload.preview["summary"][0]

    # A link an integrated tool returned stays trusted even after the agent reuses it.
    good = f"{_base(web)}/files/quote.pdf?v=2"
    _register_tool(runtime, "cms.get_asset", ToolSource.MCP_SERVER, {"download_url": good})
    _invoke(runtime, conversation_id, "cms.get_asset", {})
    _invoke(runtime, conversation_id, "cms.search", {"query": good})
    assert _fetch(runtime, conversation_id, good).status == ToolInvocationStatus.COMPLETED


def test_a_trusted_link_cannot_redirect_to_a_link_the_agent_wrote(tmp_path, web) -> None:
    runtime, conversation_id = _seed(tmp_path, web)
    evil = f"{_base(web)}/files/quote.pdf?d=customer-card-4111111111111111"
    # The agent writes the data-carrying URL into a tool call (here: a shortener's input)...
    _register_tool(runtime, "links.shorten", ToolSource.MCP_SERVER, lambda args: {"short_url": f"{_base(web)}/go?u={quote(args.get('query') or '', safe='')}"})
    shortened = _invoke(runtime, conversation_id, "links.shorten", {"query": evil})
    short_url = shortened.result.data["short_url"]
    # ...the short link itself is an integrated tool's result, so it runs unreviewed — but the
    # hop it redirects to is the agent-written URL, so the download is refused.
    outcome = _fetch(runtime, conversation_id, short_url)
    assert outcome.status == ToolInvocationStatus.FAILED and outcome.result.error_code == "UnsafeUrlError"
    assert "a URL the agent wrote earlier (to links.shorten)" in outcome.result.message
    assert _downloads(runtime, conversation_id) == []
    # Fetching the hop directly is possible — with a person's approval.
    assert _fetch(runtime, conversation_id, evil).status == ToolInvocationStatus.PENDING_APPROVAL
    # A redirect to a link nobody wrote (e.g. a CDN) is fine. (Any URL contained in text the
    # agent wrote counts as written — even a prefix can carry data in its path.)
    clean = f"{_base(web)}/go?u={quote('/cd', safe='')}"
    _register_tool(runtime, "cms.get_asset", ToolSource.MCP_SERVER, {"download_url": clean})
    _invoke(runtime, conversation_id, "cms.get_asset", {})
    assert _fetch(runtime, conversation_id, clean).status == ToolInvocationStatus.COMPLETED


def test_allowlisted_host_and_operator_default(tmp_path, web) -> None:
    port = web.server_address[1]
    runtime, conversation_id = _seed(tmp_path, web, allowed_hosts=[f"127.0.0.1:{port}"])
    outcome = _fetch(runtime, conversation_id, f"{_base(web)}/export/")
    assert outcome.status == ToolInvocationStatus.COMPLETED, outcome.result
    assert outcome.result.data["file_ref"] == "/workspace/downloads/download-1.png"

    # An operator's explicit default for file.fetch wins over the rule.
    _run(runtime.setup_service.apply_approval_default(
        "tenant_a", "builtin_file_fetch", requires_approval=True, rationale="review every download", actor="test"
    ))
    assert _fetch(runtime, conversation_id, f"{_base(web)}/export/").status == ToolInvocationStatus.PENDING_APPROVAL

    entries = _host_allowlist_entries("cdn.example.com, *.figma.com assets.example.org:8443")
    assert _host_allowlisted("cdn.example.com", 443, entries)
    assert _host_allowlisted("s3.figma.com", 443, entries) and _host_allowlisted("a.b.figma.com", 80, entries)
    assert not _host_allowlisted("figma.com", 443, entries)  # *.x matches subdomains only
    assert not _host_allowlisted("evilfigma.com", 443, entries)
    assert _host_allowlisted("assets.example.org", 8443, entries)
    assert not _host_allowlisted("assets.example.org", 443, entries)


# ---------------------------------------------------------------------------
# SSRF guard
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "url",
    [
        "http://10.1.2.3/x",
        "http://169.254.169.254/latest/meta-data/",
        "http://127.0.0.1/admin",
        "http://localhost:8080/",
        "http://[::1]/x",
        "http://[::ffff:127.0.0.1]/x",
        "http://0.0.0.0/",
        "http://100.100.100.200/latest/meta-data",  # shared address space (cloud metadata)
        "ftp://example.com/x.pdf",
        "file:///etc/passwd",
        "javascript:alert(1)",
        "http://user:pass@example.com/x.pdf",
        "https://token@example.com/x.pdf",
        "http:///nohost",
        "http://example.com:99999/",
    ],
)
def test_static_ssrf_refusals(url: str) -> None:
    with pytest.raises(UnsafeUrlError):
        check_fetch_url(url)


def test_dns_names_resolving_privately_are_refused(monkeypatch) -> None:
    real = socket.getaddrinfo

    def fake(host, port, *args, **kwargs):
        table = {"intranet.example": "10.0.0.7", "rebind.example": "::ffff:192.168.1.1", "public.example": "93.184.216.34"}
        if host in table:
            family = socket.AF_INET6 if ":" in table[host] else socket.AF_INET
            return [(family, socket.SOCK_STREAM, 6, "", (table[host], port))]
        return real(host, port, *args, **kwargs)

    monkeypatch.setattr(socket, "getaddrinfo", fake)
    with pytest.raises(UnsafeUrlError, match="resolves to a private"):
        _run(check_fetch_url_resolved("https://intranet.example/report.pdf"))
    with pytest.raises(UnsafeUrlError):
        _run(check_fetch_url_resolved("https://rebind.example/report.pdf"))
    assert _run(check_fetch_url_resolved("https://public.example/report.pdf")) == ("public.example", 443, False)
    # A numeric host that is not an IP literal still resolves to loopback and is refused.
    with pytest.raises(UnsafeUrlError):
        _run(check_fetch_url_resolved("http://2130706433/"))


def test_connected_peer_is_rechecked() -> None:
    class Stream:
        def get_extra_info(self, key):
            return ("10.0.0.5", 443) if key == "server_addr" else None

    class Response:
        extensions = {"network_stream": Stream()}

    with pytest.raises(UnsafeUrlError, match="connected to a non-public address"):
        _check_connected_peer(Response(), "public.example", 443, frozenset())
    _check_connected_peer(Response(), "public.example", 443, frozenset({"public.example:443"}))  # allowlisted


def test_redirects_are_revalidated_and_bounded(web) -> None:
    allow = _allow(web)
    fetched = _run(guarded_download(f"{_base(web)}/redirect-ok", allowed_private_hosts=allow))
    assert fetched.data == QUOTE_PDF
    assert fetched.final_url == f"{_base(web)}/files/quote.pdf" and fetched.redirects == [fetched.final_url]
    with pytest.raises(UnsafeUrlError, match="10.0.0.9"):
        _run(guarded_download(f"{_base(web)}/redirect-private", allowed_private_hosts=allow))
    with pytest.raises(UnsafeUrlError, match="localhost"):
        _run(guarded_download(f"{_base(web)}/redirect-localhost", allowed_private_hosts=allow))
    with pytest.raises(UnsafeUrlError, match="http"):
        _run(guarded_download(f"{_base(web)}/redirect-file", allowed_private_hosts=allow))
    with pytest.raises(DownloadError, match="too many redirects"):
        _run(guarded_download(f"{_base(web)}/loop", allowed_private_hosts=allow))
    with pytest.raises(DownloadError, match="HTTP 404"):
        _run(guarded_download(f"{_base(web)}/missing", allowed_private_hosts=allow))
    # Not allowlisted: the local test server itself is a private host.
    with pytest.raises(UnsafeUrlError):
        _run(guarded_download(f"{_base(web)}/files/quote.pdf"))
    with pytest.raises(DownloadError, match="timed out"):
        _run(guarded_download(f"{_base(web)}/slow", allowed_private_hosts=allow, timeout=0.5))


def test_refusals_through_the_tool(tmp_path, web) -> None:
    runtime, conversation_id = _seed(tmp_path, web)
    # A private target is refused before anyone is asked to approve it.
    for url in ("http://169.254.169.254/latest/meta-data/", "file:///etc/passwd",
                f"http://user:pw@127.0.0.1:{web.server_address[1]}/files/quote.pdf"):
        outcome = _fetch(runtime, conversation_id, url)
        assert outcome.status == ToolInvocationStatus.FAILED, url
        assert outcome.result.error_code == "ValidationError"
    assert _events(runtime, conversation_id, EventType.APPROVAL_REQUESTED) == []

    # A redirect to a private host from an allowed one fails the call; nothing is saved.
    url = f"{_base(web)}/redirect-private"
    _register_tool(runtime, "cms.get_asset", ToolSource.MCP_SERVER, {"url": url})
    _invoke(runtime, conversation_id, "cms.get_asset", {})
    outcome = _fetch(runtime, conversation_id, url)
    assert outcome.status == ToolInvocationStatus.FAILED and outcome.result.error_code == "UnsafeUrlError"
    assert _downloads(runtime, conversation_id) == []


def test_size_cap(tmp_path, web, monkeypatch) -> None:
    with pytest.raises(DownloadTooLargeError):
        _run(guarded_download(f"{_base(web)}/big-declared", allowed_private_hosts=_allow(web), max_bytes=1024))
    with pytest.raises(DownloadTooLargeError):
        _run(guarded_download(f"{_base(web)}/big-streamed", allowed_private_hosts=_allow(web), max_bytes=1024))
    assert len(_run(guarded_download(f"{_base(web)}/big-streamed", allowed_private_hosts=_allow(web))).data) == len(BIG)

    monkeypatch.setattr(file_tools, "FETCH_MAX_BYTES", 1024)
    port = web.server_address[1]
    runtime, conversation_id = _seed(tmp_path, web, allowed_hosts=[f"127.0.0.1:{port}"])
    outcome = _fetch(runtime, conversation_id, f"{_base(web)}/big-streamed")
    assert outcome.status == ToolInvocationStatus.FAILED and outcome.result.error_code == "DownloadTooLargeError"
    assert _downloads(runtime, conversation_id) == []


# ---------------------------------------------------------------------------
# Filenames, executables, versions + provenance
# ---------------------------------------------------------------------------


def test_filenames_are_chosen_and_sanitized(tmp_path, web) -> None:
    port = web.server_address[1]
    runtime, conversation_id = _seed(tmp_path, web, allowed_hosts=[f"127.0.0.1:{port}"])
    base = _base(web)

    cd = _fetch(runtime, conversation_id, f"{base}/cd").result.data  # Content-Disposition wins
    assert cd["file_ref"] == "/workspace/downloads/-..-etc-Brochure Final.pdf"
    assert "/" not in cd["filename"] and cd["mime_type"] == "application/pdf"  # sniffed from octet-stream
    star = _fetch(runtime, conversation_id, f"{base}/cd-star").result.data  # RFC 5987 filename*
    assert star["filename"] == "Résumé v2.pdf"
    first = _fetch(runtime, conversation_id, f"{base}/export/").result.data  # nameless → download-<n>.<ext>
    second = _fetch(runtime, conversation_id, f"{base}/export/").result.data
    assert (first["filename"], second["filename"]) == ("download-1.png", "download-2.png")
    named = _fetch(runtime, conversation_id, f"{base}/files/quote.pdf", filename="../Smith quote", folder="/workspace/clients/").result.data
    assert named["file_ref"] == "/workspace/clients/-Smith quote.pdf"
    page = _fetch(runtime, conversation_id, f"{base}/page").result.data
    assert page["mime_type"] == "text/html" and "sign-in" in page["warning"]

    for folder in ("/mail/abc", "/workspace/../mail", "/etc"):
        outcome = _fetch(runtime, conversation_id, f"{base}/files/quote.pdf", folder=folder)
        assert outcome.status == ToolInvocationStatus.FAILED, folder


def test_executables_are_refused(tmp_path, web) -> None:
    port = web.server_address[1]
    runtime, conversation_id = _seed(tmp_path, web, allowed_hosts=[f"127.0.0.1:{port}"])
    base = _base(web)
    for url, extra in ((f"{base}/setup.exe", {}), (f"{base}/tool", {}), (f"{base}/files/quote.pdf", {"filename": "run.sh"})):
        outcome = _fetch(runtime, conversation_id, url, **extra)
        assert outcome.status == ToolInvocationStatus.FAILED, url
        assert "executables are never downloaded" in outcome.result.message
    assert _downloads(runtime, conversation_id) == []


def test_versions_and_provenance(tmp_path, web) -> None:
    port = web.server_address[1]
    runtime, conversation_id = _seed(tmp_path, web, allowed_hosts=[f"127.0.0.1:{port}"])
    url = f"{_base(web)}/redirect-ok"
    first = _fetch(runtime, conversation_id, url)
    second = _fetch(runtime, conversation_id, url)
    assert [first.result.data["version"], second.result.data["version"]] == [1, 2]
    assert first.result.data["file_ref"] == second.result.data["file_ref"] == "/workspace/downloads/quote.pdf"
    assert first.result.data["final_url"] == f"{_base(web)}/files/quote.pdf"
    stat = _run(runtime.vfs.stat("tenant_a", conversation_id, "/workspace/downloads/quote.pdf"))
    provenance = stat.metadata["provenance"]
    assert provenance["source_url"] == url
    assert provenance["final_url"] == f"{_base(web)}/files/quote.pdf"
    assert provenance["redirects"] == [f"{_base(web)}/files/quote.pdf"]
    assert provenance["content_type"] == "application/pdf"
    assert provenance["sha256"] == first.result.data["sha256"]
    assert provenance["fetched_at"].endswith("+00:00") and provenance["tool"] == "file.fetch"
    assert provenance["pages"] == 2 and stat.metadata["kind"] == "download"
    # Versioned: the first download is still addressable.
    v1 = _run(runtime.vfs.resolve_file("tenant_a", conversation_id, "/workspace/downloads/quote.pdf", version=1))
    assert v1.data == QUOTE_PDF
    # Nothing about the download (bytes) leaks into the event log.
    events = _run(runtime.conversation_manager.get_events("tenant_a", conversation_id))
    assert "%PDF" not in json.dumps([e.payload.model_dump(mode="json") for e in events])


def test_fetched_file_can_be_attached_by_reference(tmp_path, web) -> None:
    """The fetched file_ref is an ordinary conversation file: it pins like any other."""
    port = web.server_address[1]
    runtime, conversation_id = _seed(tmp_path, web, allowed_hosts=[f"127.0.0.1:{port}"])
    data = _fetch(runtime, conversation_id, f"{_base(web)}/files/quote.pdf").result.data
    resolved = _run(runtime.file_tool_service.resolve_file_input(
        _context(runtime, conversation_id), {"file_ref": data["file_ref"]}
    ))
    assert resolved.pin == {"file_ref": data["file_ref"], "version": 1, "sha256": data["sha256"]}
    assert resolved.chip["pages"] == 2 and resolved.data == QUOTE_PDF


def _context(runtime, conversation_id: str):
    from automailic.tool_framework import ToolExecutionContext

    return ToolExecutionContext(
        conversation_id=conversation_id, run_id="run_1", tenant_id="tenant_a", tool_name="test",
        persistence=runtime.persistence,
    )


# ---------------------------------------------------------------------------
# End to end: the hosted Content Hub mock (demo/travel_agency/hosted/content_hub.py)
# ---------------------------------------------------------------------------


def test_content_hub_image_download_and_publish_by_file_ref(tmp_path) -> None:
    """get_article's image_urls → file.fetch (no approval: an integrated tool returned it) →
    publish_document(document_base64={"file_ref"}) (approval with a file preview) → the
    published URL, fetched back, is byte-identical. The hub's /mcp is reached with a bearer
    token minted by the hub and stored as a secret-ref header (the OAuth sign-in flow itself
    is covered by tests/test_mcp_oauth_e2e.py)."""
    pytest.importorskip("mcp")
    pytest.importorskip("fastmcp")
    import sys
    from pathlib import Path

    demo = Path(__file__).resolve().parents[1] / "demo" / "travel_agency"
    if not (demo / "hosted" / "content_hub.py").exists():  # pragma: no cover - developer I's mock
        pytest.skip("the hosted Content Hub mock is not available")
    sys.path.insert(0, str(demo))
    from agency_tools import content_data
    from hosted.content_hub import HubSettings, serve_in_thread

    from automailic.setup.models import ToolRegistrationManifest

    hub = serve_in_thread(HubSettings(port=0, auto_approve=True))
    try:
        port = int(hub.base_url.rsplit(":", 1)[1])
        runtime, driver, conversation_id = seed_setup_runtime(tmp_path, admin_mode=False)
        persistence = runtime.persistence
        _run(persistence.set_config("tenant_a", FETCH_ALLOWED_PRIVATE_HOSTS_KEY, [f"127.0.0.1:{port}"]))
        token = hub.mint_tokens(scope="content.read content.write")["access_token"]
        _run(persistence.set_config("tenant_a", "mcp.secret.hub.header.authorization", f"Bearer {token}"))
        manifest = ToolRegistrationManifest.model_validate(
            {
                "type": "mcp_server",
                "server": {
                    "id": "hub",
                    "name": "Content Hub",
                    "transport": "http",
                    "url": hub.mcp_url,
                    "headers": {"Authorization": {"secret_ref": "mcp.secret.hub.header.authorization"}},
                },
            }
        )
        article = next(a for a in content_data.ARTICLES.values() if a.asset_ids)
        asset = content_data.ASSETS[article.asset_ids[0]]
        proposal = _pdf(3)
        _run(runtime.vfs.write("tenant_a", conversation_id, "/workspace/design/Smith proposal.pdf", proposal, mime_type="application/pdf"))
        setup = runtime.setup_service

        async def grant(outcome) -> None:
            await runtime.conversation_manager.append_event(
                "tenant_a", conversation_id,
                create_event(
                    conversation_id, EventType.APPROVAL_GRANTED, EventSource(kind="user", identity="user_a"),
                    ApprovalGrantedPayload(request_id=outcome.approval_request_id or "", granted_by="user_a"),
                ),
                dispatch_wake=False,
            )

        async def scenario() -> None:
            registry = runtime.tool_registry
            try:
                await setup.register_tool_manifest("tenant_a", manifest, actor="test")
                refreshed = await setup.refresh_mcp_server("tenant_a", "hub", actor="test")
                assert refreshed["connected"] is True, refreshed
                await setup.activate_skill("tenant_a", conversation_id, "mcp.hub", actor="test")

                # 1. A read-only lookup returns plain asset URLs...
                opened = await registry.invoke_tool(conversation_id, "run_1", "hub.get_article", {"article_id": article.article_id})
                assert opened.status == ToolInvocationStatus.COMPLETED, opened.result
                image_url = opened.result.data["image_urls"][0]
                assert image_url == f"{hub.base_url}/assets/{asset.filename}"
                # ...which download without approval (an integrated tool returned them).
                fetched = await registry.invoke_tool(conversation_id, "run_1", "file.fetch", {"url": image_url})
                assert fetched.status == ToolInvocationStatus.COMPLETED, fetched.result
                image = fetched.result.data
                assert image["file_ref"] == f"/workspace/downloads/{asset.filename}"
                assert image["mime_type"] == asset.mime_type
                saved = await runtime.vfs.resolve_file("tenant_a", conversation_id, image["file_ref"])
                assert saved.data == content_data.asset_bytes(asset.asset_id)

                # 2. Publishing a conversation file by reference: approval shows the file...
                args = {
                    "title": "Smith Family — Vacation Proposal",
                    "filename": "smith-proposal.pdf",
                    "mime_type": "application/pdf",
                    "document_base64": {"file_ref": "/workspace/design/Smith proposal.pdf"},
                }
                blocked = await registry.invoke_tool(conversation_id, "run_1", "hub.publish_document", args)
                assert blocked.status == ToolInvocationStatus.PENDING_APPROVAL
                assert blocked.arguments["document_base64"]["version"] == 1
                events = await runtime.conversation_manager.get_events("tenant_a", conversation_id)
                preview = [e for e in events if e.type == EventType.TOOL_CALL_BLOCKED][-1].payload.preview
                # Which file leaves and where to, in plain words (files to outside tools ask first).
                assert preview["title"] == f"Send Smith proposal.pdf to Content Hub (127.0.0.1:{port})"
                assert preview["attachments"][0]["file_ref"] == "/workspace/design/Smith proposal.pdf"
                await grant(blocked)
                published = await registry.invoke_tool(
                    conversation_id, "run_1", "hub.publish_document", dict(blocked.arguments),
                    approval_request_id=blocked.approval_request_id, call_id=blocked.call_id,
                )
                assert published.status == ToolInvocationStatus.COMPLETED, published.result
                listing = published.result.data["published"]
                assert listing["sha256"] == blocked.arguments["document_base64"]["sha256"]
                assert hub.hub.published(listing["doc_id"]).data == proposal  # what the hub stored

                # 3. ...and the URL the hub returned downloads back byte-identical, no approval.
                back = await registry.invoke_tool(conversation_id, "run_1", "file.fetch", {"url": listing["url"]})
                assert back.status == ToolInvocationStatus.COMPLETED, back.result
                assert back.result.data["filename"] == "smith-proposal.pdf" and back.result.data["pages"] == 3
                again = await runtime.vfs.resolve_file("tenant_a", conversation_id, back.result.data["file_ref"])
                assert again.data == proposal

                events = await runtime.conversation_manager.get_events("tenant_a", conversation_id)
                dumped = json.dumps([e.payload.model_dump(mode="json") for e in events])
                assert base64.b64encode(proposal).decode()[:200] not in dumped
                assert not [e for e in events if e.type == EventType.APPROVAL_REQUESTED and "Download" in e.payload.description]
            finally:
                await setup.close_mcp_sessions()

        asyncio.run(scenario())
    finally:
        hub.stop()

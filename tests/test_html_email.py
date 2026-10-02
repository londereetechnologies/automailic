from __future__ import annotations

import re

from automailic.html_email import (
    build_display_document,
    display_content_security_policy,
    render_markdown,
    rewrite_remote_image_srcs,
    sanitize_for_display,
    sanitize_html,
)


def test_render_markdown_emits_lists_links_emphasis() -> None:
    html = render_markdown("- one\n- two\n\n**bold** and [link](https://example.com)")
    assert "<ul>" in html and "<li>one</li>" in html
    assert "<strong>bold</strong>" in html
    assert '<a href="https://example.com">link</a>' in html


def test_render_markdown_renders_code_block() -> None:
    html = render_markdown("```\nprint(1)\n```")
    assert "<pre>" in html and "<code>" in html


def test_sanitize_drops_script_and_event_handlers() -> None:
    dirty = '<p onclick="steal()">hi</p><script>evil()</script>'
    clean = sanitize_html(dirty)
    assert "<script>" not in clean
    assert "evil()" not in clean
    assert "onclick" not in clean
    assert "<p>hi</p>" in clean


def test_sanitize_strips_javascript_url_keeps_safe_link() -> None:
    clean = sanitize_html('<a href="javascript:alert(1)">x</a><a href="https://ok.com">y</a>')
    assert "javascript:" not in clean
    assert '<a href="https://ok.com">y</a>' in clean


def test_sanitize_unwraps_unknown_tag_keeps_text() -> None:
    clean = sanitize_html("<marquee>scrolling <b>text</b></marquee>")
    assert "<marquee>" not in clean
    assert "scrolling" in clean
    assert "<b>text</b>" in clean


def test_sanitize_removes_style_and_iframe_with_content() -> None:
    clean = sanitize_html("<style>p{}</style><iframe src='x'></iframe><p>keep</p>")
    assert "<style>" not in clean and "p{}" not in clean
    assert "<iframe" not in clean
    assert "<p>keep</p>" in clean


# --- Display sanitizer (fidelity-preserving inbound) --------------------------


def test_display_drops_active_content_with_subtree() -> None:
    dirty = (
        "<script>evil()</script>"
        "<iframe src='https://x'></iframe>"
        "<object data='x'></object>"
        "<link rel='stylesheet' href='https://x/a.css'>"
        "<meta http-equiv='refresh' content='0;url=https://x'>"
        "<base href='https://evil/'>"
        "<p>keep me</p>"
    )
    clean = sanitize_for_display(dirty)
    for token in ("<script", "evil()", "<iframe", "<object", "<link", "<meta", "<base"):
        assert token not in clean
    assert "<p>keep me</p>" in clean


def test_display_strips_handlers_and_unsafe_urls() -> None:
    dirty = (
        '<a href="javascript:steal()" onclick="x()">bad</a>'
        '<a href="https://ok.com">good</a>'
        '<img src="data:text/html,<script>1</script>">'
    )
    clean = sanitize_for_display(dirty)
    assert "javascript:" not in clean
    assert "onclick" not in clean
    assert "data:text/html" not in clean
    # The safe external link survives and is made to open in a fresh, isolated tab.
    assert 'href="https://ok.com"' in clean
    assert 'target="_blank"' in clean
    assert 'rel="noopener noreferrer"' in clean


def test_display_external_links_open_in_new_tab() -> None:
    """Real links in email are legitimate: a safe external <a> is rewritten to open the
    destination in a new, un-sandboxed tab without leaking opener/referrer. Fragment and
    relative links (no external scheme) are left untouched."""
    clean = sanitize_for_display(
        '<a href="https://shop.example/order/42">Track order</a>'
        '<a href="mailto:help@example.com">Email us</a>'
        '<a href="#section">Jump</a>'
        '<a href="/relative/path">Local</a>'
    )
    # External http(s)/mailto links get target + rel.
    assert clean.count('target="_blank"') == 2
    assert clean.count('rel="noopener noreferrer"') == 2
    assert 'href="https://shop.example/order/42"' in clean
    assert 'href="mailto:help@example.com"' in clean
    # Fragment / relative links are not turned into new-tab links.
    assert '<a href="#section">Jump</a>' in clean
    assert '<a href="/relative/path">Local</a>' in clean


def test_display_preserves_styling_and_layout() -> None:
    dirty = (
        "<style>.card{color:#222;font-family:Arial}</style>"
        '<table class="card"><tr><td style="text-align:center">cell</td></tr></table>'
    )
    clean = sanitize_for_display(dirty)
    # <style> block kept (fidelity), inline style kept, layout table kept, class kept.
    assert "<style>" in clean and "font-family:Arial" in clean
    assert 'class="card"' in clean
    assert "text-align:center" in clean
    assert "<table" in clean and "<td" in clean


def test_display_scrubs_dangerous_css() -> None:
    dirty = (
        "<style>@import url('https://evil/a.css'); "
        "p{width:expression(alert(1));background:url('https://evil/pixel.gif')}</style>"
        "<div style=\"background:url('https://track/p.gif');color:red\">hi</div>"
    )
    clean = sanitize_for_display(dirty)
    assert "@import" not in clean
    assert "expression(" not in clean
    assert "https://evil" not in clean and "https://track" not in clean
    # Presentational declarations survive the scrub.
    assert "color:red" in clean
    # data:image url() in CSS is allowed through.
    keep = sanitize_for_display("<div style=\"background:url('data:image/png;base64,AAAA')\">x</div>")
    assert "data:image/png" in keep


def test_display_csp_blocks_scripts_and_remote_images() -> None:
    # No nonce: scripts are fully disabled.
    csp = display_content_security_policy()
    assert "script-src 'none'" in csp
    assert "default-src 'none'" in csp
    assert "img-src data:" in csp
    # Opt-in proxy widens img-src only.
    proxied = display_content_security_policy(image_proxy_origin="https://proxy.example")
    assert "img-src data: https://proxy.example" in proxied
    assert "script-src 'none'" in proxied
    # With a nonce, script-src admits exactly that nonce (and nothing else) — used by the
    # trusted resize shim only.
    nonced = display_content_security_policy(script_nonce="abc123")
    assert "script-src 'nonce-abc123'" in nonced
    assert "'unsafe-inline'" not in nonced.split("img-src")[0]  # no blanket inline-script escape


def test_build_display_document_wraps_with_csp() -> None:
    doc = build_display_document("<script>evil()</script><p>hello</p>")
    assert doc.startswith("<!doctype html>")
    assert 'http-equiv="Content-Security-Policy"' in doc
    # The email's own script is stripped; the only script present is the nonce'd resize shim,
    # and the CSP admits scripts solely by that per-render nonce.
    assert "evil()" not in doc
    nonce = re.search(r"script-src 'nonce-([A-Za-z0-9_-]+)'", doc)
    assert nonce is not None, "expected a nonce-based script-src"
    scripts = re.findall(r"<script\b[^>]*>", doc)
    assert scripts, "expected the trusted resize shim script"
    assert all(f'nonce="{nonce.group(1)}"' in tag for tag in scripts), (
        f"display doc carried a non-nonced script: {scripts}"
    )
    assert "<p>hello</p>" in doc


def test_rewrite_remote_image_srcs_only_touches_http() -> None:
    html = (
        '<img src="https://track.example/p.gif">'
        '<img src="cid:logo123">'
        '<img src="data:image/png;base64,AAAA">'
    )
    out = sanitize_for_display(html)
    out = rewrite_remote_image_srcs(out, lambda u: f"/proxy?url={u}")
    assert 'src="/proxy?url=https://track.example/p.gif"' in out
    assert 'src="cid:logo123"' in out  # inline cid untouched
    assert "data:image/png;base64,AAAA" in out  # inline data untouched


def test_build_display_document_proxies_remote_images_when_opted_in() -> None:
    doc = build_display_document(
        '<img src="https://track.example/p.gif"><p>hi</p>',
        image_proxy_origin="https://app.example",
        image_url_rewriter=lambda u: f"https://app.example/proxy?u={u}",
    )
    assert "https://app.example/proxy?u=https://track.example/p.gif" in doc
    assert "img-src data: https://app.example" in doc


def test_build_display_document_blocks_remote_images_by_default() -> None:
    doc = build_display_document('<img src="https://track.example/p.gif">')
    # No rewriter: the remote src stays but CSP img-src data: prevents the load.
    assert "img-src data:;" in doc
    assert "https://app.example" not in doc

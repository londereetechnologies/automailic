"""Outbound HTML rendering + sanitization for mail bodies (T05.A2).

Two pure helpers used by ``email_tools`` and testable in isolation:

- ``render_markdown`` — turn an agent/operator Markdown body into HTML (lists,
  links, emphasis, code) and sanitize the result.
- ``sanitize_html`` — an allowlist sanitizer over BeautifulSoup. It is the backend
  half of the future rich-HTML reply editor (Domain 07): arbitrary editor HTML
  arrives via the ``body_html`` tool arg and must be made safe server-side before
  it is sent. The previous regex strip (scripts/handlers/``javascript:``) was
  bypassable; this parses the tree and drops everything not explicitly allowed.
"""

from __future__ import annotations

import re
import secrets
from collections.abc import Callable

import markdown as _markdown
from bs4 import BeautifulSoup, Comment

# Remote-image display policy. Stored under this config key (mailbox scope, falling back to
# tenant). The default is "proxy": an inbound email renders with its images as the sender
# intended, but every remote ``<img>`` is routed through a same-origin, SSRF-guarded proxy
# so the sender's host never sees the recipient's IP or whether/when the mail was opened
# (tracking pixels are defeated). "block" keeps CSP ``img-src data:`` so no remote image
# loads at all — maximum privacy, but emails look stripped. Set per tenant/mailbox from
# admin chat via the ``mail.set_remote_images`` tool.
MAIL_REMOTE_IMAGES_CONFIG_KEY = "mail.remote_images"
REMOTE_IMAGE_MODES: frozenset[str] = frozenset({"block", "proxy"})
DEFAULT_REMOTE_IMAGE_MODE = "proxy"

# Tags an outbound mail body may contain. Everything else is unwrapped (text
# kept) or, for the dangerous set below, removed entirely with its content.
ALLOWED_TAGS: frozenset[str] = frozenset(
    {
        "p", "br", "hr", "div", "span", "blockquote", "pre", "code",
        "a", "b", "strong", "i", "em", "u", "s", "sub", "sup", "small",
        "ul", "ol", "li", "dl", "dt", "dd",
        "h1", "h2", "h3", "h4", "h5", "h6",
        "table", "thead", "tbody", "tfoot", "tr", "td", "th", "caption",
        "img",
    }
)

# Tags removed WITH their subtree (never just unwrapped) — active/loadable content.
DROP_WITH_CONTENT: frozenset[str] = frozenset(
    {"script", "style", "iframe", "object", "embed", "link", "meta", "form", "noscript", "base"}
)

# Per-tag attribute allowlist; only these survive. Global attrs allowed on any tag.
ALLOWED_ATTRS: dict[str, frozenset[str]] = {
    "a": frozenset({"href", "title"}),
    "img": frozenset({"src", "alt", "title", "width", "height"}),
    "td": frozenset({"colspan", "rowspan", "align"}),
    "th": frozenset({"colspan", "rowspan", "align"}),
}
GLOBAL_ATTRS: frozenset[str] = frozenset({"title", "dir", "data-automailic-signature", "data-autocomms-signature"})

# URL schemes permitted in href/src. Blocks javascript:, data:, vbscript:, etc.
SAFE_URL_SCHEMES: frozenset[str] = frozenset({"http", "https", "mailto", "tel", "cid"})

# CSS properties kept when `style` is allowed (compose-draft editing). Presentational
# only — anything that can load/position/script is dropped, and url()/expression() values
# are rejected regardless of property.
SAFE_STYLE_PROPS: frozenset[str] = frozenset(
    {
        "font-family", "font-size", "font-weight", "font-style", "font-variant",
        "color", "background-color", "text-align", "text-decoration",
        "line-height", "letter-spacing",
    }
)


def _filter_style(value: str) -> str:
    """Keep only the presentational CSS declarations on the SAFE_STYLE_PROPS allowlist."""
    kept: list[str] = []
    for decl in value.split(";"):
        prop, sep, val = decl.partition(":")
        if not sep:
            continue
        prop = prop.strip().lower()
        val = val.strip()
        if prop not in SAFE_STYLE_PROPS or not val:
            continue
        low = val.lower()
        if "url(" in low or "expression(" in low or "javascript:" in low or "<" in low:
            continue
        kept.append(f"{prop}: {val}")
    return "; ".join(kept)


def _url_is_safe(value: str, *, allow_data_images: bool = False) -> bool:
    stripped = value.strip()
    if stripped.startswith("#") or stripped.startswith("/"):
        return True  # fragment / relative path — no scheme
    if allow_data_images and stripped[:11].lower() == "data:image/":
        return True  # inline pasted image (compose drafts only)
    if ":" not in stripped:
        return True  # relative reference
    scheme = stripped.split(":", 1)[0].strip().lower()
    return scheme in SAFE_URL_SCHEMES


def sanitize_html(html_body: str, *, allow_style: bool = False, allow_data_images: bool = False) -> str:
    """Return *html_body* reduced to the allowlisted tag/attribute/URL set.

    When *allow_style* is set, an inline ``style`` attribute survives, filtered to the
    presentational SAFE_STYLE_PROPS allowlist — used for compose-draft editing so the
    agent can apply fonts/colors. It stays off by default for inbound-email sanitizing.
    """
    soup = BeautifulSoup(html_body, "html.parser")

    # Strip comments (can hide conditional-comment payloads).
    for comment in soup.find_all(string=lambda s: isinstance(s, Comment)):
        comment.extract()

    for tag in list(soup.find_all(True)):
        if tag.decomposed:  # inside an element already dropped with its content
            continue
        name = tag.name.lower()
        if name in DROP_WITH_CONTENT:
            tag.decompose()
            continue
        if name not in ALLOWED_TAGS:
            tag.unwrap()  # drop the tag, keep its children/text
            continue
        allowed = ALLOWED_ATTRS.get(name, frozenset()) | GLOBAL_ATTRS
        for attr_name in list(tag.attrs):
            lname = attr_name.lower()
            if lname == "style":
                filtered = _filter_style(str(tag.attrs[attr_name])) if allow_style else ""
                if filtered:
                    tag.attrs[attr_name] = filtered
                else:
                    del tag.attrs[attr_name]
                continue
            if lname not in allowed or lname.startswith("on"):
                del tag.attrs[attr_name]
                continue
            if lname in {"href", "src"} and not _url_is_safe(
                str(tag.attrs[attr_name]), allow_data_images=allow_data_images
            ):
                del tag.attrs[attr_name]
    return str(soup)


# Block-level tags that force a line break — unwrapped to inline when flattening a
# selection snippet so it splices back into one line.
_BLOCK_TO_INLINE: frozenset[str] = frozenset(
    {"p", "div", "h1", "h2", "h3", "h4", "h5", "h6", "blockquote", "pre"}
)


def to_inline_html(html_body: str) -> str:
    """Unwrap block-level tags so an edited selection snippet stays on one line."""
    soup = BeautifulSoup(html_body, "html.parser")
    for tag in list(soup.find_all(True)):
        if tag.name.lower() in _BLOCK_TO_INLINE:
            tag.insert_after(" ")  # preserve the word gap the block boundary implied
            tag.unwrap()
    # Collapse any runs of whitespace the unwrapping introduced.
    return re.sub(r"[ \t]+", " ", str(soup)).strip()


def render_markdown(text_body: str) -> str:
    """Render a Markdown body to sanitized HTML."""
    rendered = _markdown.markdown(
        text_body or "",
        extensions=["extra", "sane_lists", "nl2br"],
        output_format="html",
    )
    return sanitize_html(rendered)


# --- Inbound display sanitization (fidelity-preserving) -----------------------
#
# The display sanitizer is the inbound counterpart to ``sanitize_html`` (outbound,
# allowlist/lossy). Inbound email must render *as the sender designed it*, so this
# pass KEEPS styling and layout — ``<style>`` blocks, inline ``style``, classes,
# layout tables — and only neutralizes what can execute or call home. It is defense
# in depth behind the locked-down ``sandbox=""`` iframe + the CSP from
# ``build_display_document``: even if the sandbox attribute is ever loosened, there
# is nothing executable in the bytes, and ``img-src data:`` blocks tracking pixels.

# Active/loadable content removed WITH its subtree from a display body.
DISPLAY_DROP_WITH_CONTENT: frozenset[str] = frozenset(
    {
        "script", "iframe", "object", "embed", "applet", "link", "meta",
        "base", "noscript", "frame", "frameset", "param",
    }
)

# URL-bearing attributes whose value is scheme-checked before it survives.
_DISPLAY_URL_ATTRS: frozenset[str] = frozenset(
    {"href", "src", "background", "action", "formaction", "xlink:href", "ping"}
)

# Schemes allowed in display URLs. javascript:/vbscript: and non-image data: are blocked.
_DISPLAY_SAFE_SCHEMES: frozenset[str] = frozenset({"http", "https", "mailto", "tel", "cid"})

# Anchor schemes we open in a fresh browsing context. A clicked link should take the user
# to the real site in a new tab — links in email are legitimate and useful — so these are
# rewritten to ``target="_blank"`` (escaping the iframe sandbox via allow-popups) with
# ``rel="noopener noreferrer"`` to block reverse-tabnabbing and referrer leakage. Fragment
# (#…) and relative links are left alone — they have no meaning outside the email document.
_DISPLAY_LINK_SCHEMES: tuple[str, ...] = ("http://", "https://", "mailto:", "tel:")


def _display_url_is_safe(value: str) -> bool:
    stripped = value.strip()
    if not stripped or stripped.startswith("#") or stripped.startswith("/"):
        return True  # empty / fragment / relative path — no scheme
    if stripped[:11].lower() == "data:image/":
        return True  # inline image only (data:text/html etc. are rejected below)
    if ":" not in stripped:
        return True  # relative reference
    scheme = stripped.split(":", 1)[0].strip().lower()
    return scheme in _DISPLAY_SAFE_SCHEMES


_CSS_AT_RULE_RE = re.compile(r"@(?:import|charset)[^;]*;", re.IGNORECASE)
_CSS_EXPRESSION_RE = re.compile(r"expression\s*\([^)]*\)", re.IGNORECASE)
_CSS_BINDING_RE = re.compile(r"(?:behaviou?r|-moz-binding)\s*:[^;}]*;?", re.IGNORECASE)
_CSS_SCRIPT_SCHEME_RE = re.compile(r"(?:javascript|vbscript)\s*:", re.IGNORECASE)
_CSS_URL_RE = re.compile(r"url\(\s*(['\"]?)(.*?)\1\s*\)", re.IGNORECASE | re.DOTALL)


def _scrub_css(css: str) -> str:
    """Remove executable/loadable CSS from inline ``style`` or a ``<style>`` block.

    Strips ``@import``/``@charset``, IE ``expression()``, ``behavior:``/``-moz-binding``,
    ``javascript:``/``vbscript:`` schemes, and rewrites every ``url(...)`` that is not a
    ``data:image`` to ``none`` (the tracking-pixel / CSS-exfiltration vector). This is
    defense in depth — the CSP's ``default-src 'none'`` already blocks the loads.
    """
    css = _CSS_AT_RULE_RE.sub("", css)
    css = _CSS_EXPRESSION_RE.sub("", css)
    css = _CSS_BINDING_RE.sub("", css)
    css = _CSS_SCRIPT_SCHEME_RE.sub("", css)

    def _url_repl(match: re.Match[str]) -> str:
        inner = match.group(2).strip()
        return match.group(0) if inner[:11].lower() == "data:image/" else "none"

    return _CSS_URL_RE.sub(_url_repl, css)


def sanitize_for_display(html_body: str) -> str:
    """Neutralize active content in an inbound email body while preserving its visual
    styling/layout, for rendering in a locked-down iframe (see ``build_display_document``).

    Removes ``<script>``/``<iframe>``/``<object>``/``<link>``/``<meta>``/``<base>`` and
    friends with their subtree, strips ``on*`` handlers and unsafe URL schemes, and scrubs
    executable/loadable CSS — but keeps everything presentational so the email looks right.
    Real links are kept usable: an ``<a>`` to a safe external scheme is rewritten to open the
    site in a fresh tab (``target="_blank"`` + ``rel="noopener noreferrer"``).
    """
    soup = BeautifulSoup(html_body, "html.parser")

    # Conditional comments can hide markup/payloads — drop them.
    for comment in soup.find_all(string=lambda s: isinstance(s, Comment)):
        comment.extract()

    for tag in list(soup.find_all(True)):
        if tag.decomposed:  # inside an element already dropped with its content
            continue
        name = tag.name.lower()
        if name in DISPLAY_DROP_WITH_CONTENT:
            tag.decompose()
            continue
        if name == "style":
            tag.string = _scrub_css(tag.get_text())  # keep the block, scrub its CSS
            continue
        for attr_name in list(tag.attrs):
            lname = attr_name.lower()
            if lname.startswith("on") or lname == "srcset":
                del tag.attrs[attr_name]  # event handlers; remote srcset (CSP blocks it too)
                continue
            if lname == "style":
                tag.attrs[attr_name] = _scrub_css(str(tag.attrs[attr_name]))
                continue
            if lname in _DISPLAY_URL_ATTRS and not _display_url_is_safe(str(tag.attrs[attr_name])):
                del tag.attrs[attr_name]
        # Make surviving external links open the real site in a new, un-sandboxed tab.
        if name == "a":
            href = tag.get("href")
            if isinstance(href, str) and href.strip().lower().startswith(_DISPLAY_LINK_SCHEMES):
                tag["target"] = "_blank"
                tag["rel"] = "noopener noreferrer"
    return str(soup)


def display_content_security_policy(
    *, image_proxy_origin: str | None = None, script_nonce: str | None = None
) -> str:
    """The strict CSP for the display iframe document.

    ``script-src`` defaults to ``'none'`` (no execution at all). When *script_nonce* is
    given it becomes ``'nonce-<nonce>'`` so that exactly one trusted, server-injected script
    — the auto-resize shim from :func:`build_display_document` — may run, and nothing else:
    the email's own scripts are already stripped, and any injected/guessed script without the
    per-render nonce is refused. ``default-src 'none'`` blocks every other callout; ``img-src
    data:`` blocks remote tracking pixels by default. Pass *image_proxy_origin* to permit
    proxied remote images (opt-in, per the ``fetch_remote_images`` stance).
    """
    img_src = f"data: {image_proxy_origin}" if image_proxy_origin else "data:"
    script_src = f"'nonce-{script_nonce}'" if script_nonce else "'none'"
    return (
        "default-src 'none'; "
        f"script-src {script_src}; "
        f"img-src {img_src}; "
        "style-src 'unsafe-inline'; "
        "font-src data:; "
        "form-action 'none'; "
        "base-uri 'none'"
    )


def _auto_resize_script(nonce: str) -> str:
    """A tiny, trusted shim that posts the document's rendered height to the parent so the
    embedding iframe can be sized to fit (no inner scroll, short messages shrink). It runs
    under a CSP nonce in an opaque-origin sandbox (``allow-scripts`` but NOT
    ``allow-same-origin``), so it cannot reach the parent DOM, cookies, or storage — its only
    capability is ``postMessage``-ing a height number out. It re-measures on load, on resize,
    and as inline images finish decoding (which change the height)."""
    return (
        f'<script nonce="{nonce}">'
        "(function(){function p(){"
        "var d=document.documentElement,b=document.body;"
        "var h=Math.max(d?d.scrollHeight:0,b?b.scrollHeight:0,b?b.offsetHeight:0,d?d.offsetHeight:0);"
        "parent.postMessage({source:'automailic-email-frame',height:h},'*');}"
        "window.addEventListener('load',p);window.addEventListener('resize',p);"
        "if(window.ResizeObserver){try{new ResizeObserver(p).observe(document.documentElement);}catch(e){}}"
        "if(document.images){for(var i=0;i<document.images.length;i++){"
        "document.images[i].addEventListener('load',p);document.images[i].addEventListener('error',p);}}"
        "p();})();"
        "</script>"
    )


def rewrite_remote_image_srcs(html_body: str, make_proxy_url: Callable[[str], str]) -> str:
    """Rewrite ``http(s)`` ``<img src>`` values through *make_proxy_url* (``cid:``/``data:``
    sources are left untouched). Used when remote-image proxying is opted in, so the browser
    never connects to the sender's host directly — a same-origin proxy fetches the bytes."""
    soup = BeautifulSoup(html_body, "html.parser")
    for img in soup.find_all("img"):
        src = img.get("src")
        if isinstance(src, str) and src.strip().lower().startswith(("http://", "https://")):
            img["src"] = make_proxy_url(src.strip())
    return str(soup)


def build_display_document(
    html_body: str,
    *,
    image_proxy_origin: str | None = None,
    image_url_rewriter: Callable[[str], str] | None = None,
) -> str:
    """Sanitize an inbound HTML body and wrap it in a minimal document carrying the strict
    display CSP — ready to drop into a locked-down sandboxed iframe ``srcDoc``.

    When *image_url_rewriter* is given (remote-image proxying opted in), ``http(s)`` image
    sources are routed through it and *image_proxy_origin* is added to the CSP ``img-src``.

    The document carries one trusted, CSP-nonce'd script: the auto-resize shim that posts its
    rendered height to the parent so the iframe can be sized to fit. The nonce means no other
    script can run — the email's own scripts are stripped by ``sanitize_for_display`` and the
    iframe is sandboxed without ``allow-same-origin``, so the shim is confined to an opaque
    origin (no access to the app DOM, cookies, or storage)."""
    safe_body = sanitize_for_display(html_body)
    if image_url_rewriter is not None:
        safe_body = rewrite_remote_image_srcs(safe_body, image_url_rewriter)
    nonce = secrets.token_urlsafe(16)
    csp = display_content_security_policy(image_proxy_origin=image_proxy_origin, script_nonce=nonce)
    return (
        "<!doctype html><html><head>"
        f'<meta http-equiv="Content-Security-Policy" content="{csp}">'
        '<meta name="referrer" content="no-referrer">'
        '<meta name="viewport" content="width=device-width, initial-scale=1">'
        "</head><body>"
        f"{safe_body}"
        f"{_auto_resize_script(nonce)}"
        "</body></html>"
    )

"""Human-readable one-line previews ("snippets") for message lists.

A snippet is shown verbatim in the inbox, so it must never carry markup. Mail reaches us
as HTML-only bodies, as ``text/plain`` parts that actually hold an HTML document (some
clients mislabel them), and as snippets already stored before this module existed; all
three go through :func:`clean_snippet` / :func:`preview_text` so the list shows text.
"""

from __future__ import annotations

import html as html_lib
import re

_LEADING_TAG_RE = re.compile(
    r"^\s*(?:﻿)?<(?:!doctype\s+html|!--|html|head|body|meta|title|style|div|p|span|table|br|font|center|a|img|b|i|u|strong|em|h[1-6]|ul|ol|li|blockquote)[\s/>]",
    re.IGNORECASE,
)
_DOCUMENT_TAG_RE = re.compile(r"<(?:html|body)[\s>]", re.IGNORECASE)
# Everything in <head> (title, meta, style) is metadata, never preview text. A stored
# snippet may have been cut off inside <head>, hence the end-of-string alternative.
_HEAD_RE = re.compile(r"<head\b.*?(?:</head\s*>|$)", re.IGNORECASE | re.DOTALL)
_INVISIBLE_BLOCK_RE = re.compile(r"<(script|style|title)\b.*?(?:</\1\s*>|$)", re.IGNORECASE | re.DOTALL)
_COMMENT_RE = re.compile(r"<!--.*?(?:-->|$)", re.DOTALL)
_TAG_RE = re.compile(r"<[^>]*>")
_TRAILING_PARTIAL_TAG_RE = re.compile(r"<[^>]*$")


def looks_like_html(text: str | None) -> bool:
    """True when ``text`` is markup rather than prose (``a < b`` and ``<https://…>`` are prose)."""
    if not text:
        return False
    return bool(_LEADING_TAG_RE.match(text) or _DOCUMENT_TAG_RE.search(text))


def html_to_preview_text(markup: str) -> str:
    """Visible text of ``markup`` on one line: no head, scripts, styles, comments or tags."""
    text = _HEAD_RE.sub(" ", markup)
    text = _INVISIBLE_BLOCK_RE.sub(" ", text)
    text = _COMMENT_RE.sub(" ", text)
    text = _TAG_RE.sub(" ", text)
    text = _TRAILING_PARTIAL_TAG_RE.sub(" ", text)
    return " ".join(html_lib.unescape(text).split())


def preview_text(text_body: str | None, html_body: str | None, limit: int) -> str:
    """The snippet for a message: its plain-text body, else the visible text of its HTML."""
    if text_body and text_body.strip() and not looks_like_html(text_body):
        source = " ".join(text_body.split())
    elif text_body and looks_like_html(text_body) and not (html_body and html_body.strip()):
        source = html_to_preview_text(text_body)
    else:
        source = html_to_preview_text(html_body or "")
    return source[:limit]


def clean_snippet(value: str | None) -> str | None:
    """Repair a snippet that holds markup (e.g. one stored before HTML was stripped)."""
    if value is None or not looks_like_html(value):
        return value
    return html_to_preview_text(value)

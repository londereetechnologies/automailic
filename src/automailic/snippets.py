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
# Links in a one-line preview are noise (a tracking URL can fill the whole line): keep a
# markdown link's text, drop bare and bracketed URLs and the punctuation left around them.
_MARKDOWN_LINK_RE = re.compile(r"!?\[([^\]]*)\]\(\s*[^)\s]*\s*\)")
_URL_RE = re.compile(r"<?\b(?:https?://|www\.|mailto:)[^\s<>\]\)]*>?", re.IGNORECASE)
_EMPTY_BRACKETS_RE = re.compile(r"\(\s*\)|\[\s*\]|<\s*>")
# Zero-width and other invisible characters that marketing mail pads its preheader with
# (often as literal ``&zwnj;`` / ``&#847;`` in the plain-text part).
_INVISIBLE_RE = re.compile("[\u00ad\u034f\u061c\u115f\u1160\u17b4\u17b5\u180e\u200b-\u200f\u202a-\u202e\u2060-\u2064\u206a-\u206f\u3164\ufeff\uffa0]")
_LEADING_PUNCT_RE = re.compile(r"^[\s.,;:·|•\-–—_*~]+")


def _tidy(text: str) -> str:
    """One readable line: entities decoded, invisible padding and leading debris gone."""
    text = _INVISIBLE_RE.sub("", html_lib.unescape(text)) if "&" in text else _INVISIBLE_RE.sub("", text)
    return _LEADING_PUNCT_RE.sub("", " ".join(text.split()))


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


def strip_links(text: str) -> str:
    """``text`` without URLs: ``[label](url)`` becomes ``label``; bare URLs go."""
    text = _MARKDOWN_LINK_RE.sub(lambda match: match.group(1), text)
    text = _URL_RE.sub(" ", text)
    text = _EMPTY_BRACKETS_RE.sub(" ", text)
    return " ".join(text.split())


def preview_text(text_body: str | None, html_body: str | None, limit: int) -> str:
    """The snippet for a message: its plain-text body, else the visible text of its HTML."""
    if text_body and text_body.strip() and not looks_like_html(text_body):
        source = " ".join(text_body.split())
    elif text_body and looks_like_html(text_body) and not (html_body and html_body.strip()):
        source = html_to_preview_text(text_body)
    else:
        source = html_to_preview_text(html_body or "")
    return _tidy(strip_links(source))[:limit]


def clean_snippet(value: str | None) -> str | None:
    """Repair a snippet that holds markup (e.g. one stored before HTML was stripped)."""
    if value is None:
        return value
    return _tidy(strip_links(html_to_preview_text(value) if looks_like_html(value) else value))

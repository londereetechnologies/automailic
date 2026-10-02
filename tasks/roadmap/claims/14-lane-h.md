# Claim — Lane H (Content security: agent-HTML sanitize + sandbox)
- agent:        lane-h-agent
- branch:       domain-14-deployment
- status:       NEEDS_INTEGRATION
- tasks:        T14.H1, T14.H2
- claimed_at:   2026-06-26T00:00:00Z
- updated_at:   2026-06-26T00:00:00Z
- owned_files:
    - tests/test_sanitize_coverage.py (new — 26 test cases)
    - frontend/src/features/mail/MessageModal.tsx (read-only audit, no edit)
    - frontend/src/features/mail/EmailCard.tsx (read-only audit, no edit)
    - frontend/src/components/SearchResults.tsx (read-only audit, no edit)
- hot_edits:
    - src/automailic/email_tools/base.py: _outbound_from_args (~line 217) — additive fix:
      split `args.get("body_html")` into `raw_html`, then call `self._sanitize_html(str(raw_html))`
      on the explicit path (previously went unsanitized). Additive only; no reorder.
    - src/automailic/email_tools/drafts.py: email_update_draft (~line 25-27) — additive fix:
      wrap `args["body_html"]` through `self._sanitize_html(str(...))` before storing in
      draft_content. Additive only; no reorder.
- tests_added:  tests/test_sanitize_coverage.py (26 cases: P1–P7 outbound paths + S1–S4 render surfaces)
- suite:        pending merge captain run (PYTHONPATH=src python -m pytest)
- blockers:     none
- notes: |
    BYPASSES FOUND AND CLOSED (2):

    Bypass 1 — email.compose + email.reply (P1, P2):
      _outbound_from_args (email_tools/base.py:217) read body_html from tool args and
      set it directly on OutboundMessage.html_body without calling _sanitize_html.
      The markdown path was already sanitized (render_markdown calls sanitize_html),
      but the explicit body_html branch was not. Fix: call self._sanitize_html() on
      the explicit body_html before creating the OutboundMessage.

    Bypass 2 — email.update_draft (P5):
      email_update_draft (email_tools/drafts.py:25-26) stored args["body_html"] directly
      in the draft artifact without sanitizing. send_draft then sends the stored value
      (P6 path) without additional sanitization. Fix: sanitize at storage time so the
      stored value is always clean.

    PATHS CONFIRMED CLEAN (no change needed):
      P3 — email.forward: compose.py:164 already calls self._sanitize_html(str(body_html))
      P4 — /api/drafts/edit: routes/drafts.py:42 sanitize_html(result.body_html, ...) ✓
      P7 — inbound display: message_detail_payload in app.py:975 calls build_display_document ✓

    RENDER SURFACES — all confirmed sandboxed:
      S1 — MessageModal.tsx: sandbox="" iframe with srcDoc={bodyHtml} ✓
      S2 — SearchResults.tsx: sandbox="" iframe with srcDoc={body.html_body} ✓
      S3 — EmailCard.tsx: inline preview uses <pre> text only; HTML → MessageModal ✓
      S4 — build_display_document: wraps with CSP meta tag; used on every inbound body ✓

    OUT OF SCOPE (user-authored draft API):
      /api/drafts POST + PUT (routes/drafts.py:84, 176) take HTML from the user's
      contenteditable editor. This is user-authored content, not agent-authored HTML,
      and is the correct scope boundary per §4 Lane H scope guard. The AI-edit injection
      path (/api/drafts/edit → DraftEditor.innerHTML → autosave) is already sanitized at
      the /api/drafts/edit endpoint. Not changed.

    NOTE on email_tools/base.py and email_tools/drafts.py as hot files:
      These are not listed in §8.1 as hot files for OTHER lanes (hot files are app.py and
      tool_framework.py). base.py and drafts.py are in email_tools — Lane H owns these
      edits. Declared here for merge captain awareness.

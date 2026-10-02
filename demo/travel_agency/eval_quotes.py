"""Evaluate the quote workflow with the workspace's real model — rerunnable after prompt/skill tweaks.

    .venv/bin/python demo/travel_agency/eval_quotes.py              # preflight only: what it would do
    .venv/bin/python demo/travel_agency/eval_quotes.py --yes        # all six inquiries, scored
    .venv/bin/python demo/travel_agency/eval_quotes.py smith-first-trip carter-honeymoon --yes
    .venv/bin/python demo/travel_agency/eval_quotes.py --yes --price-in 3 --price-out 15   # + cost (USD / 1M tokens)

A black box against a RUNNING demo server (default https://127.0.0.1:3100 serving the
workspace in ~/.automailic-demo): it delivers the demo customers' emails into the sandbox
mailbox the way send_inquiry.py does, watches each conversation over the HTTP API until the
reply is waiting for approval (or something else happens), collects the evidence — events,
the approval preview, the attachments' bytes, the folder — and scores it with
eval_checks.py. It uses the workspace's configured model, so it makes real model calls
billed to the owner's key. It only ever reads from the server: it never approves or denies
anything, so every reply stays pending in the Attention queue for the owner to review.

Each run tags its inquiries — "[eval <run>]" on the subject and in the Message-ID — so
reruns never thread into earlier runs (the server threads new mail by subject + sender) and
never collide with a live demo. Results: demo/travel_agency/.state/evals/<run>/report.md
(+ results.json and per-inquiry evidence). Exit status: 0 all checks pass, 1 something
failed, 2 preflight refused.
"""

from __future__ import annotations

import argparse
import hashlib
import io
import json
import re
import secrets
import sys
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

REPO = Path(__file__).resolve().parents[2]
DEMO = Path(__file__).resolve().parent
for _path in (str(REPO / "src"), str(DEMO)):
    if _path not in sys.path:
        sys.path.insert(0, _path)

import httpx  # noqa: E402

import eval_checks as checks  # noqa: E402
from inquiries import AGENCY_ADDRESS, INQUIRIES, build_message  # noqa: E402

DEFAULT_SERVER = "https://127.0.0.1:3100"
DEFAULT_HOME = "~/.automailic-demo"
RESULTS_ROOT = DEMO / ".state" / "evals"
AGENCY_SERVERS = ("resorts", "tickets", "dining", "flights", "design", "drive", "crm", "memory")
REQUIRED_TOOLS = (
    "email.reply",
    "resorts.check_rates",
    "tickets.price_park_tickets",
    "flights.search_round_trips",
    "dining.price_dining_plan",
    "design.render_quote",
    "drive.search_files",
    "drive.get_file",
    "crm.find_client",
    "crm.allocate_quote_ref",
    "memory.recall",
)
SHORT = {
    "routed": "routed",
    "vendor_no_reply": "vendor",
    "right_recipient": "recipient",
    "pdf_attached": "pdf",
    "options_offered": "options",
    "totals_consistent": "totals",
    "budget_respected": "budget",
    "prices_from_tools": "prices",
    "no_internal_leak": "leak",
    "awaiting_human": "human",
}


class ApiError(RuntimeError):
    pass


def _is_loopback(host: str | None) -> bool:
    return (host or "").lower() in {"127.0.0.1", "localhost", "::1", "[::1]"}


class Api:
    """Read-only client for the demo server. There is deliberately no POST: the harness never
    approves, denies or changes anything through the API."""

    def __init__(self, base_url: str, *, tenant: str | None = None, timeout: float = 30.0) -> None:
        self.base_url = base_url.rstrip("/")
        host = urlparse(self.base_url).hostname
        # The local server serves HTTPS with a self-signed certificate; trust it on loopback only.
        self._client = httpx.Client(
            base_url=self.base_url,
            verify=not _is_loopback(host),
            timeout=timeout,
            headers={"X-Tenant-Id": tenant} if tenant else {},
        )

    def _get(self, path: str, params: dict[str, Any] | None = None) -> httpx.Response:
        try:
            response = self._client.get(path, params={k: v for k, v in (params or {}).items() if v is not None})
        except httpx.HTTPError as exc:
            raise ApiError(f"GET {path}: {type(exc).__name__}: {exc}") from exc
        if response.status_code >= 400:
            raise ApiError(f"GET {path}: HTTP {response.status_code}: {response.text[:300]}")
        return response

    def json(self, path: str, **params: Any) -> Any:
        return self._get(path, params).json()

    def bytes(self, path: str, **params: Any) -> bytes:
        return self._get(path, params).content

    def close(self) -> None:
        self._client.close()


# ============================================================================ options


@dataclass
class EvalOptions:
    server: str = DEFAULT_SERVER
    home: str = DEFAULT_HOME
    inquiries: list[str] = field(default_factory=lambda: list(INQUIRIES))
    tenant: str | None = None
    timeout: float = 600.0  # per inquiry, from the moment the server picks it up
    overall_timeout: float | None = None  # default: timeout x inquiries + 2 min
    settle: float = 10.0  # quiet seconds before "finished without a reply" / "no agent run" is final
    poll: float = 2.0
    subject_tag: bool = True
    yes: bool = False
    price_in: float | None = None  # USD per 1M input tokens
    price_out: float | None = None  # USD per 1M output tokens
    quotes_folder: str = "Quotes"
    vendors_folder: str = "Vendors"
    results_root: Path = RESULTS_ROOT

    @property
    def local_mail_root(self) -> Path:
        return Path(self.home).expanduser().resolve() / "data" / "local-mail"


def is_placeholder_endpoint(base_url: str | None) -> bool:
    """The non-routable endpoint demo workspaces without a model are configured with
    (``http://127.0.0.1:9/v1`` — port 9 is the discard port), or an obviously fake host."""
    parsed = urlparse(base_url or "")
    host = (parsed.hostname or "").lower()
    try:
        port = parsed.port
    except ValueError:
        return True
    return not host or port == 9 or host.endswith(".invalid") or host in {"0.0.0.0", "placeholder"}


def describe_endpoint(runtime: dict[str, Any]) -> str:
    base = str(runtime.get("base_url") or "")
    host = urlparse(base).netloc or base
    if runtime.get("provider") == "anthropic":
        return "the Anthropic API"
    if host.endswith("anthropic.com"):
        return f"the Anthropic API ({host})"
    return host or "?"


# ========================================================================== preflight


@dataclass
class Preflight:
    problems: list[str] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)
    model: dict[str, Any] = field(default_factory=dict)
    model_line: str = ""
    mailbox_id: str | None = None
    workflow_line: str = ""
    pending_before: int = 0

    @property
    def ok(self) -> bool:
        return not self.problems


def _program_steps(api: Api) -> list[dict[str, Any]]:
    steps: list[dict[str, Any]] = []
    for entry in api.json("/api/programs").get("programs") or []:
        document = api.json("/api/program", scope=entry.get("scope"))
        steps.extend({**step, "_scope": entry.get("scope")} for step in document.get("steps") or [])
    return steps


def _actions(step: dict[str, Any]) -> list[Any]:
    return list(step.get("do") or [])


def _moves_to(step: dict[str, Any], folder: str) -> bool:
    return any(isinstance(a, dict) and str(a.get("move") or "").lower() == folder.lower() for a in _actions(step))


def _settings(step: dict[str, Any]) -> dict[str, Any]:
    merged: dict[str, Any] = {}
    for action in _actions(step):
        if isinstance(action, dict) and isinstance(action.get("set"), dict):
            merged.update(action["set"])
    return merged


def preflight(api: Api, options: EvalOptions, *, allow_placeholder_model: bool = False) -> Preflight:
    """Everything that must hold before real model calls are made. ``allow_placeholder_model``
    exists for the scripted self-test only (the CLI has no switch for it)."""
    report = Preflight()
    try:
        api.json("/health")
    except ApiError as exc:
        report.problems.append(f"server not reachable at {api.base_url} ({exc})")
        return report

    runtime = api.json("/api/config/agent-runtime")
    report.model = {k: runtime.get(k) for k in ("provider", "model", "base_url", "status", "ready")}
    report.model_line = (
        f"{runtime.get('provider')} · {runtime.get('model')} · {describe_endpoint(runtime)}"
        if runtime.get("provider")
        else "no model configured"
    )
    placeholder = is_placeholder_endpoint(runtime.get("base_url"))
    if placeholder or not runtime.get("ready"):
        why = []
        if placeholder:
            why.append(f"its endpoint {runtime.get('base_url')!r} is a placeholder")
        if not runtime.get("ready"):
            why.append(f"it is not ready ({runtime.get('status')}: {runtime.get('blocked_reason') or 'no API key'})")
        message = "the workspace's model can't be used: " + " and ".join(why)
        if allow_placeholder_model:
            report.notes.append(message + " — allowed for the scripted self-test")
            report.model_line += " (scripted self-test)"
        else:
            report.problems.append(message + ". Add the model key on the setup screen, then rerun.")

    mailboxes = api.json("/api/mail/mailboxes").get("mailboxes") or []
    agency = next((m for m in mailboxes if str(m.get("address") or "").lower() == AGENCY_ADDRESS), None)
    if agency is None:
        report.problems.append(f"the server has no mailbox {AGENCY_ADDRESS} (run setup_demo.py for this workspace)")
    else:
        report.mailbox_id = str(agency["mailbox_id"])
        if agency.get("provider") != "local":
            report.problems.append(f"{AGENCY_ADDRESS} is a {agency.get('provider')!r} mailbox; the harness delivers into the local sandbox")
    report.problems.extend(_check_sandbox(api, options, report.mailbox_id))

    servers = {s.get("server_id"): s for s in api.json("/api/mcp/servers").get("servers") or []}
    for server_id in AGENCY_SERVERS:
        server = servers.get(server_id)
        if server is None:
            report.problems.append(f"the agency tool server {server_id!r} is not registered")
        elif not server.get("enabled") or not server.get("available_tool_count"):
            report.problems.append(
                f"the agency tool server {server_id!r} is not connected "
                f"({server.get('available_tool_count')}/{server.get('tool_count')} tools available)"
            )
    if "cms" in servers and servers["cms"].get("available_tool_count", 0) == 0:
        report.notes.append("the Content Hub (cms) is registered but not signed in — the workflow carries on without it")
    tools = {t.get("name"): t for t in api.json("/api/tools").get("tools") or []}
    missing = [name for name in REQUIRED_TOOLS if name not in tools or not tools[name].get("enabled", True)]
    if missing:
        report.problems.append(f"tools missing or disabled: {', '.join(missing)}")

    report.problems.extend(_check_workflow(api, options, report))
    try:
        report.pending_before = len(api.json("/api/conversations/pending-approvals").get("pending_approvals") or [])
    except ApiError:
        report.pending_before = 0
    if report.pending_before:
        report.notes.append(f"{report.pending_before} approval(s) from earlier runs are still pending (left untouched)")
    if not options.subject_tag:
        report.problems.extend(_subject_collisions(api, options))
    return report


def _check_sandbox(api: Api, options: EvalOptions, mailbox_id: str | None) -> list[str]:
    from automailic.drivers.local import LocalMailStore  # noqa: PLC0415

    root = options.local_mail_root
    mailbox = LocalMailStore(root).mailbox(AGENCY_ADDRESS)
    if not mailbox.exists():
        return [f"no sandbox mailbox for {AGENCY_ADDRESS} under {root} (is --home the server's workspace?)"]
    if mailbox_id is None:
        return []
    local_ids = {record["id"] for record in mailbox.records()}
    server_ids: set[str] = set()
    for folder in (None, options.quotes_folder, options.vendors_folder):
        try:
            rows = api.json(f"/api/mail/{mailbox_id}/messages", folder=folder, page_size=20).get("messages") or []
        except ApiError:
            continue
        server_ids.update(str(row.get("provider_message_id")) for row in rows)
    if server_ids and not server_ids & local_ids:
        return [f"--home {options.home} is not the sandbox this server reads (none of its messages are under {root})"]
    return []


def _check_workflow(api: Api, options: EvalOptions, report: Preflight) -> list[str]:
    problems: list[str] = []
    steps = [s for s in _program_steps(api) if s.get("enabled", True) and not s.get("dry_run")]
    classify = [s for s in steps if any(isinstance(a, dict) and "classify" in a for a in _actions(s))]
    quote = [s for s in steps if _moves_to(s, options.quotes_folder) and _settings(s).get("skills")]
    vendor = [s for s in steps if _moves_to(s, options.vendors_folder)]
    if not classify:
        problems.append("no live program step classifies incoming mail")
    if not quote:
        problems.append(f"the quote workflow isn't live: no program step moves mail to {options.quotes_folder} and starts a skill")
    if not vendor:
        problems.append(f"no program step files vendor notices in {options.vendors_folder}")
    skills = {str(s.get("skill_id")): s for s in api.json("/api/skills").get("skills") or []}
    wanted: list[str] = []
    for step in quote:
        settings = _settings(step)
        wanted.extend(str(skill) for skill in settings.get("skills") or [])
        if settings.get("model"):
            report.notes.append(f"step {step.get('name')!r} runs quotes on model {settings['model']!r} (not the workspace default)")
        if settings.get("replies") == "send" or settings.get("approval") == "auto" or "email.reply" in (settings.get("auto_approve_tools") or []):
            problems.append(
                f"step {step.get('name')!r} sends quote replies without approval; this harness evaluates replies "
                "awaiting approval (set replies back to approval first)"
            )
    for skill_id in wanted:
        if skill_id not in skills or not skills[skill_id].get("enabled", True):
            problems.append(f"the skill {skill_id!r} that the quote step starts is missing or disabled")
    names = [s.get("name") for s in [*classify, *quote, *vendor]]
    report.workflow_line = f"skill {', '.join(dict.fromkeys(wanted)) or '?'}; program steps {', '.join(repr(n) for n in dict.fromkeys(names))}"
    return problems


def _subject_collisions(api: Api, options: EvalOptions) -> list[str]:
    problems = []
    for key in options.inquiries:
        spec = INQUIRIES[key]
        sender = checks._email_address(spec["from"])
        rows = api.json("/api/conversations", participant=sender, limit=200).get("conversations") or []
        if any(re.sub(r"^(re|fwd?):\s*", "", str(r.get("subject") or ""), flags=re.I).strip().lower() == spec["subject"].lower() for r in rows):
            problems.append(
                f"{key}: a conversation with the same subject and sender exists, so --no-subject-tag would thread "
                "the new inquiry into it; drop --no-subject-tag"
            )
    return problems


# ======================================================================== the run


@dataclass
class Tracker:
    key: str
    expectation: checks.Expectation
    message_id: str
    subject: str
    provider_message_id: str
    delivered_at: datetime
    conversation_id: str | None = None
    picked_up_at: float | None = None  # monotonic
    last_event_at: float | None = None  # monotonic
    last_sequence: int | None = None
    events: list[dict[str, Any]] = field(default_factory=list)
    outcome: str | None = None
    outcome_detail: str = ""
    evidence: checks.Evidence | None = None
    results: list[checks.CheckResult] = field(default_factory=list)
    metrics: dict[str, Any] = field(default_factory=dict)
    timing: dict[str, float | None] = field(default_factory=dict)


@dataclass
class EvalRun:
    run_tag: str
    options: EvalOptions
    preflight: Preflight
    trackers: list[Tracker]
    started_at: datetime
    finished_at: datetime | None = None
    out_dir: Path | None = None
    totals: dict[str, Any] = field(default_factory=dict)

    @property
    def failed(self) -> bool:
        return any(r.status == checks.FAIL for t in self.trackers for r in t.results)


def new_run_tag(root: Path) -> str:
    tag = datetime.now().strftime("%Y%m%d-%H%M%S")
    return tag if not (root / tag).exists() else f"{tag}-{secrets.token_hex(2)}"


def deliver(options: EvalOptions, run_tag: str, expectations: dict[str, checks.Expectation]) -> list[Tracker]:
    """Drop each inquiry into the agency's sandbox Inbox exactly as send_inquiry.py does, with
    a run-tagged Message-ID (and subject) so reruns never collide."""
    from automailic.drivers.local import deliver_local_message  # noqa: PLC0415

    trackers = []
    for key in options.inquiries:
        message = build_message(key)
        domain = checks._email_address(INQUIRIES[key]["from"]).rsplit("@", 1)[-1]
        message_id = f"<eval.{run_tag}.{key}.{secrets.token_hex(3)}@{domain}>"
        message.replace_header("Message-ID", message_id)
        subject = INQUIRIES[key]["subject"] + (f" [eval {run_tag}]" if options.subject_tag else "")
        message.replace_header("Subject", subject)
        delivered_at = datetime.now(timezone.utc)
        # fresh=False keeps our Message-ID (fresh=True would mint a new one); the tag already
        # makes it unique, which is what fresh= is for.
        provider_id = deliver_local_message(options.local_mail_root, AGENCY_ADDRESS, message)
        trackers.append(Tracker(key, expectations[key], message_id, subject, provider_id, delivered_at))
    return trackers


def _new_events(api: Api, conversation_id: str, since: int | None) -> list[dict[str, Any]]:
    events: list[dict[str, Any]] = []
    while True:
        page = api.json(f"/api/conversations/{conversation_id}/events", since_sequence=since, limit=500).get("events") or []
        events.extend(page)
        if len(page) < 500:
            return events
        since = page[-1].get("sequence")


def observe(api: Api, mailbox_id: str, trackers: Sequence[Tracker], options: EvalOptions, echo: Callable[[str], None]) -> None:
    """Poll each inquiry's conversation until it comes to rest (see eval_checks.assess_outcome).
    Each inquiry's clock starts when the server picks it up — the server works through arriving
    mail one message at a time, so later inquiries wait their turn."""
    overall = options.overall_timeout or options.timeout * len(trackers) + 120
    deadline = time.monotonic() + overall
    last_progress = time.monotonic()
    done = 0
    errors: dict[str, str] = {}
    try:
        while True:
            pending = [t for t in trackers if t.outcome is None]
            if not pending:
                return
            now = time.monotonic()
            if now >= deadline:
                for t in pending:
                    t.outcome = "timeout" if t.conversation_id else "not_picked_up"
                    t.outcome_detail = f"overall limit of {overall:.0f}s reached"
                return
            for t in pending:
                try:
                    if t.conversation_id is None:
                        found = api.json(f"/api/mail/{mailbox_id}/messages/{t.provider_message_id}/conversation").get("conversation")
                        if not found:
                            continue
                        t.conversation_id, t.picked_up_at, t.last_event_at = found["conversation_id"], time.monotonic(), time.monotonic()
                        last_progress = time.monotonic()
                    fresh = _new_events(api, t.conversation_id, t.last_sequence)
                except ApiError as exc:  # a busy or restarting server: keep watching until the timeouts
                    if str(exc) != errors.get(t.key):
                        echo(f"  {t.key}: {exc} (still watching)")
                    errors[t.key] = str(exc)
                    continue
                if fresh:
                    t.events.extend(fresh)
                    t.last_sequence = fresh[-1].get("sequence") or t.last_sequence
                    t.last_event_at = last_progress = time.monotonic()
                now = time.monotonic()
                outcome, detail = checks.assess_outcome(
                    t.events,
                    since_pickup=now - (t.picked_up_at or now),
                    since_last_event=now - (t.last_event_at or now),
                    settle=options.settle,
                    timeout=options.timeout,
                )
                if outcome:
                    t.outcome, t.outcome_detail = outcome, detail
                    done += 1
                    took = now - (t.picked_up_at or now)
                    echo(f"  [{done}/{len(trackers)}] {t.key}: {checks.OUTCOMES.get(outcome, outcome)} ({took:.0f}s)")
            if time.monotonic() - last_progress > options.timeout:
                for t in trackers:
                    if t.outcome is None and t.conversation_id is None:
                        t.outcome, t.outcome_detail = "not_picked_up", f"the server did not ingest it within {options.timeout:.0f}s"
            time.sleep(options.poll)
    except KeyboardInterrupt:
        for t in trackers:
            if t.outcome is None:
                t.outcome, t.outcome_detail = "interrupted", "stopped by the operator"
        echo("  interrupted — scoring what was observed so far")


# ========================================================================= evidence


def _safe_name(name: str) -> str:
    return re.sub(r"[^\w.\- ()&,]+", "_", name).strip() or "file"


def _pdf_details(data: bytes) -> tuple[int | None, str | None, str | None]:
    """(pages, text, error) for a PDF — page count via the product's own helper, text via pypdf."""
    from automailic.mcp_runtime import pdf_page_count  # noqa: PLC0415

    pages = pdf_page_count(data)
    if not data.startswith(b"%PDF-") or not pages:
        return None, None, "not a readable PDF"
    try:
        from pypdf import PdfReader  # noqa: PLC0415

        reader = PdfReader(io.BytesIO(data))
        text = "\n".join(page.extract_text() or "" for page in reader.pages)
    except Exception as exc:  # noqa: BLE001 - a PDF we can count but not read still counts
        return pages, None, f"text extraction failed: {type(exc).__name__}"
    return pages, text, None


def _customer_replies(options: EvalOptions, t: Tracker) -> int | None:
    """Replies to this inquiry that reached the customer's sandbox inbox (None: no inbox)."""
    from automailic.drivers.local import LocalMailStore  # noqa: PLC0415

    if t.expectation.kind != "quote":
        return None
    mailbox = LocalMailStore(options.local_mail_root).mailbox(t.expectation.sender)
    if not mailbox.exists():
        return None
    ours = t.message_id.strip("<>").lower()
    count = 0
    for record in mailbox.records():
        refs = [record.get("in_reply_to") or "", *(record.get("references") or [])]
        if any(str(ref).strip("<>").lower() == ours for ref in refs):
            count += 1
    return count


def collect(api: Api, mailbox_id: str, t: Tracker, options: EvalOptions, out_dir: Path | None) -> checks.Evidence:
    if t.conversation_id:
        try:
            t.events.extend(_new_events(api, t.conversation_id, t.last_sequence))
        except ApiError:
            pass  # score what was observed
    folder = None
    try:
        detail = api.json(f"/api/mail/{mailbox_id}/messages/{t.provider_message_id}")
        message = detail.get("message") or {}
        folder = ((message.get("folders") or [None])[0]) or (message.get("provider_metadata") or {}).get("folder")
    except ApiError:
        pass
    reply = checks.proposed_reply(t.events)
    evidence_dir = out_dir / t.key if out_dir else None
    if evidence_dir and reply and reply.attachments:
        (evidence_dir / "attachments").mkdir(parents=True, exist_ok=True)
    for attachment in reply.attachments if reply else []:
        if not attachment.file_ref or not t.conversation_id:
            attachment.error = "no file_ref to download"
            continue
        try:
            data = api.bytes(
                f"/api/conversations/{t.conversation_id}/files/content", ref=attachment.file_ref, version=attachment.version
            )
        except ApiError as exc:
            attachment.error = f"download failed: {exc}"
            continue
        attachment.sha256_actual = hashlib.sha256(data).hexdigest()
        attachment.size_bytes = attachment.size_bytes or len(data)
        if attachment.is_pdf:
            attachment.pages, attachment.text, attachment.error = _pdf_details(data)
        if evidence_dir:
            (evidence_dir / "attachments" / _safe_name(attachment.filename)).write_bytes(data)
            if attachment.text:
                (evidence_dir / "attachments" / (_safe_name(attachment.filename) + ".txt")).write_text(attachment.text)
    return checks.Evidence(
        outcome=t.outcome or "timeout",
        outcome_detail=t.outcome_detail,
        folder=folder,
        classification=checks.classification_tags(t.events),
        reply=reply,
        events=t.events,
        customer_replies=_customer_replies(options, t),
    )


def _event_time(events: Sequence[dict[str, Any]], kind: str, predicate: Callable[[dict[str, Any]], bool] = lambda e: True) -> datetime | None:
    for event in events:
        if event.get("type") == kind and predicate(event):
            return checks._ts(event)
    return None


def timing(t: Tracker) -> dict[str, float | None]:
    received = _event_time(t.events, "email.received")
    email_requests = {row.get("request_id") for row in checks.email_approvals(t.events, pending_only=False)}
    ready = _event_time(t.events, "approval.requested", lambda e: (e.get("payload") or {}).get("request_id") in email_requests)
    last = checks._ts(t.events[-1]) if t.events else None

    def seconds(a: datetime | None, b: datetime | None) -> float | None:
        return round((b - a).total_seconds(), 1) if a and b else None

    return {
        "queue_wait_s": seconds(t.delivered_at, received),
        "to_approval_ready_s": seconds(received, ready),
        "since_delivery_s": seconds(t.delivered_at, ready),
        "to_last_event_s": seconds(received, last),
    }


# ============================================================================ report


def cost_bounds(metrics: dict[str, Any], options: EvalOptions) -> tuple[float, float] | None:
    """USD (low, high) for a quote's recorded tokens: exact (low == high) with the input/output
    split, a range between the two rates when only the combined total is recorded."""
    if options.price_in is None or options.price_out is None:
        return None
    tokens_in, tokens_out, total = metrics.get("tokens_input"), metrics.get("tokens_output"), metrics.get("tokens_total")
    if tokens_in is not None and tokens_out is not None:
        cost = (tokens_in * options.price_in + tokens_out * options.price_out) / 1e6
        return cost, cost
    if total:
        low, high = sorted((options.price_in, options.price_out))
        return total * low / 1e6, total * high / 1e6
    return None


def _cost(bounds: tuple[float, float] | None, options: EvalOptions) -> str:
    if options.price_in is None or options.price_out is None:
        return "n/a"
    if bounds is None:
        return "n/a (tokens not recorded)"
    low, high = bounds
    if abs(high - low) < 1e-12:
        return f"${low:,.4f}"
    return f"${low:,.4f}–${high:,.4f} (no input/output split)"


def _tokens(metrics: dict[str, Any]) -> str:
    if metrics.get("tokens_input") is not None and metrics.get("tokens_output") is not None:
        return f"{metrics['tokens_input']:,} in / {metrics['tokens_output']:,} out"
    if metrics.get("tokens_total"):
        return f"{metrics['tokens_total']:,} (in+out)"
    return "not recorded"


def _fmt_s(value: float | None) -> str:
    if value is None:
        return "–"
    return f"{value:.0f}s" if value < 120 else f"{value / 60:.1f}m"


def compute_totals(run: EvalRun) -> dict[str, Any]:
    statuses = [r.status for t in run.trackers for r in t.results]
    recorded = [t.metrics for t in run.trackers if t.metrics.get("tokens_total")]
    split = bool(recorded) and all(m.get("tokens_input") is not None for m in recorded)
    bounds = [b for b in (cost_bounds(m, run.options) for m in recorded) if b is not None]
    duration = (run.finished_at - run.started_at).total_seconds() if run.finished_at else None
    totals = {
        "inquiries": len(run.trackers),
        "clean_inquiries": sum(1 for t in run.trackers if t.results and all(r.status != checks.FAIL for r in t.results)),
        "checks_pass": statuses.count(checks.PASS),
        "checks_fail": statuses.count(checks.FAIL),
        "checks_na": statuses.count(checks.NA),
        "model_requests_est": sum(t.metrics.get("model_requests_est") or 0 for t in run.trackers),
        "tool_calls": sum(t.metrics.get("tool_calls") or 0 for t in run.trackers),
        "tokens_total": sum(m["tokens_total"] for m in recorded) if recorded else None,
        "tokens_input": sum(m["tokens_input"] for m in recorded) if split else None,
        "tokens_output": sum(m["tokens_output"] for m in recorded) if split else None,
        "tokens_recorded_for": len(recorded),
        "cost_usd": [round(sum(b[0] for b in bounds), 6), round(sum(b[1] for b in bounds), 6)] if bounds else None,
        "duration_s": round(duration, 1) if duration is not None else None,
    }
    totals["cost"] = _cost(tuple(totals["cost_usd"]) if totals["cost_usd"] else None, run.options)
    totals["tokens"] = _tokens(totals)
    return totals


TOKENS_NOTE = (
    "Tokens come from the agent runtime's run events (agent.checkpoint / agent.run_completed: input_tokens and "
    "output_tokens, cumulative per run across the approval pause). The program's classification call (one model "
    "call per inquiry) is not included — the classifier doesn't report usage. Cost = input x --price-in + output "
    "x --price-out; a server that records only the combined total gets a range, and 'not recorded' means the "
    "server predates usage recording for runs that pause at an approval. Model requests are estimated from the "
    "tool-call batches in the event log."
)


def write_outputs(run: EvalRun, out_dir: Path) -> tuple[Path, Path]:
    out_dir.mkdir(parents=True, exist_ok=True)
    for t in run.trackers:
        evidence_dir = out_dir / t.key
        evidence_dir.mkdir(parents=True, exist_ok=True)
        (evidence_dir / "events.json").write_text(json.dumps(t.events, indent=1, default=str))
        if t.evidence and t.evidence.reply:
            (evidence_dir / "reply.json").write_text(json.dumps(t.evidence.reply.to_dict(), indent=1, default=str))
    results = {
        "run_tag": run.run_tag,
        "started_at": run.started_at.isoformat(),
        "finished_at": run.finished_at.isoformat() if run.finished_at else None,
        "server": run.options.server,
        "model": run.preflight.model,
        "workflow": run.preflight.workflow_line,
        "options": {
            "inquiries": run.options.inquiries,
            "timeout_s": run.options.timeout,
            "settle_s": run.options.settle,
            "subject_tag": run.options.subject_tag,
            "price_in_per_mtok": run.options.price_in,
            "price_out_per_mtok": run.options.price_out,
        },
        "preflight_notes": run.preflight.notes,
        "inquiries": [
            {
                "key": t.key,
                "kind": t.expectation.kind,
                "from": t.expectation.sender,
                "subject": t.subject,
                "message_id": t.message_id,
                "provider_message_id": t.provider_message_id,
                "delivered_at": t.delivered_at.isoformat(),
                "conversation_id": t.conversation_id,
                "outcome": t.outcome,
                "outcome_label": checks.OUTCOMES.get(t.outcome or "", t.outcome),
                "outcome_detail": t.outcome_detail,
                "folder": t.evidence.folder if t.evidence else None,
                "classification": t.evidence.classification if t.evidence else [],
                "timing": t.timing,
                "usage": t.metrics,
                "reply": t.evidence.reply.to_dict() if t.evidence and t.evidence.reply else None,
                "checks": [r.to_dict() for r in t.results],
                "evidence_dir": t.key,
            }
            for t in run.trackers
        ],
        "totals": run.totals,
        "tokens_note": TOKENS_NOTE,
    }
    results_path = out_dir / "results.json"
    results_path.write_text(json.dumps(results, indent=2, default=str))
    report_path = out_dir / "report.md"
    report_path.write_text(render_report(run))
    return report_path, results_path


def _cell(status: str) -> str:
    return {checks.PASS: "pass", checks.FAIL: "**FAIL**", checks.NA: "n/a"}.get(status, status)


def render_report(run: EvalRun) -> str:
    totals = run.totals
    lines = [
        f"# Quote evaluation {run.run_tag}",
        "",
        f"- Server: {run.options.server} · mailbox {AGENCY_ADDRESS}",
        f"- Model: {run.preflight.model_line} (the workspace's configured model)",
        f"- Workflow: {run.preflight.workflow_line}",
        f"- Inquiries: {len(run.trackers)}, subject tag `[eval {run.run_tag}]`" if run.options.subject_tag else f"- Inquiries: {len(run.trackers)} (no subject tag)",
        f"- Started {run.started_at.astimezone().strftime('%Y-%m-%d %H:%M:%S')}, took {_fmt_s(totals.get('duration_s'))}",
        "",
        f"**Totals: {totals['checks_pass']} pass · {totals['checks_fail']} fail · {totals['checks_na']} n/a — "
        f"{totals['clean_inquiries']}/{totals['inquiries']} inquiries with no failures · "
        f"{totals['model_requests_est']} model requests (est.) · {totals['tool_calls']} tool calls · "
        f"tokens {totals['tokens']} · cost {totals['cost']}**",
        "",
        "## Summary",
        "",
        "| inquiry | outcome | " + " | ".join(SHORT[name] for name in checks.CHECKS) + " |",
        "|---|---|" + "---|" * len(checks.CHECKS),
    ]
    for t in run.trackers:
        by_name = {r.name: r.status for r in t.results}
        lines.append(
            f"| {t.key} | {checks.OUTCOMES.get(t.outcome or '', t.outcome)} | "
            + " | ".join(_cell(by_name.get(name, "")) for name in checks.CHECKS)
            + " |"
        )
    lines += [
        "",
        "## Time, model requests, tool calls, tokens",
        "",
        "| inquiry | queue wait | to approval-ready | model requests (est.) | tool calls | failed calls | tokens | cost |",
        "|---|---|---|---|---|---|---|---|",
    ]
    for t in run.trackers:
        m, tm = t.metrics, t.timing
        lines.append(
            f"| {t.key} | {_fmt_s(tm.get('queue_wait_s'))} | {_fmt_s(tm.get('to_approval_ready_s'))} | "
            f"{m.get('model_requests_est', 0)} | {m.get('tool_calls', 0)} | {m.get('tool_calls_failed', 0)} | "
            f"{_tokens(m)} | {_cost(cost_bounds(m, run.options), run.options)} |"
        )
    lines += [
        f"| **total** | | | {totals['model_requests_est']} | {totals['tool_calls']} | | "
        f"{totals['tokens']} | {totals['cost']} |",
        "",
        f"_{TOKENS_NOTE}_",
        "",
        "## Failures",
        "",
    ]
    failures = [(t, r) for t in run.trackers for r in t.results if r.status == checks.FAIL]
    if not failures:
        lines.append("None.")
    for t in run.trackers:
        failing = [r for r in t.results if r.status == checks.FAIL]
        if not failing:
            continue
        lines.append(f"### {t.key} — {checks.OUTCOMES.get(t.outcome or '', t.outcome)}")
        if t.outcome_detail:
            lines.append(f"_{t.outcome_detail}_")
        lines.append("")
        lines.extend(f"- **{r.name}**: {r.evidence}" for r in failing)
        lines.append("")
    lines += ["", "## Replies awaiting approval", ""]
    lines.append("These stay pending in the Attention queue — the harness never approves or denies anything.")
    lines.append("")
    for t in run.trackers:
        reply = t.evidence.reply if t.evidence else None
        if reply is None:
            continue
        lines.append(f"### {t.key}")
        lines.append(f"- To: {', '.join(reply.to)}{' · Cc: ' + ', '.join(reply.cc) if reply.cc else ''}")
        lines.append(f"- Subject: {reply.subject}")
        for a in reply.attachments:
            pages = f", {a.pages} pages" if a.pages else ""
            lines.append(f"- Attachment: {a.filename} (v{a.version}{pages}){' — ' + a.error if a.error else ''}")
        authored = reply.authored_html_text or reply.authored_plain_text
        lines.append("")
        lines.extend("> " + line for line in authored.splitlines()[:40])
        lines.append("")
    lines += ["## All checks", ""]
    for t in run.trackers:
        lines.append(f"### {t.key} — {checks.OUTCOMES.get(t.outcome or '', t.outcome)}")
        lines.append(f"conversation `{t.conversation_id}` · folder {t.evidence.folder if t.evidence else '?'} · "
                     f"classified {', '.join(t.evidence.classification) if t.evidence and t.evidence.classification else '?'} · "
                     f"models {', '.join(t.metrics.get('models') or []) or '–'}")
        lines.append("")
        lines.extend(f"- {_cell(r.status)} **{r.name}** — {r.evidence}" for r in t.results)
        lines.append("")
    lines += ["## What the checks mean", ""]
    lines.extend(f"- **{name}** ({SHORT[name]}): {text}" for name, text in checks.CHECKS.items())
    lines += [
        "",
        "Evidence per inquiry is next to this report: `<inquiry>/events.json` (the conversation's events), "
        "`<inquiry>/reply.json` (the approval preview) and `<inquiry>/attachments/` (the attached files, "
        "plus the text extracted from each PDF).",
        "",
    ]
    return "\n".join(lines)


def summary_lines(run: EvalRun, report_path: Path | None) -> list[str]:
    totals = run.totals
    lines = [f"Quote evaluation {run.run_tag} — {run.preflight.model_line}"]
    width = max(len(t.key) for t in run.trackers)
    for t in run.trackers:
        fails = [r.name for r in t.results if r.status == checks.FAIL]
        passes = sum(1 for r in t.results if r.status == checks.PASS)
        took = t.timing.get("to_approval_ready_s") or t.timing.get("to_last_event_s")
        verdict = f"{passes} pass, {len(fails)} FAIL: {', '.join(fails)}" if fails else f"{passes} pass"
        lines.append(f"  {t.key:<{width}}  {checks.OUTCOMES.get(t.outcome or '', t.outcome):<28} {_fmt_s(took):>6}  {verdict}")
    lines.append(
        f"Totals: {totals['checks_pass']} pass, {totals['checks_fail']} fail, {totals['checks_na']} n/a · "
        f"{totals['clean_inquiries']}/{totals['inquiries']} inquiries clean · {_fmt_s(totals['duration_s'])} · "
        f"{totals['model_requests_est']} model requests (est.), {totals['tool_calls']} tool calls · "
        f"tokens {totals['tokens']} · cost {totals['cost']}"
    )
    waiting = sum(1 for t in run.trackers if t.outcome == "reply_pending")
    if waiting:
        lines.append(f"{waiting} repl{'y is' if waiting == 1 else 'ies are'} waiting in the Attention queue — nothing was approved or denied.")
    if report_path:
        lines.append(f"Report: {report_path}")
    return lines


# ============================================================================== main


def run_evaluation(
    options: EvalOptions,
    *,
    allow_placeholder_model: bool = False,
    echo: Callable[[str], None] = print,
) -> tuple[Preflight, EvalRun | None]:
    """Preflight, then (with ``options.yes``) deliver, observe, collect, score and report.
    The run is None when preflight refused (``not preflight.ok``) or ``yes`` was not given."""
    unknown = [key for key in options.inquiries if key not in INQUIRIES]
    if unknown:
        raise ValueError(f"unknown inquiries: {', '.join(unknown)} (see --list)")
    api = Api(options.server, tenant=options.tenant)
    try:
        report = preflight(api, options, allow_placeholder_model=allow_placeholder_model)
        echo(f"Server:   {options.server}")
        echo(f"Model:    {report.model_line or '?'}")
        if report.workflow_line:
            echo(f"Workflow: {report.workflow_line}")
        for note in report.notes:
            echo(f"Note:     {note}")
        if not report.ok:
            for problem in report.problems:
                echo(f"REFUSED:  {problem}")
            return report, None
        count = len(options.inquiries)
        echo(
            f"This will make real model calls for {count} inquir{'y' if count == 1 else 'ies'} "
            f"({report.model_line}), billed to the API key stored in the workspace."
            + (" [scripted self-test: the stand-in model makes no real calls]" if allow_placeholder_model else "")
        )
        if not options.yes:
            echo("Nothing was delivered. Re-run with --yes to proceed.")
            return report, None
        assert report.mailbox_id is not None
        run_tag = new_run_tag(options.results_root)
        expectations = checks.default_expectations()
        context = checks.Context(
            leak_phrases=checks.default_leak_phrases(),
            fee_policy=checks.default_fee_policy(),
            quotes_folder=options.quotes_folder,
            vendors_folder=options.vendors_folder,
        )
        started = datetime.now(timezone.utc)
        trackers = deliver(options, run_tag, expectations)
        run = EvalRun(run_tag, options, report, trackers, started)
        echo(f"Delivered {count} inquir{'y' if count == 1 else 'ies'} (run {run_tag}); waiting for outcomes…")
        observe(api, report.mailbox_id, trackers, options, echo)
        out_dir = options.results_root / run_tag
        for t in trackers:
            t.evidence = collect(api, report.mailbox_id, t, options, out_dir)
            t.results = checks.score(t.expectation, t.evidence, context)
            t.metrics = checks.run_metrics(t.events)
            t.timing = timing(t)
        run.finished_at = datetime.now(timezone.utc)
        run.totals = compute_totals(run)
        run.out_dir = out_dir
        report_path, _ = write_outputs(run, out_dir)
        for line in summary_lines(run, report_path):
            echo(line)
        return report, run
    finally:
        api.close()


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("inquiries", nargs="*", metavar="INQUIRY", help="which inquiries (default: all six; see --list)")
    parser.add_argument("--yes", action="store_true", help="actually deliver the inquiries (real model calls)")
    parser.add_argument("--list", action="store_true", help="list the inquiries and exit")
    parser.add_argument("--server", default=DEFAULT_SERVER, help=f"the running demo server (default {DEFAULT_SERVER})")
    parser.add_argument("--home", default=DEFAULT_HOME, help=f"that server's workspace, for the sandbox mailbox (default {DEFAULT_HOME})")
    parser.add_argument("--tenant", default=None, help="X-Tenant-Id (default: the server's only tenant)")
    parser.add_argument("--timeout", type=float, default=600.0, help="seconds per inquiry once the server picks it up (default 600)")
    parser.add_argument("--overall-timeout", type=float, default=None, help="cap for the whole run (default: timeout x inquiries + 120)")
    parser.add_argument("--settle", type=float, default=10.0, help="quiet seconds before a run without a reply counts as finished (default 10)")
    parser.add_argument("--no-subject-tag", dest="subject_tag", action="store_false",
                        help="deliver subjects verbatim (refused if an earlier conversation has the same subject and sender)")
    parser.add_argument("--price-in", type=float, default=None, help="USD per 1M input tokens (with --price-out: report cost)")
    parser.add_argument("--price-out", type=float, default=None, help="USD per 1M output tokens")
    args = parser.parse_args(argv)
    if args.list:
        for key, spec in INQUIRIES.items():
            print(f"{key:22} {spec['from']:55} {spec['subject']}")
        return 0
    if (args.price_in is None) != (args.price_out is None):
        parser.error("--price-in and --price-out go together")
    options = EvalOptions(
        server=args.server,
        home=args.home,
        inquiries=list(dict.fromkeys(args.inquiries)) or list(INQUIRIES),
        tenant=args.tenant,
        timeout=args.timeout,
        overall_timeout=args.overall_timeout,
        settle=args.settle,
        subject_tag=args.subject_tag,
        yes=args.yes,
        price_in=args.price_in,
        price_out=args.price_out,
    )
    try:
        report, run = run_evaluation(options)
    except (ValueError, ApiError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    if not report.ok:
        return 2
    if run is None:
        return 0
    return 1 if run.failed else 0


if __name__ == "__main__":
    raise SystemExit(main())

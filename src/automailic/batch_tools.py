"""``mail.batch`` / ``mail.undo_batch`` / ``mail.batches``: act on a whole selection at once.

A selection (``mail.select``) is a snapshot of message ids. ``mail.batch`` moves, copies,
archives, trashes, spams, marks read/unread, stars/unstars, or unsubscribes from everything
in one, in bulk
IMAP commands (a few round trips for thousands of messages), behind ONE approval card that
says exactly what will happen. Every batch is logged with each message's new id (moves)
or prior flags, so ``mail.undo_batch`` can put things back. Unsubscribing cannot be undone
and only uses RFC 8058 one-click links; senders without one are reported, never guessed at.

The batch runs in chunks on the mailbox's bulk connection (a second IMAP connection where
there is one), so the inbox and the mail watcher stay usable meanwhile.
"""

from __future__ import annotations

import asyncio
import imaplib
import logging
import re
import time
from typing import Any, Literal

from pydantic import Field

from automailic.email import EmailConnectionError
from automailic.mail_catalog import MailCatalogService, bulk_driver
from automailic.tool_framework import (
    SKILL_GATED_TAG,
    ApprovalPreview,
    ToolCategory,
    ToolDefinition,
    ToolExecutionContext,
    ToolRegistry,
    ToolSource,
    ToolValidationError,
)
from automailic.tool_schema import ToolInput

logger = logging.getLogger(__name__)

BatchAction = Literal[
    "move", "copy", "archive", "trash", "spam", "mark_read", "mark_unread", "star", "unstar", "unsubscribe"
]
MOVE_ACTIONS = {"move", "archive", "trash", "spam"}
FLAG_ACTIONS = {
    "mark_read": {"read": True},
    "mark_unread": {"read": False},
    "star": {"starred": True},
    "unstar": {"starred": False},
}
# Messages per driver call: each call holds the mailbox connection, so other work
# (the inbox, the watcher) gets a turn between chunks.
CHUNK = 500
MAX_UNSUBSCRIBE_SENDERS = 300
_UNSUB_CONCURRENCY = 5
_URL_RE = re.compile(r"<\s*([^>\s]+)\s*>")


class MailBatchInput(ToolInput):
    selection_id: str = Field(description="The selection to act on, from mail.select.")
    action: BatchAction = Field(
        description=(
            "move (to `folder`) | copy (to `folder`; the messages also stay where they are) | "
            "archive (out of the inbox, kept) | trash | spam | mark_read | mark_unread | star | unstar | "
            "unsubscribe (RFC 8058 one-click, one request per sender; cannot be undone)."
        )
    )
    folder: str | None = Field(default=None, description="Target folder for move or copy (an existing folder name).")


class MailUndoInput(ToolInput):
    batch_id: str = Field(
        description="A batch id from mail.batch or mail.batches, or a plan id (plan_...) to undo every batch of an applied plan."
    )


class MailBatchesInput(ToolInput):
    limit: int = Field(default=10, ge=1, le=50)


def _unsubscribe_target(row: dict[str, Any]) -> str | None:
    """The https URL to one-click POST, if the row's headers offer one."""
    if not row.get("one_click"):
        return None
    for url in _URL_RE.findall(str(row.get("list_unsubscribe") or "")):
        if url.lower().startswith("https://"):
            return url
    return None


def _connection_lost(exc: BaseException) -> bool:
    """Whether ``exc`` means the mail connection itself broke (timed out, dropped, logged
    out), as opposed to the server refusing the command."""
    if isinstance(exc, (OSError, EmailConnectionError, imaplib.IMAP4.abort)):
        return True
    return isinstance(exc, imaplib.IMAP4.error) and "illegal in state" in str(exc)


def _sender_groups(rows: list[dict[str, Any]]) -> dict[str, list[dict[str, Any]]]:
    """Rows by mailing list (List-Id), else sender address; newest first within each."""
    groups: dict[str, list[dict[str, Any]]] = {}
    for row in rows:
        key = (row.get("list_id") or "").strip().lower() or str(row.get("from_address") or "")
        groups.setdefault(key, []).append(row)
    return groups


class BatchService:
    def __init__(self, catalog_service: MailCatalogService, driver_manager: Any, mailbox_resolver: Any) -> None:
        self._service = catalog_service
        self._catalog = catalog_service.catalog
        self._drivers = driver_manager
        self._resolver = mailbox_resolver
        # Set when plan tools are registered (plan_tools.PlanService): undo takes plan ids too.
        self.plans: Any = None

    # --- shared ---------------------------------------------------------------------

    async def _mailbox_id(self, context: ToolExecutionContext) -> str:
        return (await self._resolver.resolve_mailbox(context)).id

    async def _members(self, tenant_id: str, mailbox_id: str, selection_id: str) -> tuple[dict[str, Any], list[dict[str, Any]]]:
        try:
            meta, rows = await asyncio.to_thread(self._catalog.selection_members, tenant_id, selection_id)
        except KeyError:
            meta = None
        if meta is None or meta["mailbox_id"] != mailbox_id:
            raise ToolValidationError(f"no selection {selection_id!r}; make one with mail.select")
        return meta, rows

    async def driver(self, tenant_id: str, mailbox_id: str) -> Any:
        return await bulk_driver(self._drivers, tenant_id, mailbox_id)

    async def _folders(self, tenant_id: str, mailbox_id: str, driver: Any) -> dict[str, str | None]:
        special = getattr(driver, "special_folders", None)
        if special is not None:
            try:
                return await special(mailbox_id)
            except Exception:  # noqa: BLE001 - fall back to names below
                logger.warning("special_folders failed", exc_info=True)
        names = await driver.list_folders(mailbox_id)
        lowered = {str(n).lower(): str(n) for n in names}
        return {
            "archive": next((lowered[c] for c in ("archive", "[gmail]/all mail") if c in lowered), None),
            "spam": next((lowered[c] for c in ("[gmail]/spam", "junk", "junk email", "spam") if c in lowered), None),
            "trash": next((lowered[c] for c in ("[gmail]/trash", "trash", "deleted items", "deleted messages") if c in lowered), None),
            "all_mail": None,
        }

    async def _target(self, tenant_id: str, mailbox_id: str, driver: Any, action: str, folder: str | None) -> str | None:
        if action in ("move", "copy"):
            if not folder or not folder.strip():
                raise ToolValidationError(f"action={action} needs a `folder`")
            names = [str(n) for n in await driver.list_folders(mailbox_id)]
            match = next((n for n in names if n == folder.strip()), None) or next(
                (n for n in names if n.lower() == folder.strip().lower()), None
            )
            if match is None:
                raise ToolValidationError(f"no folder {folder!r}; existing folders: {', '.join(names[:40])}")
            return match
        if action in ("archive", "spam", "trash"):
            target = (await self._folders(tenant_id, mailbox_id, driver)).get(action)
            if not target:
                raise ToolValidationError(f"this mailbox has no {action} folder")
            return target
        return None

    # --- approval preview -----------------------------------------------------------

    async def preview(self, args: dict[str, Any], context: ToolExecutionContext) -> ApprovalPreview:
        params = MailBatchInput.model_validate(args)
        tenant_id = context.tenant_id
        mailbox_id = await self._mailbox_id(context)
        meta, rows = await self._members(tenant_id, mailbox_id, params.selection_id)
        if not rows:
            raise ToolValidationError(f"selection {meta['name']!r} has no messages left to act on")
        driver = await self.driver(tenant_id, mailbox_id)
        target = await self._target(tenant_id, mailbox_id, driver, params.action, params.folder)
        senders: dict[str, int] = {}
        for row in rows:
            senders[row["from_address"]] = senders.get(row["from_address"], 0) + 1
        top = sorted(senders.items(), key=lambda kv: -kv[1])[:8]
        count = len(rows)
        details = [{"label": "Selection", "value": f"{meta['name']} ({count:,} messages, {len(senders):,} senders)"}]
        if params.action == "unsubscribe":
            groups = _sender_groups(rows)
            one_click = [k for k, g in groups.items() if any(_unsubscribe_target(r) for r in g)]
            if len(one_click) > MAX_UNSUBSCRIBE_SENDERS:
                raise ToolValidationError(
                    f"{len(one_click)} senders have one-click links; unsubscribe from at most "
                    f"{MAX_UNSUBSCRIBE_SENDERS} per batch (narrow the selection)"
                )
            title = f"Unsubscribe from {len(one_click):,} senders"
            summary = [
                f"Sends one RFC 8058 one-click unsubscribe request to each of {len(one_click):,} senders "
                f"in “{meta['name']}”, using the link in their own List-Unsubscribe header.",
                f"{len(groups) - len(one_click):,} other senders have no one-click link and are skipped.",
                "Messages stay where they are. This cannot be undone.",
            ]
            hosts = sorted({re.sub(r"^https://([^/]+).*$", r"\1", u) for g in groups.values() for r in g if (u := _unsubscribe_target(r))})
            details.append({"label": "Link hosts", "value": ", ".join(hosts[:15]) + (" …" if len(hosts) > 15 else "")})
        else:
            verb = {
                "move": f"Move {count:,} messages to {target}",
                "copy": f"Copy {count:,} messages to {target}",
                "archive": f"Archive {count:,} messages",
                "trash": f"Move {count:,} messages to Trash",
                "spam": f"Move {count:,} messages to Spam",
                "mark_read": f"Mark {count:,} messages read",
                "mark_unread": f"Mark {count:,} messages unread",
                "star": f"Star {count:,} messages",
                "unstar": f"Unstar {count:,} messages",
            }[params.action]
            title = verb
            summary = [f"{verb} from “{meta['name']}”.", "Can be undone with mail.undo_batch."]
            if params.action == "archive":
                summary.insert(1, f"Archived mail leaves the inbox and stays in {target}.")
            if params.action == "spam":
                summary.insert(1, "The provider may learn from this and treat these senders as spam later.")
            if params.action == "trash":
                summary.insert(1, f"They go to {target}; many providers (Gmail included) empty it after 30 days.")
            if params.action == "copy":
                summary.insert(1, f"The messages stay where they are and also appear in {target}.")
            if target:
                details.append({"label": "To", "value": target})
        details.append({"label": "Top senders", "value": "; ".join(f"{s} ({n})" for s, n in top)})
        pinned = {"selection_id": params.selection_id, "action": params.action}
        if params.action in ("move", "copy"):
            pinned["folder"] = target
        return ApprovalPreview(
            preview={"kind": "summary", "title": title, "summary": summary, "details": details},
            description=title,
            arguments=pinned,
        )

    # --- run ------------------------------------------------------------------------

    async def run(self, args: dict[str, Any], context: ToolExecutionContext) -> dict[str, Any]:
        params = MailBatchInput.model_validate(args)
        mailbox_id = await self._mailbox_id(context)
        return await self.execute(context.tenant_id, mailbox_id, params.selection_id, params.action, params.folder)

    async def execute(
        self, tenant_id: str, mailbox_id: str, selection_id: str, action: str, folder: str | None = None
    ) -> dict[str, Any]:
        """Carry out one batch action (already approved) and log it for undo."""
        meta, rows = await self._members(tenant_id, mailbox_id, selection_id)
        driver = await self.driver(tenant_id, mailbox_id)
        target = await self._target(tenant_id, mailbox_id, driver, action, folder)
        batch_id = await asyncio.to_thread(
            self._catalog.start_batch, tenant_id, mailbox_id,
            selection_id=selection_id, action=action, target=target,
        )
        started = time.monotonic()
        try:
            if action in MOVE_ACTIONS:
                report = await self._run_move(tenant_id, mailbox_id, driver, batch_id, rows, target or "")
            elif action == "copy":
                report = await self._run_copy(tenant_id, mailbox_id, driver, batch_id, rows, target or "")
            elif action in FLAG_ACTIONS:
                report = await self._run_flags(tenant_id, mailbox_id, driver, batch_id, rows, FLAG_ACTIONS[action])
            else:
                report = await self._run_unsubscribe(tenant_id, batch_id, rows)
        except Exception as exc:
            logger.exception("batch %s failed", batch_id)
            await asyncio.to_thread(
                self._catalog.finish_batch, tenant_id, batch_id,
                status="failed", report={"error": str(exc), "summary": f"failed: {exc}"},
            )
            raise
        report["seconds"] = round(time.monotonic() - started, 1)
        report["summary"] = self._summary(action, target, report)
        await asyncio.to_thread(self._catalog.finish_batch, tenant_id, batch_id, status="done", report=report)
        return {"batch_id": batch_id, "selection": meta["name"], "action": action, "target": target, **report,
                "undo": "mail.undo_batch" if action != "unsubscribe" else None}

    @staticmethod
    def _summary(action: str, target: str | None, report: dict[str, Any]) -> str:
        if action == "unsubscribe":
            return f"unsubscribed from {report['unsubscribed']} senders ({report['failed']} failed, {report['no_one_click']} without a one-click link)"
        if action in MOVE_ACTIONS:
            return f"{action}: moved {report['done']} messages to {target}"
        if action == "copy":
            return f"copy: copied {report['done']} messages to {target}"
        return f"{action}: {report['done']} messages"

    async def _run_move(self, tenant_id: str, mailbox_id: str, driver: Any, batch_id: str, rows: list[dict[str, Any]], target: str) -> dict[str, Any]:
        ids = [r["provider_message_id"] for r in rows if r["folder"] != target]
        mapped = getattr(driver, "move_messages_mapped", None)
        done = 0
        for start in range(0, len(ids), CHUNK):
            chunk = ids[start : start + CHUNK]
            if mapped is not None:
                mapping = await mapped(mailbox_id, chunk, target)
            else:
                mapping = {}
                for pid in chunk:
                    await driver.move_message(mailbox_id, pid, target)
                    mapping[pid] = None
            await asyncio.to_thread(
                self._catalog.record_batch_items, tenant_id, batch_id, [(old, new, None) for old, new in mapping.items()]
            )
            await asyncio.to_thread(self._catalog.forget_messages, tenant_id, mailbox_id, list(mapping))
            done += len(mapping)
        await asyncio.to_thread(self._catalog.mark_stale, tenant_id, mailbox_id, [target])
        return {"done": done, "skipped_already_there": len(rows) - len(ids)}

    async def _run_copy(
        self, tenant_id: str, mailbox_id: str, driver: Any, batch_id: str, rows: list[dict[str, Any]], target: str
    ) -> dict[str, Any]:
        ids = [r["provider_message_id"] for r in rows if r["folder"] != target]
        bulk = getattr(driver, "copy_messages_mapped", None)
        done = 0
        for start in range(0, len(ids), CHUNK):
            chunk = ids[start : start + CHUNK]
            if bulk is not None:
                mapping = await bulk(mailbox_id, chunk, target)
            else:
                mapping = {pid: await driver.copy_message(mailbox_id, pid, target) for pid in chunk}
            await asyncio.to_thread(
                self._catalog.record_batch_items, tenant_id, batch_id, [(old, new, None) for old, new in mapping.items()]
            )
            done += len(mapping)
        await asyncio.to_thread(self._catalog.mark_stale, tenant_id, mailbox_id, [target])
        return {"done": done, "skipped_already_there": len(rows) - len(ids)}

    async def _run_flags(self, tenant_id: str, mailbox_id: str, driver: Any, batch_id: str, rows: list[dict[str, Any]], flags: dict[str, bool]) -> dict[str, Any]:
        ids = [r["provider_message_id"] for r in rows]
        bulk_get = getattr(driver, "get_flags_bulk", None)
        bulk_set = getattr(driver, "set_flags_bulk", None)
        done = 0
        for start in range(0, len(ids), CHUNK * 4):
            chunk = ids[start : start + CHUNK * 4]
            prior: dict[str, Any] | None = None
            for attempt in (1, 2):
                try:
                    if prior is None:
                        if bulk_get is not None:
                            prior = await bulk_get(mailbox_id, chunk)
                        else:
                            prior = {pid: await driver.get_flags(mailbox_id, pid) for pid in chunk}
                    # Only messages whose flag actually changes are touched (and undone).
                    changing = [pid for pid in chunk if pid in prior and any(prior[pid].get(k) != v for k, v in flags.items())]
                    if changing:
                        if bulk_set is not None:
                            await bulk_set(mailbox_id, changing, flags)
                        else:
                            for pid in changing:
                                await driver.set_flags(mailbox_id, pid, flags)
                    break
                except Exception as exc:
                    # Setting a flag twice is harmless, so a chunk cut off by a dropped or
                    # timed-out connection is retried once on a fresh one (the flags read
                    # before the failure are kept, so undo still restores them).
                    if attempt == 2 or not _connection_lost(exc):
                        raise
                    logger.warning("batch %s: connection lost mid-chunk; retrying on a new one", batch_id, exc_info=True)
                    driver = await self.driver(tenant_id, mailbox_id)
                    bulk_get = getattr(driver, "get_flags_bulk", None)
                    bulk_set = getattr(driver, "set_flags_bulk", None)
            if changing:
                await asyncio.to_thread(
                    self._catalog.record_batch_items, tenant_id, batch_id,
                    [(pid, None, {k: prior[pid].get(k) for k in flags}) for pid in changing],
                )
                if "read" in flags:
                    await asyncio.to_thread(self._catalog.set_read, tenant_id, mailbox_id, changing, flags["read"])
            done += len(changing)
        return {"done": done, "unchanged": len(ids) - done}

    async def _run_unsubscribe(self, tenant_id: str, batch_id: str, rows: list[dict[str, Any]]) -> dict[str, Any]:
        from automailic.url_tools import call_url  # noqa: PLC0415

        groups = _sender_groups(rows)
        jobs: list[tuple[str, dict[str, Any], str]] = []
        no_link: list[str] = []
        for key, group in groups.items():
            row = next((r for r in group if _unsubscribe_target(r)), None)
            if row is None:
                no_link.append(key)
            else:
                jobs.append((key, row, _unsubscribe_target(row) or ""))
        jobs = jobs[:MAX_UNSUBSCRIBE_SENDERS]
        gate = asyncio.Semaphore(_UNSUB_CONCURRENCY)
        results: list[dict[str, Any]] = []

        async def one(key: str, row: dict[str, Any], url: str) -> None:
            async with gate:
                outcome = await call_url({"url": url, "method": "post_one_click"}, None)  # type: ignore[arg-type]
            results.append({
                "sender": key, "ok": bool(outcome.get("ok")),
                "status_code": outcome.get("status_code"), "error": outcome.get("error"),
                "messages": len(groups[key]), "id": row["provider_message_id"],
            })

        await asyncio.gather(*(one(*job) for job in jobs))
        await asyncio.to_thread(
            self._catalog.record_batch_items, tenant_id, batch_id,
            [(r["id"], None, {k: r[k] for k in ("sender", "ok", "status_code", "error")}) for r in results],
        )
        failed = [r for r in results if not r["ok"]]
        return {
            "unsubscribed": len(results) - len(failed),
            "failed": len(failed),
            "failures": [{k: r[k] for k in ("sender", "status_code", "error")} for r in failed][:30],
            "no_one_click": len(no_link),
            "senders_without_one_click": no_link[:30],
            "note": "Mail already received stays where it is; archive the selection too if you want it out of the inbox.",
        }

    # --- undo -----------------------------------------------------------------------

    async def undo_preview(self, args: dict[str, Any], context: ToolExecutionContext) -> ApprovalPreview:
        params = MailUndoInput.model_validate(args)
        if params.batch_id.startswith("plan_") and self.plans is not None:
            return await self.plans.undo_preview(params.batch_id, context)
        record = await self._batch(context, params.batch_id)
        items = await asyncio.to_thread(self._catalog.batch_items, context.tenant_id, params.batch_id)
        title = f"Undo {record['action']} of {len(items):,} messages"
        summary = [f"Reverses batch {params.batch_id}: {(record['report'] or {}).get('summary') or record['action']}."]
        if record["action"] == "copy":
            summary.append(f"Takes the {len(items):,} copies back out of {record['target']}; the originals stay.")
        elif record["action"] in MOVE_ACTIONS:
            missing = sum(1 for i in items if not i["new_id"])
            summary.append(f"Puts {len(items) - missing:,} messages back where they were.")
            if missing:
                summary.append(f"{missing:,} can't be located (the server gave no new id) and stay where they are.")
        else:
            summary.append("Restores each message's previous flags.")
        return ApprovalPreview(preview={"kind": "summary", "title": title, "summary": summary}, description=title,
                               arguments={"batch_id": params.batch_id})

    async def _batch(self, context: ToolExecutionContext, batch_id: str) -> dict[str, Any]:
        mailbox_id = await self._mailbox_id(context)
        try:
            record = await asyncio.to_thread(self._catalog.batch, context.tenant_id, batch_id)
        except KeyError:
            record = None
        if record is None or record["mailbox_id"] != mailbox_id:
            raise ToolValidationError(f"no batch {batch_id!r}; see mail.batches")
        if record["action"] == "unsubscribe":
            raise ToolValidationError("an unsubscribe can't be undone; re-subscribe on the sender's site")
        if record["status"] != "done":
            raise ToolValidationError(f"batch {batch_id} is {record['status']}, not undoable")
        return record

    async def undo(self, args: dict[str, Any], context: ToolExecutionContext) -> dict[str, Any]:
        params = MailUndoInput.model_validate(args)
        if params.batch_id.startswith("plan_") and self.plans is not None:
            return await self.plans.undo(params.batch_id, context)
        record = await self._batch(context, params.batch_id)
        return await self.undo_batch(context.tenant_id, await self._mailbox_id(context), record)

    async def undo_batch(self, tenant_id: str, mailbox_id: str, record: dict[str, Any]) -> dict[str, Any]:
        """Reverse one finished batch (already approved)."""
        batch_id = record["id"]
        items = await asyncio.to_thread(self._catalog.batch_items, tenant_id, batch_id)
        driver = await self.driver(tenant_id, mailbox_id)
        restored = 0
        missing = 0
        if record["action"] == "copy":
            # A copy is taken back out of the folder: on Gmail by dropping the label (moving
            # the copy to All Mail), elsewhere by moving the copy to Trash.
            folders = await self._folders(tenant_id, mailbox_id, driver)
            gmail = await _is_gmail(driver, mailbox_id)
            away = folders.get("all_mail") if gmail else folders.get("trash")
            copies = [item["new_id"] for item in items if item["new_id"]]
            missing = len(items) - len(copies)
            mapped = getattr(driver, "move_messages_mapped", None)
            if away and copies:
                for start in range(0, len(copies), CHUNK):
                    chunk = copies[start : start + CHUNK]
                    if mapped is not None:
                        restored += len(await mapped(mailbox_id, chunk, away))
                    else:
                        for pid in chunk:
                            await driver.move_message(mailbox_id, pid, away)
                            restored += 1
            else:
                missing = len(items)
            await asyncio.to_thread(self._catalog.mark_stale, tenant_id, mailbox_id, [record["target"]])
        elif record["action"] in MOVE_ACTIONS:
            back: dict[str, list[str]] = {}
            for item in items:
                if not item["new_id"]:
                    missing += 1
                    continue
                back.setdefault(item["id"].rsplit(":", 1)[0], []).append(item["new_id"])
            mapped = getattr(driver, "move_messages_mapped", None)
            for folder, ids in back.items():
                for start in range(0, len(ids), CHUNK):
                    chunk = ids[start : start + CHUNK]
                    if mapped is not None:
                        restored += len(await mapped(mailbox_id, chunk, folder))
                    else:
                        for pid in chunk:
                            await driver.move_message(mailbox_id, pid, folder)
                            restored += 1
            await asyncio.to_thread(self._catalog.mark_stale, tenant_id, mailbox_id, [*back, record["target"]])
        else:
            want: dict[tuple[str, bool], list[str]] = {}
            for item in items:
                for flag, value in (item["prior"] or {}).items():
                    if value is not None:
                        want.setdefault((flag, bool(value)), []).append(item["id"])
            bulk_set = getattr(driver, "set_flags_bulk", None)
            for (flag, value), ids in want.items():
                for start in range(0, len(ids), CHUNK * 4):
                    chunk = ids[start : start + CHUNK * 4]
                    if bulk_set is not None:
                        await bulk_set(mailbox_id, chunk, {flag: value})
                    else:
                        for pid in chunk:
                            await driver.set_flags(mailbox_id, pid, {flag: value})
                    if flag == "read":
                        await asyncio.to_thread(self._catalog.set_read, tenant_id, mailbox_id, chunk, value)
            restored = len(items)
        report = dict(record["report"] or {})
        report["undone"] = {"restored": restored, "missing": missing}
        await asyncio.to_thread(self._catalog.finish_batch, tenant_id, batch_id, status="undone", report=report)
        return {"batch_id": batch_id, "restored": restored, "not_located": missing}

    async def batches(self, args: dict[str, Any], context: ToolExecutionContext) -> dict[str, Any]:
        params = MailBatchesInput.model_validate(args)
        mailbox_id = await self._mailbox_id(context)
        rows = await asyncio.to_thread(self._catalog.list_batches, context.tenant_id, mailbox_id, limit=params.limit)
        return {"batches": rows}


async def _is_gmail(driver: Any, mailbox_id: str) -> bool:
    check = getattr(driver, "is_gmail", None)
    if check is None:
        return False
    try:
        return bool(await check(mailbox_id))
    except Exception:  # noqa: BLE001
        return False


async def register_batch_tools(
    tool_registry: ToolRegistry,
    tenant_id: str,
    service: BatchService,
    *,
    persist: bool = False,
) -> list[ToolDefinition]:
    """Register the batch tools, skill-gated behind ``builtin.inbox_triage``."""
    writes = {
        "tenant_id": tenant_id,
        "requires": ["mailbox"],
        "source": ToolSource.BUILTIN,
        "category": ToolCategory.EMAIL_ACTIONS,
        "side_effects": True,
        "requires_approval": True,
        "tags": [SKILL_GATED_TAG],
        # Thousands of messages in 500-message chunks, or a few hundred unsubscribe requests.
        "timeout_seconds": 1800.0,
    }
    definitions: list[tuple[ToolDefinition, Any, type[ToolInput]]] = [
        (
            ToolDefinition(
                id="builtin_mail_batch",
                name="mail.batch",
                description=(
                    "Act on EVERY message in a selection (from mail.select) at once: move or copy to a "
                    "folder, archive, trash, spam, mark_read, mark_unread, star, unstar, or unsubscribe (one RFC 8058 "
                    "one-click request per sender; senders without one are reported, not guessed at). "
                    "The user approves one card showing the count, senders and destination. Returns a "
                    "batch_id; moves and flag changes can be reversed with mail.undo_batch, unsubscribes "
                    "cannot."
                ),
                approval_preview=service.preview,
                **writes,
            ),
            service.run,
            MailBatchInput,
        ),
        (
            ToolDefinition(
                id="builtin_mail_undo_batch",
                name="mail.undo_batch",
                description=(
                    "Reverse a mail.batch (moved messages go back to the folder they came from, copies "
                    "are taken back out, flags return to what they were), or every batch of an applied "
                    "plan given its plan_ id. Not for unsubscribes. The user approves one card."
                ),
                approval_preview=service.undo_preview,
                **writes,
            ),
            service.undo,
            MailUndoInput,
        ),
        (
            ToolDefinition(
                id="builtin_mail_batches",
                name="mail.batches",
                description="Recent batches on this mailbox (newest first): id, action, target, status, summary. Read-only.",
                tenant_id=tenant_id,
                requires=["mailbox"],
                source=ToolSource.BUILTIN,
                category=ToolCategory.MEDIA_READING,
                side_effects=False,
                tags=[SKILL_GATED_TAG],
            ),
            service.batches,
            MailBatchesInput,
        ),
    ]
    registered: list[ToolDefinition] = []
    for definition, handler, input_model in definitions:
        registered.append(
            await tool_registry.register_tool(definition, handler, input_model=input_model, persist=persist)
        )
    return registered

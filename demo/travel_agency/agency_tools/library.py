"""The shared cloud drive's contents: a generated marketing library + user files.

Library documents (resort spotlights, offer flyers, guides, terms, logo) are
rendered on first access and cached; anything saved into the drive (quotes filed
by the design tool, uploads) lives under ``state_dir("drive", "files")``.
"""

from __future__ import annotations

import hashlib
import io
import mimetypes
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable

from .common import state_dir
from .documents import render_first_timer_guide, render_offer_flyer, render_spotlight, render_terms
from .illustrations import logo
from .pricing import OFFERS, RESORTS


@dataclass(frozen=True)
class LibraryEntry:
    file_id: str
    path: str  # drive path, e.g. "/Resort Spotlights/Polynesian Village Resort - Resort Spotlight.pdf"
    description: str
    tags: tuple[str, ...]
    build: Callable[[], bytes]

    @property
    def name(self) -> str:
        return self.path.rsplit("/", 1)[-1]

    @property
    def mime_type(self) -> str:
        return mimetypes.guess_type(self.name)[0] or "application/octet-stream"


def _short_resort_name(resort_name: str) -> str:
    return resort_name.replace("Disney's ", "").replace("–", "-")


def _logo_png() -> bytes:
    buffer = io.BytesIO()
    logo(512).save(buffer, format="PNG")
    return buffer.getvalue()


def _catalog() -> list[LibraryEntry]:
    entries: list[LibraryEntry] = []
    for resort_id, resort in RESORTS.items():
        short = _short_resort_name(resort["name"])
        entries.append(
            LibraryEntry(
                file_id=f"lib-spotlight-{resort_id}",
                path=f"/Resort Spotlights/{short} - Resort Spotlight.pdf",
                description=f"One-page client-ready spotlight for {resort['name']} ({resort['tier']} resort): artwork, highlights, transportation, room types.",
                tags=("resort", "spotlight", "brochure", resort["tier"], resort_id),
                build=lambda rid=resort_id: render_spotlight(rid).to_pdf(),
            )
        )
    for offer in OFFERS:
        entries.append(
            LibraryEntry(
                file_id=f"lib-offer-{offer['id'].lower()}",
                path=f"/Promotions/{offer['title'].split(' — ')[0]} {offer['stay_from'][:4]} - Flyer.pdf",
                description=f"Promotional flyer: {offer['title']} (stays {offer['stay_from']} to {offer['stay_to']}, book by {offer['book_by']}).",
                tags=("promotion", "offer", "flyer", offer["id"], *offer["tiers"]),
                build=lambda oid=offer["id"]: render_offer_flyer(oid).to_pdf(),
            )
        )
    entries.extend(
        [
            LibraryEntry(
                file_id="lib-guide-first-timers",
                path="/Guides/First-Timers Guide to Walt Disney World.pdf",
                description="Client-ready guide for first-time families: parks, hopper vs base, Lightning Lane, dining plan math, when to go.",
                tags=("guide", "first-time", "family"),
                build=lambda: render_first_timer_guide().to_pdf(),
            ),
            LibraryEntry(
                file_id="lib-policy-terms",
                path="/Policies/Booking Terms and Planning Fee.pdf",
                description="The agency's booking terms: planning fee, deposits and payments, changes and cancellations, travel protection.",
                tags=("policy", "terms", "fee"),
                build=lambda: render_terms().to_pdf(),
            ),
            LibraryEntry(
                file_id="lib-brand-logo",
                path="/Brand/Castle and Compass logo.png",
                description="Agency logo (compass rose roundel), PNG.",
                tags=("brand", "logo"),
                build=_logo_png,
            ),
        ]
    )
    return entries


CATALOG = {entry.file_id: entry for entry in _catalog()}


@dataclass
class DriveFile:
    file_id: str
    path: str
    name: str
    mime_type: str
    size_bytes: int
    modified: str
    description: str
    tags: list[str]
    source: str  # "library" | "user"

    def listing(self) -> dict:
        return {
            "file_id": self.file_id,
            "name": self.name,
            "path": self.path,
            "mime_type": self.mime_type,
            "size_bytes": self.size_bytes,
            "modified": self.modified,
            "description": self.description,
            "tags": self.tags,
        }


def _library_bytes(entry: LibraryEntry) -> bytes:
    cache = state_dir("drive", "library-cache") / f"{entry.file_id}{Path(entry.name).suffix}"
    if not cache.exists():
        cache.write_bytes(entry.build())
    return cache.read_bytes()


def _user_root() -> Path:
    return state_dir("drive", "files")


def _user_file_id(relative: str) -> str:
    return "usr-" + hashlib.sha1(relative.encode("utf-8")).hexdigest()[:12]


def all_files() -> list[DriveFile]:
    files: list[DriveFile] = []
    for entry in CATALOG.values():
        data = _library_bytes(entry)
        files.append(
            DriveFile(entry.file_id, entry.path, entry.name, entry.mime_type, len(data), "2026-09-01T09:00:00Z", entry.description, list(entry.tags), "library")
        )
    root = _user_root()
    for path in sorted(root.rglob("*")):
        if not path.is_file() or path.name.startswith("."):
            continue
        relative = path.relative_to(root).as_posix()
        stat = path.stat()
        files.append(
            DriveFile(
                _user_file_id(relative),
                "/" + relative,
                path.name,
                mimetypes.guess_type(path.name)[0] or "application/octet-stream",
                stat.st_size,
                datetime.fromtimestamp(stat.st_mtime, tz=timezone.utc).isoformat(timespec="seconds"),
                "Saved by the team",
                ["client-file"] if relative.startswith("Clients/") else [],
                "user",
            )
        )
    return files


def read_file(file_id: str) -> tuple[DriveFile, bytes]:
    for item in all_files():
        if item.file_id == file_id:
            if item.source == "library":
                return item, _library_bytes(CATALOG[file_id])
            return item, (_user_root() / item.path.lstrip("/")).read_bytes()
    raise ValueError(f"no file with id {file_id!r}; use search_files or list_folder")


def save_user_file(folder: str, filename: str, data: bytes) -> DriveFile:
    parts = [part for part in folder.strip("/").split("/") if part not in ("", ".", "..")]
    safe_name = Path(filename).name
    if not safe_name or safe_name.startswith("."):
        raise ValueError("invalid filename")
    target_dir = _user_root().joinpath(*parts)
    target_dir.mkdir(parents=True, exist_ok=True)
    (target_dir / safe_name).write_bytes(data)
    relative = "/".join([*parts, safe_name])
    return next(item for item in all_files() if item.file_id == _user_file_id(relative))

"""Local-disk sandboxing for the bridge clients (MCP server + CLI).

Files only move between automailic and the machine inside an explicit sandbox:

* **Downloads** land inside the project directory (default ``./automailic-files/…``) or another
  allowed root — never elsewhere, never into a hidden directory.
* **Uploads** (``upload_file``, ``complete_task``) read only regular files inside an allowed
  root, and never dotfiles / hidden directories (``.env``, ``.ssh``, ``.git``, ``.aws`` …) or
  files that look like keys and credentials — so an injected instruction can't talk the
  client into shipping ``~/.ssh/id_rsa`` into a conversation.

Allowed roots: the project directory (``AUTOMAILIC_PROJECT_DIR`` → ``CLAUDE_PROJECT_DIR`` → the
process cwd, which is where Claude Code starts MCP servers), any MCP client roots, and extra
directories listed in ``AUTOMAILIC_MCP_ALLOWED_DIRS`` (``os.pathsep``-separated).
"""

from __future__ import annotations

import fnmatch
import os
import re
import unicodedata
from collections.abc import Iterable
from pathlib import Path

DOWNLOAD_DIRNAME = "automailic-files"
MAX_UPLOAD_BYTES = 25 * 1024 * 1024

# Names that must never leave the machine, even inside an allowed root.
_SECRET_NAME_PATTERNS = (
    "id_rsa*",
    "id_dsa*",
    "id_ecdsa*",
    "id_ed25519*",
    "*.pem",
    "*.key",
    "*.p12",
    "*.pfx",
    "*.jks",
    "*.keystore",
    "*.kdbx",
    "*.keychain",
    "*.keychain-db",
    "*.ovpn",
    "credentials",
    "credentials.*",
    "client_secret*",
    "*secret*.json",
    "*secrets.*",
    "*token*.json",
    "authorized_keys",
    "known_hosts",
    "*.sqlite",
    "*.db",
)
# Kept as they are: letters and digits of any script (after NFC, so "García" stays "García"),
# the combining marks some scripts need, and a little punctuation. Everything else, including
# path separators, control and invisible formatting characters such as a right-to-left override
# that could disguise an extension, becomes "_".
_FILENAME_PUNCTUATION = frozenset("._ ()+,=@-")
_MAX_FILENAME_BYTES = 150


def _filename_char(char: str) -> str:
    if char in _FILENAME_PUNCTUATION or unicodedata.category(char)[0] in {"L", "N", "M"}:
        return char
    return "_"


class PathPolicyError(ValueError):
    """A local path the sandbox refuses; the message says why (safe to show)."""


def project_dir() -> Path:
    for name in ("AUTOMAILIC_PROJECT_DIR", "CLAUDE_PROJECT_DIR"):
        value = os.environ.get(name, "").strip()
        if value:
            return Path(value).expanduser().resolve()
    return Path.cwd().resolve()


def safe_filename(name: str, *, fallback: str = "file") -> str:
    """A single, visible, portable path segment derived from ``name``."""
    leaf = str(name or "").replace("\\", "/").rsplit("/", 1)[-1].strip()
    leaf = "".join(_filename_char(char) for char in unicodedata.normalize("NFC", leaf)).strip(" .")
    if not leaf:
        leaf = fallback
    if leaf.startswith("."):
        leaf = "_" + leaf.lstrip(".")
    # File systems count bytes, not characters: keep the name short in UTF-8 without cutting a
    # character in half.
    while len(leaf.encode("utf-8")) > _MAX_FILENAME_BYTES:
        leaf = leaf[:-1]
    return leaf


def _looks_secret(name: str) -> bool:
    lowered = name.lower()
    return any(fnmatch.fnmatch(lowered, pattern) for pattern in _SECRET_NAME_PATTERNS)


class LocalFilePolicy:
    def __init__(self, roots: Iterable[Path], *, project: Path | None = None) -> None:
        resolved: list[Path] = []
        for root in roots:
            try:
                candidate = Path(root).expanduser().resolve()
            except OSError:
                continue
            if candidate not in resolved:
                resolved.append(candidate)
        self.project = (project or (resolved[0] if resolved else project_dir())).resolve()
        if self.project not in resolved:
            resolved.insert(0, self.project)
        self.roots = resolved

    @classmethod
    def from_env(cls, extra_roots: Iterable[Path | str] = ()) -> LocalFilePolicy:
        project = project_dir()
        roots: list[Path] = [project]
        for raw in os.environ.get("AUTOMAILIC_MCP_ALLOWED_DIRS", "").split(os.pathsep):
            if raw.strip():
                roots.append(Path(raw.strip()))
        roots.extend(Path(str(item)) for item in extra_roots)
        return cls(roots, project=project)

    def with_roots(self, extra_roots: Iterable[Path | str]) -> LocalFilePolicy:
        return LocalFilePolicy([*self.roots, *(Path(str(item)) for item in extra_roots)], project=self.project)

    # ------------------------------------------------------------------ helpers

    def _containing_root(self, path: Path) -> Path | None:
        for root in self.roots:
            if path == root or path.is_relative_to(root):
                return root
        return None

    def _check_visible(self, path: Path, root: Path) -> None:
        relative = path.relative_to(root)
        for part in relative.parts:
            if part.startswith("."):
                raise PathPolicyError(
                    f"refusing {path}: hidden files and directories ({part}) are never transferred"
                )

    def _absolute(self, raw: str | os.PathLike[str]) -> Path:
        candidate = Path(os.fspath(raw)).expanduser()
        if not candidate.is_absolute():
            candidate = self.project / candidate
        return candidate

    def describe_roots(self) -> list[str]:
        return [str(root) for root in self.roots]

    # ------------------------------------------------------------------ reads (uploads)

    def resolve_readable(self, raw: str | os.PathLike[str], *, max_bytes: int = MAX_UPLOAD_BYTES) -> Path:
        """A regular, visible, non-secret file inside an allowed root (symlinks resolved)."""
        candidate = self._absolute(raw)
        try:
            resolved = candidate.resolve(strict=True)
        except (FileNotFoundError, RuntimeError, OSError):
            raise PathPolicyError(f"no such file: {candidate}") from None
        root = self._containing_root(resolved)
        if root is None:
            raise PathPolicyError(
                f"refusing {resolved}: outside the allowed directories ({', '.join(self.describe_roots())})"
            )
        self._check_visible(resolved, root)
        if not resolved.is_file():
            raise PathPolicyError(f"refusing {resolved}: not a regular file")
        if _looks_secret(resolved.name):
            raise PathPolicyError(f"refusing {resolved}: looks like a key, credential or database file")
        size = resolved.stat().st_size
        if size > max_bytes:
            raise PathPolicyError(f"refusing {resolved}: {size} bytes exceeds the {max_bytes}-byte limit")
        return resolved

    # ------------------------------------------------------------------ writes (downloads)

    def default_download_dir(self, *parts: str) -> Path:
        return self.project.joinpath(DOWNLOAD_DIRNAME, *[safe_filename(part) for part in parts if part])

    def resolve_download_dir(self, raw: str | os.PathLike[str] | None, *default_parts: str) -> Path:
        """The directory a download may be written to (created on demand)."""
        target = self.default_download_dir(*default_parts) if not raw else self._absolute(raw)
        # Resolve the deepest existing ancestor so a symlinked parent can't escape the roots.
        existing = target
        while not existing.exists() and existing != existing.parent:
            existing = existing.parent
        resolved_existing = existing.resolve()
        resolved = resolved_existing.joinpath(target.relative_to(existing)) if existing != target else resolved_existing
        root = self._containing_root(resolved)
        if root is None:
            raise PathPolicyError(
                f"refusing to write into {resolved}: outside the allowed directories "
                f"({', '.join(self.describe_roots())})"
            )
        self._check_visible(resolved, root)
        if resolved.exists() and not resolved.is_dir():
            raise PathPolicyError(f"refusing {resolved}: not a directory")
        resolved.mkdir(parents=True, exist_ok=True)
        return resolved

    @staticmethod
    def unique_path(directory: Path, filename: str, *, overwrite: bool = False) -> Path:
        name = safe_filename(filename, fallback="download")
        candidate = directory / name
        if overwrite or not candidate.exists():
            return candidate
        stem, dot, suffix = name.rpartition(".")
        if not dot:
            stem, suffix = name, ""
        for index in range(1, 1000):
            numbered = f"{stem} ({index}).{suffix}" if suffix else f"{stem} ({index})"
            candidate = directory / numbered
            if not candidate.exists():
                return candidate
        raise PathPolicyError(f"too many files named {name!r} in {directory}")

    def write_download(self, directory: Path, filename: str, data: bytes, *, overwrite: bool = False) -> Path:
        path = self.unique_path(directory, filename, overwrite=overwrite)
        # Never follow a pre-planted symlink at the destination.
        if path.is_symlink():
            raise PathPolicyError(f"refusing to overwrite symlink {path}")
        path.write_bytes(data)
        return path

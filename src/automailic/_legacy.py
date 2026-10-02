"""Compatibility with installs made before the project was renamed from *autocomms*.

New installs only ever write the new names. Existing ones keep working untouched:

* ``AUTOCOMMS_*`` environment variables are honoured as ``AUTOMAILIC_*`` (the new name wins
  when both are set) — see :func:`alias_legacy_env`, applied when the package is imported.
* On-disk state created under the old name — the ``~/.autocomms`` workspace, its
  ``autocomms.db`` database, the managed TLS certificate, the per-user local CA and the
  OS-keychain root key — is found and used where it is (:func:`prefer_existing`). Nothing is
  moved or rewritten, so a running pre-rename server and a post-rename one can share a workspace.
* Formats stamped with the old name (backup archives, the local sandbox mailbox index, the
  signature marker in drafts) are still accepted when read.
"""

from __future__ import annotations

import os
from collections.abc import MutableMapping
from pathlib import Path

LEGACY_NAME = "autocomms"
LEGACY_ENV_PREFIX = "AUTOCOMMS_"
ENV_PREFIX = "AUTOMAILIC_"


def alias_legacy_env(environ: MutableMapping[str, str] | None = None) -> list[str]:
    """Copy each ``AUTOCOMMS_X`` to ``AUTOMAILIC_X`` unless the new name is already set.

    Returns the legacy names that were copied."""
    env = os.environ if environ is None else environ
    copied: list[str] = []
    for key, value in list(env.items()):
        if not key.startswith(LEGACY_ENV_PREFIX):
            continue
        new_key = ENV_PREFIX + key[len(LEGACY_ENV_PREFIX):]
        if new_key not in env:
            env[new_key] = value
            copied.append(key)
    return copied


def prefer_existing(new: Path, legacy: Path) -> Path:
    """``new``, unless only the pre-rename ``legacy`` path exists — then keep using that."""
    if not new.exists() and legacy.exists():
        return legacy
    return new

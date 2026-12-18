from __future__ import annotations

import os

import pytest

# Typer forces a colour terminal when it sees GITHUB_ACTIONS, so CLI output in CI is full of
# ANSI codes that split words like "--create" apart. Tests read plain text everywhere.
# (Typer reads this once, at import, so it is set before any test module imports it.)
os.environ.setdefault("_TYPER_FORCE_DISABLE_TERMINAL", "1")


@pytest.fixture(autouse=True)
def _isolate_automailic_home(monkeypatch: pytest.MonkeyPatch, tmp_path_factory: pytest.TempPathFactory) -> None:
    """Tests locate the workspace through $HOME; an ``AUTOMAILIC_HOME`` exported in the
    developer's shell (e.g. a demo workspace) would otherwise redirect CLI tests into it.
    The local certificate authority (automailic.tls) likewise goes to a temporary directory,
    and no test ever runs the system's certificate tools (Keychain, certutil)."""
    monkeypatch.delenv("AUTOMAILIC_HOME", raising=False)
    monkeypatch.setenv("AUTOMAILIC_LOCAL_CA_DIR", str(tmp_path_factory.mktemp("local-ca")))
    monkeypatch.setenv("AUTOMAILIC_TLS_OS_COMMANDS", "off")

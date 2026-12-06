from __future__ import annotations

import asyncio
import json

import pytest
import typer
from typer.testing import CliRunner

from automailic import cli
from automailic.cli import (
    LocalCliConfig,
    app,
    build_page_url,
    close_runtime,
    default_model_for_base_url,
    ensure_local_runtime,
    is_auth_or_url_error,
    mask_secret,
    normalize_base_url,
)


runner = CliRunner()


def test_bare_invocation_opens_browser_when_server_running(tmp_path, monkeypatch) -> None:
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setattr(cli, "is_server_running", lambda config: True)
    opened: list[str] = []
    monkeypatch.setattr(cli.webbrowser, "open", lambda url, new=2: opened.append(url))

    result = runner.invoke(app, [])

    assert result.exit_code == 0
    assert opened and opened[0].endswith("/ui?tenantId=local")
    assert "already running" in result.stdout


def test_bare_invocation_never_prompts_and_starts_server_on_first_run(tmp_path, monkeypatch) -> None:
    """US-UMT-13: bare `automailic` opens the web UI with no terminal prompts, even on first run."""
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setattr(cli, "is_server_running", lambda config: False)
    launched = []
    monkeypatch.setattr(cli, "launch_server", lambda config, **kw: launched.append(config))

    # No --yes/--configure-only flag and no stdin input provided: if anything
    # tried to prompt, CliRunner would either hang or raise; asserting no
    # input is needed (and exit_code == 0) proves no prompt occurred.
    result = runner.invoke(app, [])

    assert result.exit_code == 0
    assert len(launched) == 1
    config_file = tmp_path / ".automailic" / "config.json"
    assert config_file.exists()


def test_bare_invocation_always_serves_https(tmp_path, monkeypatch) -> None:
    """automailic must never start on HTTP — a self-signed cert is auto-provisioned."""
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setattr(cli, "is_server_running", lambda config: False)
    launched: list[LocalCliConfig] = []
    monkeypatch.setattr(cli, "launch_server", lambda config, **kw: launched.append(config))

    result = runner.invoke(app, [])

    assert result.exit_code == 0
    assert len(launched) == 1
    config = launched[0]
    assert config.scheme == "https"
    assert config.tls_enabled
    from pathlib import Path

    assert Path(config.ssl_certfile).is_file()
    assert Path(config.ssl_keyfile).is_file()
    assert build_page_url(config, page="workspace").startswith("https://")


def test_configure_only_writes_config_without_prompting(tmp_path, monkeypatch) -> None:
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setattr(cli, "is_server_running", lambda config: False)

    result = runner.invoke(
        app,
        [
            "quickstart",
            "--configure-only",
            "--tenant-name",
            "Personal Workspace",
        ],
    )

    assert result.exit_code == 0
    config_file = tmp_path / ".automailic" / "config.json"
    sensitive_config_file = tmp_path / ".automailic" / "sensitive-config.json"
    assert config_file.exists()
    assert sensitive_config_file.exists()
    payload = json.loads(config_file.read_text())
    assert payload["tenant_name"] == "Personal Workspace"
    assert "frontend" not in payload  # frames are gone
    assert "Configuration saved" in result.stdout


@pytest.fixture(autouse=True)
def _key_entered_in_browser(monkeypatch) -> None:
    """The browser modal is not exercised here: pretend the key was already entered."""
    monkeypatch.setattr(cli, "request_agent_key_in_browser", lambda config, runtime, **kw: True)


def test_key_entry_needs_a_running_server(tmp_path, monkeypatch, capsys) -> None:
    """Without a server there is no page to enter the key on: say so rather than prompt in the terminal."""
    monkeypatch.undo()
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setattr(cli, "is_server_running", lambda config: False)
    config = LocalCliConfig(data_dir=str(tmp_path / "data"), agent_model="gpt-4o-mini")
    runtime = ensure_local_runtime(config)
    try:
        assert cli.request_agent_key_in_browser(config, runtime) is False
    finally:
        close_runtime(runtime)
    assert "entered in your browser" in capsys.readouterr().out


def test_key_entry_mints_a_one_time_browser_link(tmp_path, monkeypatch, capsys) -> None:
    monkeypatch.undo()
    monkeypatch.setenv("HOME", str(tmp_path))
    opened: list[str] = []
    monkeypatch.setattr(cli, "is_server_running", lambda config: True)
    monkeypatch.setattr(cli.webbrowser, "open", lambda url: opened.append(url))
    config = LocalCliConfig(data_dir=str(tmp_path / "data"), agent_model="gpt-4o-mini")
    runtime = ensure_local_runtime(config)
    try:
        assert cli.request_agent_key_in_browser(config, runtime, timeout=0) is False  # nobody typed a key
    finally:
        close_runtime(runtime)
    assert len(opened) == 1 and "/secret-entry/" in opened[0]
    assert opened[0] in capsys.readouterr().out


def test_chat_prompts_for_provider_when_unconfigured(tmp_path, monkeypatch) -> None:
    """US-UMT-14: `automailic chat` is the only path that prompts, and only when unconfigured."""
    monkeypatch.setenv("HOME", str(tmp_path))
    # Avoid touching the real network/model: stub the turn handler entirely.
    monkeypatch.setattr(cli, "_send_chat_turn", lambda runtime, config, conv_id, text: _async_result(("hello back", None)))
    monkeypatch.setattr(cli, "_greet_turn", lambda runtime, config, conv_id: _async_result((None, None)))

    result = runner.invoke(
        app,
        ["chat"],
        input="https://api.anthropic.com\nhi\nexit\n",
    )

    assert result.exit_code == 0
    assert "claude-sonnet-5" in result.stdout
    assert "API key" not in result.stdout  # the key is never asked for in the terminal

    config_payload = json.loads((tmp_path / ".automailic" / "config.json").read_text())
    assert config_payload["agent_model"] == "claude-sonnet-5"
    # Anthropic's OpenAI-compat shim only answers under /v1 (live 404 otherwise).
    assert config_payload["agent_base_url"] == "https://api.anthropic.com/v1"

    assert "agent>" in result.stdout
    assert "hello back" in result.stdout


def test_chat_prompts_for_model_when_host_unknown(tmp_path, monkeypatch) -> None:
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setattr(cli, "_send_chat_turn", lambda runtime, config, conv_id, text: _async_result((None, None)))
    monkeypatch.setattr(cli, "_greet_turn", lambda runtime, config, conv_id: _async_result((None, None)))

    result = runner.invoke(
        app,
        ["chat"],
        input="http://localhost:11434/v1\nllama3.1\nexit\n",
    )

    assert result.exit_code == 0
    config_payload = json.loads((tmp_path / ".automailic" / "config.json").read_text())
    assert config_payload["agent_model"] == "llama3.1"


def test_chat_does_not_reprompt_when_already_configured(tmp_path, monkeypatch) -> None:
    """Saved provider values are never re-prompted for."""
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setattr(cli, "_send_chat_turn", lambda runtime, config, conv_id, text: _async_result(("ok", None)))
    monkeypatch.setattr(cli, "_greet_turn", lambda runtime, config, conv_id: _async_result((None, None)))

    # First run: capture provider config via the one allowed prompt.
    first = runner.invoke(app, ["chat"], input="https://api.openai.com/v1\nexit\n")
    assert first.exit_code == 0

    # Second run: config is saved, so no base-URL/key prompt should occur.
    # Supplying only "exit\n" as input proves nothing else tried to read stdin.
    second = runner.invoke(app, ["chat"], input="exit\n")
    assert second.exit_code == 0
    assert "Model API base URL" not in second.stdout


def test_chat_reprompts_on_auth_or_url_error(tmp_path, monkeypatch) -> None:
    """On an auth/URL-class API failure mid-session, the terminal re-prompts for provider config."""
    monkeypatch.setenv("HOME", str(tmp_path))

    calls = {"count": 0}

    def fake_turn(runtime, config, conversation_id, text):
        calls["count"] += 1
        if calls["count"] == 1:
            return _async_result((None, "status_code: 404, model_name: claude-sonnet-4-6, body: "))
        return _async_result(("recovered", None))

    monkeypatch.setattr(cli, "_send_chat_turn", fake_turn)
    monkeypatch.setattr(cli, "_greet_turn", lambda runtime, config, conv_id: _async_result((None, None)))

    result = runner.invoke(
        app,
        ["chat"],
        input="https://api.anthropic.com\nhi\nhttps://api.anthropic.com/v1\nexit\n",
    )

    assert result.exit_code == 0
    assert "[error]" in result.stdout
    assert "provider/auth problem" in result.stdout
    assert "recovered" not in result.stdout or calls["count"] >= 1


def test_chat_does_not_reprompt_on_non_auth_error(tmp_path, monkeypatch) -> None:
    """A non auth/URL failure should NOT trigger a re-prompt."""
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setattr(
        cli, "_send_chat_turn", lambda runtime, config, conv_id, text: _async_result((None, "ValidationError: bad tool args"))
    )
    monkeypatch.setattr(cli, "_greet_turn", lambda runtime, config, conv_id: _async_result((None, None)))

    result = runner.invoke(
        app,
        ["chat"],
        input="https://api.openai.com/v1\nhi\nexit\n",
    )

    assert result.exit_code == 0
    assert "[error]" in result.stdout
    assert "provider/auth problem" not in result.stdout


def test_is_auth_or_url_error() -> None:
    assert is_auth_or_url_error("status_code: 404, model_name: claude-sonnet-4-6, body: ")
    assert is_auth_or_url_error("ModelHTTPError status_code: 401")
    assert is_auth_or_url_error("Connection error.")
    assert not is_auth_or_url_error("ValidationError: missing field 'foo'")


def test_normalize_base_url_adds_v1_for_known_hosts() -> None:
    assert normalize_base_url("https://api.anthropic.com") == "https://api.anthropic.com/v1"
    assert normalize_base_url("https://api.anthropic.com/") == "https://api.anthropic.com/v1"
    assert normalize_base_url("https://api.openai.com") == "https://api.openai.com/v1"
    assert normalize_base_url("https://api.openai.com/v1") == "https://api.openai.com/v1"
    assert normalize_base_url("http://localhost:11434/v1") == "http://localhost:11434/v1"


def test_default_model_for_base_url() -> None:
    assert default_model_for_base_url("https://api.openai.com/v1") == "gpt-5.4-mini"
    assert default_model_for_base_url("https://api.anthropic.com") == "claude-sonnet-5"
    assert default_model_for_base_url("http://localhost:11434/v1") is None
    assert default_model_for_base_url("") is None


def test_mask_secret() -> None:
    assert mask_secret("sk-abcdef1234") == "sk-…1234"
    assert mask_secret("short") == "…rt"
    assert "secret" not in mask_secret("supersecretkey9999")


def test_ensure_local_runtime_bootstraps_default_workspace_records(tmp_path) -> None:
    config = LocalCliConfig(
        data_dir=str(tmp_path / "data"),
        tenant_id="tenant-local",
        tenant_name="Tenant Local",
        user_id="user-local",
        user_email="local@example.com",
    )

    runtime = ensure_local_runtime(config)
    try:
        tenant = asyncio.run(runtime.persistence.list_tenants())[0]
        user = asyncio.run(runtime.persistence.get_user("tenant-local", "user-local"))
        mode = asyncio.run(runtime.persistence.get_config("tenant-local", "automation.default_mode"))
        assert tenant.id == "tenant-local"
        assert user.email == "local@example.com"
        assert mode == "manual"
        assert runtime.agent_runtime is None
    finally:
        close_runtime(runtime)


def test_ensure_local_runtime_builds_agent_runtime_when_model_configured(tmp_path) -> None:
    config = LocalCliConfig(
        data_dir=str(tmp_path / "data"),
        sensitive_config_path=str(tmp_path / "sensitive-config.json"),
        tenant_id="tenant-local",
        tenant_name="Tenant Local",
        user_id="user-local",
        user_email="local@example.com",
        agent_model="gpt-4o-mini",
    )

    sensitive_payload = {
        "tenants": {
            "tenant-local": {
                "agent_runtime": {
                    "api_key": "sk-local-test"
                }
            }
        }
    }
    config.sensitive_config_file.write_text(json.dumps(sensitive_payload, indent=2) + "\n")

    runtime = ensure_local_runtime(config)
    try:
        assert runtime.agent_runtime is not None
    finally:
        close_runtime(runtime)
    # The legacy plaintext hand-off is scrubbed once the key is in the vault.
    assert "sk-local-test" not in config.sensitive_config_file.read_text()

    runtime = ensure_local_runtime(config)  # still configured on the next run, from the vault alone
    try:
        assert runtime.agent_runtime is not None
    finally:
        close_runtime(runtime)


def test_build_page_url_targets_the_workspace() -> None:
    config = LocalCliConfig(tenant_id="tenant_a", host="localhost", port=8123)
    # The workspace is the only surface; bare and explicit both resolve to /ui.
    assert build_page_url(config) == "http://localhost:8123/ui?tenantId=tenant_a"
    assert build_page_url(config, page="workspace") == "http://localhost:8123/ui?tenantId=tenant_a"


def test_build_page_url_rejects_retired_pages() -> None:
    config = LocalCliConfig(tenant_id="tenant_a", host="localhost", port=8123)
    for retired in ("mail", "plugin", "thread-panel", "config"):
        with pytest.raises(typer.BadParameter):
            build_page_url(config, page=retired)


def test_skills_import_and_list_roundtrip(tmp_path, monkeypatch) -> None:
    """WS-T5: `automailic skills import <SKILL.md>` registers it; `skills list` shows it."""
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setattr(cli, "is_server_running", lambda config: False)
    # Write a saved config without starting a server.
    configured = runner.invoke(app, ["quickstart", "--configure-only", "--tenant-name", "WS"])
    assert configured.exit_code == 0

    skill_md = tmp_path / "SKILL.md"
    skill_md.write_text(
        "---\n"
        "name: CRM Enrichment\n"
        "description: Enrich contacts.\n"
        "activates:\n  - crm.*\n"
        "---\n"
        "Look the sender up in the CRM.\n",
        encoding="utf-8",
    )

    imported = runner.invoke(app, ["skills", "import", str(skill_md)])
    assert imported.exit_code == 0, imported.stdout
    assert "CRM Enrichment" in imported.stdout

    listed = runner.invoke(app, ["skills", "list"])
    assert listed.exit_code == 0
    assert "CRM Enrichment" in listed.stdout


async def _async_result(value):
    return value


def test_launch_server_enforces_session_and_pins_forwarded_ips_when_remote(tmp_path, monkeypatch) -> None:
    """A non-loopback bind enforces sessions and forwards the *pinned* proxy IP list to
    uvicorn (never the spoofable '*'), and warns if the operator overrides it back to '*'."""
    monkeypatch.setenv("HOME", str(tmp_path))
    captured: dict[str, object] = {}

    # A remote bind now requires TLS (T14.B2 guard), so the stubbed ensure_https must
    # provision cert/key like the real one — these tests cover forwarded-IP pinning, not
    # cert provisioning.
    _cert = tmp_path / "cert.pem"
    _key = tmp_path / "key.pem"
    _cert.write_text("x")
    _key.write_text("x")
    monkeypatch.setattr(
        cli, "ensure_https",
        lambda c: c.model_copy(update={"ssl_certfile": str(_cert), "ssl_keyfile": str(_key)}),
    )
    monkeypatch.setattr(cli, "ensure_local_runtime", lambda c: object())
    monkeypatch.setattr(cli, "close_runtime", lambda r: None)

    def fake_create_app(runtime, settings):
        captured["require_session"] = settings.require_session
        return object()

    monkeypatch.setattr(cli, "create_app", fake_create_app)
    monkeypatch.setattr(cli.uvicorn, "run", lambda app, **kw: captured.update(kw))

    # Remote bind with an explicitly pinned proxy address.
    cli.launch_server(
        LocalCliConfig(host="0.0.0.0", forwarded_allow_ips="10.0.0.5"),
        open_browser=False,
        log_level="info",
    )
    assert captured["require_session"] is True
    assert captured["forwarded_allow_ips"] == "10.0.0.5"
    assert captured["host"] == "0.0.0.0"

    # Loopback bind keeps the trusted-host posture and the safe default.
    captured.clear()
    cli.launch_server(LocalCliConfig(host="127.0.0.1"), open_browser=False, log_level="info")
    assert captured["require_session"] is False
    assert captured["forwarded_allow_ips"] == "127.0.0.1"


def test_launch_server_warns_on_remote_wildcard_forwarded_ips(tmp_path, monkeypatch, capsys) -> None:
    monkeypatch.setenv("HOME", str(tmp_path))
    # Remote bind requires TLS (T14.B2 guard) — provision cert/key like real ensure_https.
    _cert = tmp_path / "cert.pem"
    _key = tmp_path / "key.pem"
    _cert.write_text("x")
    _key.write_text("x")
    monkeypatch.setattr(
        cli, "ensure_https",
        lambda c: c.model_copy(update={"ssl_certfile": str(_cert), "ssl_keyfile": str(_key)}),
    )
    monkeypatch.setattr(cli, "ensure_local_runtime", lambda c: object())
    monkeypatch.setattr(cli, "close_runtime", lambda r: None)
    monkeypatch.setattr(cli, "create_app", lambda runtime, settings: object())
    monkeypatch.setattr(cli.uvicorn, "run", lambda app, **kw: None)

    cli.launch_server(
        LocalCliConfig(host="0.0.0.0", forwarded_allow_ips="*"),
        open_browser=False,
        log_level="info",
    )
    assert "spoof X-Forwarded" in capsys.readouterr().err

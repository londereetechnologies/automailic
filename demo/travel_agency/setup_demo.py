"""Create the Castle & Compass demo workspace — isolated from your real automailic workspace.

    .venv/bin/python demo/travel_agency/setup_demo.py            # workspace + mailbox + agency tools
    .venv/bin/python demo/travel_agency/setup_demo.py --preconfigure   # ...and install the quote workflow

What it does (every step is idempotent):
1. A separate automailic home (default ~/.automailic-demo, port 3100) via AUTOMAILIC_HOME.
2. A sandbox mailbox quotes@castleandcompass.example (automailic' local driver) plus sandbox
   mailboxes for the demo customers, so the agency's replies land in an inbox you can open.
3. The agency's existing tools, imported from their Claude config (demo/travel_agency/.mcp.json).
4. Optionally (--preconfigure) the quoting workflow the owner would otherwise teach in chat
   (operator/teach-quote-workflow.md): the skill + the mailbox program steps.

The agent model is NOT configured here: set ANTHROPIC_API_KEY (or OPENAI_API_KEY) before running
to have it stored, or add it on the setup screen when you open the workspace.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
DEMO = Path(__file__).resolve().parent
AGENCY_ADDRESS = "quotes@castleandcompass.example"
MARKER = ".castle-compass-demo"
CUSTOMERS = {
    "jane.smith@example.com": "Jane Smith",
    "maria.garcia@example.net": "Maria Garcia",
    "jordan.lee@example.com": "Jordan Lee",
    "emily.carter@example.com": "Emily Carter",
    "anika.patel@example.com": "Anika Patel",
}


def _cli(env: dict[str, str], *args: str, check: bool = True) -> subprocess.CompletedProcess[str]:
    result = subprocess.run(
        [sys.executable, "-m", "automailic", *args], env=env, cwd=REPO, text=True, capture_output=True
    )
    if check and result.returncode != 0:
        sys.stderr.write(result.stdout + result.stderr)
        raise SystemExit(f"automailic {' '.join(args[:2])} failed (exit {result.returncode})")
    return result


def _prepare_home(home: Path, *, reset: bool) -> None:
    real_home = (Path.home() / ".automailic").resolve()
    if home == real_home:
        raise SystemExit("refusing to use ~/.automailic (your real workspace); pick another --home")
    if reset and home.exists():
        if not (home / MARKER).exists():
            raise SystemExit(f"refusing to delete {home}: it was not created by this script")
        shutil.rmtree(home)
    home.mkdir(parents=True, exist_ok=True)
    (home / MARKER).write_text("Castle & Compass demo workspace (safe to delete)\n")


def _connect_cms(env: dict[str, str], home: Path, port: int = 8765) -> None:
    """Register the agency's hosted CMS. It is an OAuth-protected MCP server, so it lands as
    `needs_sign_in`: the owner signs in from the "Sign in to cms" card the assistant posts."""
    from automailic.cli import close_runtime, require_saved_runtime

    config_file = DEMO / "hosted.mcp.json"
    if port != 8765:
        # Same entry, pointed at a hub on another port (several demo workspaces side by side).
        entries = json.loads(config_file.read_text())
        entries["mcpServers"]["cms"]["url"] = f"http://127.0.0.1:{port}/mcp"
        config_file = home / "hosted.mcp.json"
        config_file.write_text(json.dumps(entries, indent=2) + "\n")
    result = _cli(env, "mcp", "import", str(config_file), check=False)
    if result.returncode != 0:
        sys.stderr.write(result.stdout + result.stderr)
        raise SystemExit("importing the hosted Content Hub failed")
    config, runtime = require_saved_runtime()
    try:
        # The hub serves its article images from http://127.0.0.1:<port>/assets/…; file.fetch
        # refuses loopback hosts unless the workspace allowlists them.
        asyncio.run(
            runtime.persistence.set_config(config.tenant_id, "file.fetch.allowed_private_hosts", [f"127.0.0.1:{port}"])
        )
    finally:
        close_runtime(runtime)
    print("  hosted Content Hub registered as `cms` (OAuth — sign in from the app)")


def _preconfigure(home: Path) -> None:
    """Install the quote workflow through the same path the setup assistant uses:
    workflow.propose, then activation (running this script is the owner's approval)."""
    from automailic.cli import close_runtime, require_saved_runtime

    config, runtime = require_saved_runtime()  # builds its own event loop: call it outside ours
    try:
        asyncio.run(_install_quote_workflow(config, runtime))
    finally:
        close_runtime(runtime)


async def _install_quote_workflow(config, runtime) -> None:
    sys.path.insert(0, str(DEMO))
    from quote_workflow import FOLDERS, quote_workflow_payload

    tenant = config.tenant_id
    service = runtime.setup_service
    driver = await runtime.driver_manager.get_driver(tenant, "primary")
    existing = {name.lower() for name in await driver.list_folders("primary")}
    for folder in FOLDERS:
        if folder.lower() not in existing:
            await driver.create_folder("primary", folder)
    proposed = await service.propose_workflow(
        tenant, **quote_workflow_payload(), actor="demo.setup", actor_user_id=config.user_id
    )
    if not proposed.get("proposed"):
        raise SystemExit(f"the quote workflow was refused: {proposed.get('errors')}")
    await service.activate_workflow(
        tenant, proposed["change_set_id"], actor="demo.setup", actor_user_id=config.user_id,
        approved_by=config.user_id,
    )
    print(f"  quote workflow live ({proposed['change_set_id']}): skill 'wdw-quotes' + 3 mailbox program steps")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--home", default="~/.automailic-demo", help="demo workspace directory (AUTOMAILIC_HOME)")
    parser.add_argument("--port", type=int, default=3100, help="port for the demo server (your real one uses 3000)")
    parser.add_argument("--reset", action="store_true", help="delete the demo workspace first")
    parser.add_argument("--preconfigure", action="store_true", help="install the quote workflow without teaching it in chat")
    parser.add_argument(
        "--agent-base-url",
        default=None,
        help="model endpoint for the demo workspace (OpenAI-compatible base URL); set it here, before any key is stored",
    )
    parser.add_argument("--agent-model", default=None, help="model name for the demo workspace")
    parser.add_argument(
        "--with-cms",
        action="store_true",
        help="also connect the hosted Content Hub (OAuth) — run demo/travel_agency/hosted/content_hub.py --port 8765 first",
    )
    parser.add_argument("--cms-port", type=int, default=8765, help="port the Content Hub listens on (default 8765)")
    args = parser.parse_args()

    home = Path(args.home).expanduser().resolve()
    _prepare_home(home, reset=args.reset)
    state_dir = home / "agency-state"
    env = {
        **os.environ,
        "AUTOMAILIC_HOME": str(home),
        "AGENCY_STATE_DIR": str(state_dir),
        "PYTHONPATH": os.pathsep.join(filter(None, [str(REPO / "src"), os.environ.get("PYTHONPATH")])),
    }
    os.environ.update({"AUTOMAILIC_HOME": env["AUTOMAILIC_HOME"], "AGENCY_STATE_DIR": env["AGENCY_STATE_DIR"]})
    sys.path.insert(0, str(REPO / "src"))

    print(f"Demo workspace: {home}")
    _cli(
        env,
        "quickstart",
        "--configure-only",
        "--port",
        str(args.port),
        "--tenant-id",
        "castle-compass",
        "--tenant-name",
        "Castle & Compass Travel",
        "--user-email",
        "owner@castleandcompass.example",
        *(["--agent-base-url", args.agent_base_url] if args.agent_base_url else []),
        *(["--agent-model", args.agent_model] if args.agent_model else []),
    )
    print(f"  workspace configured (port {args.port})")

    _cli(env, "mailbox", "add-local", "--address", AGENCY_ADDRESS, "--display-name", "Castle & Compass Quotes")
    from automailic.drivers.local import LocalMailStore

    store = LocalMailStore(home / "data" / "local-mail")
    for address, name in CUSTOMERS.items():
        store.create_mailbox(address, name)
    print(f"  sandbox mailbox {AGENCY_ADDRESS} (+ {len(CUSTOMERS)} customer inboxes)")

    for key in ("ANTHROPIC_API_KEY", "OPENAI_API_KEY"):
        if os.environ.get(key):
            print(f"  {key} found — store it from the setup screen or `automailic chat` (not copied by this script)")
            break

    imported = _cli(env, "mcp", "import", str(DEMO / ".mcp.json"), check=False)
    if imported.returncode == 0:
        print("  agency tools imported from demo/travel_agency/.mcp.json (8 MCP servers)")
    else:
        sys.stderr.write(imported.stdout + imported.stderr)
        raise SystemExit("importing the agency's MCP servers failed")

    if args.with_cms:
        _connect_cms(env, home, args.cms_port)

    if args.preconfigure:
        _preconfigure(home)

    print(
        "\nNext:\n"
        f"  AUTOMAILIC_HOME={home} PYTHONPATH=src .venv/bin/python -m automailic serve --no-browser\n"
        f"  cd frontend && AUTOMAILIC_BACKEND_URL=https://127.0.0.1:{args.port} npx vite --port 5174   # UI: http://127.0.0.1:5174\n"
        + (
            "  Paste demo/travel_agency/operator/teach-quote-workflow.md into a new chat to set up quoting.\n"
            if not args.preconfigure
            else ""
        )
        + f"  Send a customer email:  .venv/bin/python demo/travel_agency/send_inquiry.py smith-first-trip --home {home}\n"
    )


if __name__ == "__main__":
    main()

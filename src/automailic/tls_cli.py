"""``automailic tls status|trust|untrust``: trust automailic's local certificate on this computer.

The terminal twin of the web app's "Trust automailic on this computer" button (automailic.tls).
Trusting changes the computer's certificate trust settings, so the operating system asks the
person (macOS: password or Touch ID; Windows: its install dialog). Registered on the main CLI by
:func:`register_cli`; must not import ``automailic.cli`` at import time (cli imports it).
"""

from __future__ import annotations

import typer

from automailic.tls import (
    CA_SCOPE,
    ensure_local_ca,
    issued_by_local_ca,
    trust_local_ca,
    trust_state,
    trust_step,
    untrust_local_ca,
)

tls_app = typer.Typer(help="Local HTTPS: trust automailic on this computer so browsers stop warning.")

_STATE_WORDS = {"trusted": "yes", "not_trusted": "no", "unknown": "can't tell here"}


def register_cli(app: typer.Typer) -> None:
    app.add_typer(tls_app, name="tls")


def _served_cert():
    """The saved workspace's managed certificate path, or None (operator's own, or no workspace)."""
    from automailic.cli import load_config, managed_cert_paths, uses_managed_cert  # noqa: PLC0415 - cli imports us

    config = load_config()
    if config is None or not uses_managed_cert(config):
        return None
    cert_path, _key_path = managed_cert_paths(config)
    return cert_path


@tls_app.command("status")
def tls_status() -> None:
    """Whether this computer trusts automailic's local certificate, and what automailic serves."""
    ca = ensure_local_ca()
    served = _served_cert()
    state = trust_state(ca, served)
    typer.echo(f"Local certificate authority: {ca.cert_path}")
    typer.echo(f"  SHA-256 {ca.fingerprint()}")
    typer.echo(f"  Can vouch only for: {', '.join(CA_SCOPE)}")
    typer.echo(f"Trusted on this computer: {_STATE_WORDS.get(state, state)}")
    if served is None:
        typer.echo("This workspace serves its own certificate (--ssl-certfile), so none of this applies to it.")
    elif served.is_file() and issued_by_local_ca(served, ca):
        typer.echo(f"Served certificate: issued by it ({served})")
    else:
        typer.echo("Served certificate: an older self-signed one. Restart automailic (automailic serve) to switch.")
    if state != "trusted":
        typer.echo("To stop the browser warning: click 'Trust automailic on this computer' in automailic, or run `automailic tls trust`.")


@tls_app.command("trust")
def tls_trust(yes: bool = typer.Option(False, "--yes", help="Don't ask before handing over to the system's dialog.")) -> None:
    """Trust automailic's local certificate authority on this computer (the system asks you to confirm)."""
    ca = ensure_local_ca()
    step = trust_step(ca)
    typer.echo("automailic serves this computer's pages with a certificate from its own local authority:")
    typer.echo(f"  {ca.cert_path}")
    typer.echo(f"  SHA-256 {ca.fingerprint()}")
    typer.echo(f"It can vouch only for {', '.join(CA_SCOPE)}: never for any other website.")
    if not step.commands:
        typer.echo("")
        typer.echo(step.instructions)
        raise typer.Exit(code=1)
    if step.asks:
        typer.echo(step.asks)
    if not yes:
        typer.confirm("Trust it on this computer now?", abort=True)
    outcome = trust_local_ca(ca)
    typer.echo(outcome.message)
    if not outcome.done:
        raise typer.Exit(code=1)
    served = _served_cert()
    if served is not None and not (served.is_file() and issued_by_local_ca(served, ca)):
        typer.echo("Restart automailic (automailic serve) so it serves the new certificate, then reload the page.")
    else:
        typer.echo("Reload automailic in your browser: the warning is gone.")
    typer.echo(f"Using Firefox? {step.instructions}" if step.platform in {"macos", "windows"} else step.instructions)


@tls_app.command("untrust")
def tls_untrust(yes: bool = typer.Option(False, "--yes", help="Don't ask first.")) -> None:
    """Stop trusting automailic's local certificate authority on this computer."""
    ca = ensure_local_ca()
    if not yes:
        typer.confirm("Stop trusting automailic's local certificate authority on this computer?", abort=True)
    outcome = untrust_local_ca(ca)
    typer.echo(outcome.message)
    if not outcome.done:
        raise typer.Exit(code=1)

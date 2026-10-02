"""Local HTTPS that browsers accept: a per-user local certificate authority, trusted once.

automailic/tls.py. On a loopback bind automailic serves a certificate issued by its own local
authority. The authority is name-constrained to localhost / 127.0.0.0/8 / ::1, so trusting it
can't be used to vouch for any other site. Trusting it is one step a person takes (the web
button or ``automailic tls trust``), and the operating system asks them to confirm. No test
here runs the system's certificate tools: conftest turns them off and points the authority at
a temporary directory.
"""

from __future__ import annotations

import asyncio
import ipaddress
import subprocess
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
from cryptography import x509
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric import rsa
from cryptography.x509.oid import ExtendedKeyUsageOID, NameOID
from cryptography.x509.verification import PolicyBuilder, Store, VerificationError
from fastapi.testclient import TestClient
from typer.testing import CliRunner

import automailic.cli as cli_module
import automailic.tls as tls
from automailic.api import ApiSettings, create_app
from automailic.bridge.admin import admin_status
from automailic.visibility import ConversationAccess

from tests.support_bridge import TENANT, USER, bearer, register_app, seed_bridge_runtime
from tests.test_bridge_admin_console import CONSOLE, _seed_other_user
from tests.test_route_authority import _login

runner = CliRunner()


def _leaf(cert_path: Path) -> x509.Certificate:
    return x509.load_pem_x509_certificates(cert_path.read_bytes())[0]


def _verify(ca: tls.LocalCA, leaf: x509.Certificate, name: x509.GeneralName) -> None:
    verifier = PolicyBuilder().store(Store([ca.certificate()])).build_server_verifier(name)
    verifier.verify(leaf, [])


# --------------------------------------------------------------------------- the certificates


def test_the_authority_and_server_certificate_are_what_browsers_and_macos_accept(tmp_path) -> None:
    cert_path, key_path = tmp_path / "tls" / "cert.pem", tmp_path / "tls" / "key.pem"
    assert tls.ensure_managed_cert(cert_path, key_path, host="127.0.0.1") is True
    ca = tls.ensure_local_ca()

    authority = ca.certificate()
    assert authority.extensions.get_extension_for_class(x509.BasicConstraints).value.ca is True
    constraints = authority.extensions.get_extension_for_class(x509.NameConstraints).value
    assert {str(name.value) for name in constraints.permitted_subtrees} == {"localhost", "127.0.0.0/8", "::1/128"}
    assert oct(ca.key_path.stat().st_mode)[-3:] == "600" and oct(ca.key_path.parent.stat().st_mode)[-3:] == "700"

    leaf = _leaf(cert_path)
    assert (leaf.not_valid_after_utc - leaf.not_valid_before_utc) <= timedelta(days=398)  # Apple: ≤ 825
    usage = leaf.extensions.get_extension_for_class(x509.ExtendedKeyUsage).value
    assert ExtendedKeyUsageOID.SERVER_AUTH in usage
    assert len(x509.load_pem_x509_certificates(cert_path.read_bytes())) == 2  # the chain rides along
    assert oct(key_path.stat().st_mode)[-3:] == "600"
    for name in (x509.DNSName("localhost"), x509.IPAddress(ipaddress.ip_address("127.0.0.1")), x509.IPAddress(ipaddress.ip_address("::1"))):
        _verify(ca, leaf, name)


def test_the_authority_can_never_vouch_for_another_site(tmp_path) -> None:
    ca = tls.ensure_local_ca()
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    now = datetime.now(timezone.utc)
    forged = (
        x509.CertificateBuilder()
        .subject_name(x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "www.example.com")]))
        .issuer_name(ca.certificate().subject)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - timedelta(minutes=1))
        .not_valid_after(now + timedelta(days=30))
        .add_extension(x509.SubjectAlternativeName([x509.DNSName("www.example.com")]), critical=False)
        .add_extension(x509.ExtendedKeyUsage([ExtendedKeyUsageOID.SERVER_AUTH]), critical=False)
        .add_extension(x509.AuthorityKeyIdentifier.from_issuer_public_key(ca.private_key().public_key()), critical=False)
        .sign(ca.private_key(), hashes.SHA256())
    )
    with pytest.raises(VerificationError):  # even signed with the authority's own key
        _verify(ca, forged, x509.DNSName("www.example.com"))


def test_when_the_served_certificate_is_kept_renewed_or_replaced(tmp_path) -> None:
    cert_path, key_path = tmp_path / "cert.pem", tmp_path / "key.pem"
    # An older install: the plain self-signed certificate is replaced by one from the authority.
    tls.ensure_self_signed_cert(cert_path, key_path, host="127.0.0.1")
    ca = tls.ensure_local_ca()
    assert not tls.issued_by_local_ca(cert_path, ca)
    tls.ensure_managed_cert(cert_path, key_path, host="127.0.0.1")
    assert tls.issued_by_local_ca(cert_path, ca)
    first = cert_path.read_bytes()
    tls.ensure_managed_cert(cert_path, key_path, host="localhost")
    assert cert_path.read_bytes() == first  # fresh: kept
    later = datetime.now(timezone.utc) + timedelta(days=380)  # within 30 days of expiry
    tls.ensure_managed_cert(cert_path, key_path, host="127.0.0.1", now=later)
    assert cert_path.read_bytes() != first and tls.issued_by_local_ca(cert_path, ca)
    # A non-loopback bind keeps a plain self-signed certificate: the authority can't cover it.
    remote_cert, remote_key = tmp_path / "remote.pem", tmp_path / "remote-key.pem"
    assert tls.ensure_managed_cert(remote_cert, remote_key, host="0.0.0.0") is False
    assert not tls.issued_by_local_ca(remote_cert, ca)


def test_the_cli_manages_only_its_own_certificate_and_swaps_it_only_at_server_start(tmp_path) -> None:
    config = cli_module.LocalCliConfig(tenant_id=TENANT, user_id=USER, data_dir=str(tmp_path / "data"))
    managed = cli_module.ensure_https(config)
    cert_path = Path(managed.ssl_certfile)
    assert cli_module.uses_managed_cert(managed)  # a saved config records our own paths: still ours
    ca = tls.ensure_local_ca()
    assert tls.issued_by_local_ca(cert_path, ca)

    tls.ensure_self_signed_cert(cert_path.with_name("x.pem"), cert_path.with_name("x-key.pem"))
    cert_path.write_bytes(cert_path.with_name("x.pem").read_bytes())  # pretend an older certificate
    cli_module.ensure_https(managed)  # `automailic status` and friends never swap it under a server
    assert not tls.issued_by_local_ca(cert_path, ca)
    cli_module.renew_managed_cert(managed)  # server start does
    assert tls.issued_by_local_ca(cert_path, ca)

    own = config.model_copy(update={"ssl_certfile": str(tmp_path / "mine.pem"), "ssl_keyfile": str(tmp_path / "mine-key.pem")})
    assert not cli_module.uses_managed_cert(own)
    cli_module.renew_managed_cert(own)
    assert cli_module.ensure_https(own) == own and not (tmp_path / "mine.pem").exists()  # theirs, untouched


# --------------------------------------------------------------------------- trusting it


@pytest.mark.parametrize(
    ("platform", "which", "expected"),
    [
        ("darwin", None, ["security", "add-trusted-cert", "-r", "trustRoot", "-p", "ssl", "-k"]),
        ("win32", None, ["certutil", "-user", "-addstore", "Root"]),
        ("linux", "/usr/bin/certutil", ["certutil", "-d"]),
    ],
)
def test_each_platform_hands_the_approval_to_the_system(monkeypatch, platform, which, expected) -> None:
    monkeypatch.setattr(tls.sys, "platform", platform)
    monkeypatch.setattr(tls.shutil, "which", lambda _name: which)
    ca = tls.ensure_local_ca()
    step = tls.trust_step(ca)
    assert step.commands and step.commands[-1][: len(expected)] == expected
    assert step.commands[-1][-1] == str(ca.cert_path)
    assert "Firefox" in step.instructions
    if platform != "linux":
        assert step.asks  # macOS and Windows ask the person themselves


def test_without_a_tool_the_person_gets_instructions(monkeypatch) -> None:
    monkeypatch.setattr(tls.sys, "platform", "linux")
    monkeypatch.setattr(tls.shutil, "which", lambda _name: None)
    ca = tls.ensure_local_ca()
    step = tls.trust_step(ca)
    assert step.commands == [] and str(ca.cert_path) in step.instructions
    outcome = tls.trust_local_ca(ca)
    assert not outcome.done and "NSS tools" in outcome.message


def test_trusting_runs_the_system_step_then_checks_it(monkeypatch) -> None:
    monkeypatch.setattr(tls.sys, "platform", "darwin")
    calls: list[list[str]] = []
    trusted = {"now": False}

    def fake_run(command, *, timeout):
        calls.append(command)
        if command[:2] == ["security", "add-trusted-cert"]:
            trusted["now"] = True
            return subprocess.CompletedProcess(command, 0, "", "")
        if command[:2] == ["security", "verify-cert"]:
            return subprocess.CompletedProcess(command, 0 if trusted["now"] else 1, "", "")
        raise AssertionError(command)

    monkeypatch.setattr(tls, "_run", fake_run)
    ca = tls.ensure_local_ca()
    assert tls.trust_state(ca) == "not_trusted"
    outcome = tls.trust_local_ca(ca)
    assert outcome.done and outcome.state == "trusted"
    assert calls[-2][:2] == ["security", "add-trusted-cert"] and calls[-1][:2] == ["security", "verify-cert"]

    # The person says no in the system dialog: nothing changes, and the reason is passed on.
    trusted["now"] = False
    monkeypatch.setattr(
        tls, "_run",
        lambda command, *, timeout: subprocess.CompletedProcess(command, 1, "", "SecTrustSettingsSetTrustSettings: The authorization was canceled by the user."),
    )
    refused = tls.trust_local_ca(ca)
    assert not refused.done and "canceled by the user" in refused.message


def test_the_test_suite_never_runs_the_system_tools() -> None:
    assert tls._run(["security", "list-keychains"], timeout=5) is None  # conftest: OS commands off
    assert tls.trust_state(tls.ensure_local_ca()) in {"unknown"}


# --------------------------------------------------------------------------- the web button and the console


def _managed_app(runtime, tmp_path, **settings):
    cert_path, key_path = tmp_path / "served.pem", tmp_path / "served-key.pem"
    tls.ensure_managed_cert(cert_path, key_path, host="127.0.0.1")
    return create_app(runtime, ApiSettings(docs_enabled=False, managed_tls_cert=str(cert_path), **settings))


def test_the_trust_button_is_for_a_person_on_this_computer(tmp_path, monkeypatch) -> None:
    runtime, _driver, _cid = seed_bridge_runtime(tmp_path)
    _seed_other_user(runtime)
    _app, token = register_app(runtime, scopes=CONSOLE)
    monkeypatch.setattr(tls, "trust_state", lambda ca, served=None: "not_trusted")
    pressed: list[str] = []
    monkeypatch.setattr(
        "automailic.api.routes.system.trust_local_ca",
        lambda ca: pressed.append(str(ca.cert_path)) or tls.TrustOutcome(True, "trusted", "Done."),
    )

    plain = TestClient(create_app(runtime, ApiSettings(docs_enabled=False)))
    assert plain.get("/api/system/tls").json() == {"managed": False}
    assert plain.post("/api/system/tls/trust").status_code == 409  # the operator's own certificate

    client = TestClient(_managed_app(runtime, tmp_path))
    status = client.get("/api/system/tls").json()
    assert status["managed"] is True and status["state"] == "not_trusted" and status["scope"] == list(tls.CA_SCOPE)
    assert client.post("/api/system/tls/trust", headers=bearer(token)).status_code == 403  # never an app
    assert client.post("/api/system/tls/trust", headers=_login(runtime, "user_z")).status_code == 403  # not an admin
    assert pressed == []
    done = client.post("/api/system/tls/trust")  # the trusted local host
    assert done.status_code == 200 and done.json()["trusted"] is True and len(pressed) == 1
    assert client.post("/api/system/tls/trust", headers=_login(runtime, USER)).status_code == 200  # an org admin


def test_the_console_recommends_the_fix_but_cannot_do_it(tmp_path, monkeypatch) -> None:
    runtime, _driver, _cid = seed_bridge_runtime(tmp_path)
    _app, token = register_app(runtime, scopes=CONSOLE)
    monkeypatch.setattr(tls, "trust_state", lambda ca, served=None: "not_trusted")
    client = TestClient(_managed_app(runtime, tmp_path))
    status = client.get("/api/bridge/admin/status", headers=bearer(token)).json()
    assert status["tls"]["state"] == "not_trusted"
    assert any("Trust automailic on this computer" in line for line in status["recommendations"])

    monkeypatch.setattr(tls, "trust_state", lambda ca, served=None: "trusted")
    assert not any("automailic tls trust" in line for line in client.get("/api/bridge/admin/status", headers=bearer(token)).json()["recommendations"])
    # Unmanaged (the operator's own certificate): nothing to say.
    unmanaged = asyncio.run(
        admin_status(
            tenant_id=TENANT, user_id=USER, access=ConversationAccess(tenant_id=TENANT, unrestricted=True),
            persistence=runtime.persistence, setup_service=runtime.setup_service, readiness={"status": "ok"},
            tls={"managed": False},
        )
    )
    assert unmanaged["tls"] is None


def test_tls_cli_status_trust_and_manual_platforms(monkeypatch, tmp_path) -> None:
    monkeypatch.setenv("AUTOMAILIC_HOME", str(tmp_path / "home"))
    monkeypatch.setattr(tls.sys, "platform", "darwin")
    monkeypatch.setattr("automailic.tls_cli.trust_state", lambda ca, served=None: "not_trusted")
    status = runner.invoke(cli_module.app, ["tls", "status"])
    assert status.exit_code == 0, status.output
    assert "Can vouch only for: localhost, 127.0.0.1, ::1" in status.output and "Trusted on this computer: no" in status.output

    monkeypatch.setattr("automailic.tls_cli.trust_local_ca", lambda ca: tls.TrustOutcome(True, "trusted", "Done."))
    trusted = runner.invoke(cli_module.app, ["tls", "trust", "--yes"])
    assert trusted.exit_code == 0, trusted.output
    assert "macOS asks for your password or Touch ID" in trusted.output and "Done." in trusted.output

    monkeypatch.setattr(tls.sys, "platform", "linux")
    monkeypatch.setattr(tls.shutil, "which", lambda _name: None)
    manual = runner.invoke(cli_module.app, ["tls", "trust", "--yes"])
    assert manual.exit_code == 1 and "NSS tools" in manual.output

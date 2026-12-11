"""Local TLS material: automailic always serves HTTPS.

MSAL (and any browser API guarded by a *secure context*, e.g. ``crypto.subtle``
for PKCE) refuses to run over plain ``http://`` on a non-localhost origin, so
the server must never fall back to HTTP. When the operator does not supply their
own certificate we mint a long-lived self-signed one into the data directory and
serve with that. It triggers a one-time browser trust prompt, but once accepted
the origin is a secure context and the OAuth flow works.
"""

from __future__ import annotations

import ipaddress
from datetime import datetime, timedelta, timezone
from pathlib import Path


def _classify_host(host: str) -> tuple[list[str], list[str]]:
    """Split a host into (dns_names, ip_addresses) for cert SANs."""
    try:
        ipaddress.ip_address(host)
    except ValueError:
        return [host], []
    return [], [host]


def ensure_self_signed_cert(
    cert_path: Path,
    key_path: Path,
    *,
    host: str = "localhost",
) -> None:
    """Generate a self-signed cert/key pair at the given paths if absent.

    The certificate covers ``localhost``, the loopback IPs, and ``host`` so the
    same material is valid regardless of which loopback name the browser uses.
    Existing files are left untouched (idempotent across restarts).
    """
    if cert_path.is_file() and key_path.is_file():
        return

    # Imported lazily so importing this module stays cheap and the heavy
    # dependency is only required on the always-HTTPS serving path.
    from cryptography import x509
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import rsa
    from cryptography.x509.oid import NameOID

    extra_dns, extra_ips = _classify_host(host)
    dns_names = sorted({"localhost", *extra_dns})
    ip_addresses = sorted({"127.0.0.1", "::1", *extra_ips})

    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    subject = issuer = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "automailic local")])
    san = x509.SubjectAlternativeName(
        [x509.DNSName(name) for name in dns_names]
        + [x509.IPAddress(ipaddress.ip_address(addr)) for addr in ip_addresses]
    )
    now = datetime.now(timezone.utc)
    certificate = (
        x509.CertificateBuilder()
        .subject_name(subject)
        .issuer_name(issuer)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - timedelta(minutes=1))
        .not_valid_after(now + timedelta(days=3650))
        .add_extension(san, critical=False)
        .add_extension(x509.BasicConstraints(ca=False, path_length=None), critical=True)
        .sign(key, hashes.SHA256())
    )

    cert_path.parent.mkdir(parents=True, exist_ok=True)
    key_path.parent.mkdir(parents=True, exist_ok=True)
    key_path.write_bytes(
        key.private_bytes(
            encoding=serialization.Encoding.PEM,
            format=serialization.PrivateFormat.TraditionalOpenSSL,
            encryption_algorithm=serialization.NoEncryption(),
        )
    )
    key_path.chmod(0o600)
    cert_path.write_bytes(certificate.public_bytes(serialization.Encoding.PEM))


# ---------------------------------------------------------------------------------------------
# The managed local certificate: a per-user local certificate authority, trusted once
# ---------------------------------------------------------------------------------------------
#
# Browsers warn about a self-signed certificate, and macOS rejects one even after a person trusts
# it (Apple caps server certificates at 825 days and requires the server-auth usage). So on a
# loopback bind automailic keeps a small local certificate authority per computer user and serves
# a certificate issued from it:
#
# * The authority is name-constrained to localhost, 127.0.0.0/8 and ::1, so even a leaked key
#   could not vouch for any other site.
# * It lives outside any one workspace (``local_ca_dir``): trusting it once covers every
#   automailic workspace this user runs, a demo workspace included.
# * The server certificate lasts 397 days and is reissued 30 days before it expires; once the
#   authority is trusted, a renewal needs nothing from anyone.
# * Trusting the authority is the one human step, and the operating system asks for it: macOS
#   for a password or Touch ID, Windows with its install dialog. On Linux, Chrome-family browsers
#   read the user's NSS database; without ``certutil`` the user gets instructions.

import hashlib  # noqa: E402
import os  # noqa: E402
import shutil  # noqa: E402
import subprocess  # noqa: E402
import sys  # noqa: E402
import tempfile  # noqa: E402
from dataclasses import dataclass, field  # noqa: E402

from automailic._legacy import LEGACY_NAME, prefer_existing  # noqa: E402

CA_COMMON_NAME = "automailic local CA"
LEAF_DAYS = 397
CA_DAYS = 3650
RENEW_BEFORE = timedelta(days=30)
#: Where the per-user authority lives (tests point it at a temporary directory).
LOCAL_CA_DIR_ENV = "AUTOMAILIC_LOCAL_CA_DIR"
#: "off" never runs ``security`` / ``certutil`` (the test suite sets it).
OS_COMMANDS_ENV = "AUTOMAILIC_TLS_OS_COMMANDS"
#: Bind hosts the managed certificate covers; any other bind keeps a plain self-signed one.
#: ("" is deliberately absent: an empty bind host listens on every interface.)
LOOPBACK_BIND_HOSTS = frozenset({"127.0.0.1", "localhost", "::1"})
CA_SCOPE = ("localhost", "127.0.0.1", "::1")
_FIREFOX = (
    "Firefox keeps its own list: Settings > Privacy & Security > Certificates > View Certificates > "
    "Authorities > Import, choose {path}, and tick 'Trust this CA to identify websites'."
)


def local_ca_dir() -> Path:
    override = os.environ.get(LOCAL_CA_DIR_ENV, "").strip()
    if override:
        return Path(override).expanduser()
    if sys.platform == "darwin":
        base = Path.home() / "Library" / "Application Support"
    elif sys.platform.startswith("win"):
        base = Path(os.environ.get("LOCALAPPDATA") or Path.home())
    else:
        base = Path(os.environ.get("XDG_DATA_HOME") or Path.home() / ".local" / "share")
    return prefer_existing(base / "automailic" / "local-ca", base / LEGACY_NAME / "local-ca")


@dataclass(frozen=True)
class LocalCA:
    cert_path: Path
    key_path: Path

    def certificate(self):  # -> x509.Certificate
        from cryptography import x509

        return x509.load_pem_x509_certificate(self.cert_path.read_bytes())

    def private_key(self):
        from cryptography.hazmat.primitives import serialization

        return serialization.load_pem_private_key(self.key_path.read_bytes(), password=None)

    def fingerprint(self, algorithm: str = "sha256") -> str:
        from cryptography.hazmat.primitives import serialization

        der = self.certificate().public_bytes(serialization.Encoding.DER)
        return hashlib.new(algorithm, der).hexdigest().upper()


def _write_private(path: Path, data: bytes) -> None:
    """Write ``data`` owner-only from the first byte (never briefly world-readable)."""
    fd = os.open(str(path), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "wb") as handle:
        handle.write(data)
    path.chmod(0o600)


def ensure_local_ca(directory: Path | None = None) -> LocalCA:
    """The per-user local certificate authority, created on first use."""
    from cryptography import x509
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import rsa
    from cryptography.x509.oid import NameOID

    directory = directory or local_ca_dir()
    prefix = "automailic"
    if not (directory / f"{prefix}-local-ca.pem").is_file() and (directory / f"{LEGACY_NAME}-local-ca.pem").is_file():
        prefix = LEGACY_NAME
    ca = LocalCA(directory / f"{prefix}-local-ca.pem", directory / f"{prefix}-local-ca-key.pem")
    if ca.cert_path.is_file() and ca.key_path.is_file():
        return ca
    directory.mkdir(parents=True, exist_ok=True)
    directory.chmod(0o700)
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, CA_COMMON_NAME)])
    permitted = [
        x509.DNSName("localhost"),
        x509.IPAddress(ipaddress.ip_network("127.0.0.0/8")),
        x509.IPAddress(ipaddress.ip_network("::1/128")),
    ]
    now = datetime.now(timezone.utc)
    certificate = (
        x509.CertificateBuilder()
        .subject_name(name)
        .issuer_name(name)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - timedelta(minutes=1))
        .not_valid_after(now + timedelta(days=CA_DAYS))
        .add_extension(x509.BasicConstraints(ca=True, path_length=0), critical=True)
        .add_extension(
            x509.KeyUsage(
                digital_signature=True, key_cert_sign=True, crl_sign=True, content_commitment=False,
                key_encipherment=False, data_encipherment=False, key_agreement=False,
                encipher_only=False, decipher_only=False,
            ),
            critical=True,
        )
        .add_extension(x509.NameConstraints(permitted_subtrees=permitted, excluded_subtrees=None), critical=True)
        .add_extension(x509.SubjectKeyIdentifier.from_public_key(key.public_key()), critical=False)
        .sign(key, hashes.SHA256())
    )
    _write_private(
        ca.key_path,
        key.private_bytes(
            encoding=serialization.Encoding.PEM,
            format=serialization.PrivateFormat.TraditionalOpenSSL,
            encryption_algorithm=serialization.NoEncryption(),
        ),
    )
    ca.cert_path.write_bytes(certificate.public_bytes(serialization.Encoding.PEM))
    return ca


def issue_server_cert(ca: LocalCA, cert_path: Path, key_path: Path, *, now: datetime | None = None) -> None:
    """Issue the loopback server certificate from ``ca``: the file holds it and then the
    authority's certificate, so a client can always build the chain."""
    from cryptography import x509
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import rsa
    from cryptography.x509.oid import ExtendedKeyUsageOID, NameOID

    now = now or datetime.now(timezone.utc)
    ca_cert, ca_key = ca.certificate(), ca.private_key()
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    names = [x509.DNSName("localhost"), *(x509.IPAddress(ipaddress.ip_address(ip)) for ip in ("127.0.0.1", "::1"))]
    certificate = (
        x509.CertificateBuilder()
        .subject_name(x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "automailic local")]))
        .issuer_name(ca_cert.subject)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - timedelta(minutes=1))
        .not_valid_after(now + timedelta(days=LEAF_DAYS))
        .add_extension(x509.SubjectAlternativeName(names), critical=False)
        .add_extension(x509.BasicConstraints(ca=False, path_length=None), critical=True)
        .add_extension(x509.ExtendedKeyUsage([ExtendedKeyUsageOID.SERVER_AUTH]), critical=False)
        .add_extension(
            x509.KeyUsage(
                digital_signature=True, key_encipherment=True, content_commitment=False, data_encipherment=False,
                key_agreement=False, key_cert_sign=False, crl_sign=False, encipher_only=False, decipher_only=False,
            ),
            critical=True,
        )
        .add_extension(x509.AuthorityKeyIdentifier.from_issuer_public_key(ca_key.public_key()), critical=False)
        .add_extension(x509.SubjectKeyIdentifier.from_public_key(key.public_key()), critical=False)
        .sign(ca_key, hashes.SHA256())
    )
    cert_path.parent.mkdir(parents=True, exist_ok=True)
    _write_private(
        key_path,
        key.private_bytes(
            encoding=serialization.Encoding.PEM,
            format=serialization.PrivateFormat.TraditionalOpenSSL,
            encryption_algorithm=serialization.NoEncryption(),
        ),
    )
    cert_path.write_bytes(
        certificate.public_bytes(serialization.Encoding.PEM) + ca_cert.public_bytes(serialization.Encoding.PEM)
    )


def _served_certificate(cert_path: Path):
    from cryptography import x509

    try:
        return x509.load_pem_x509_certificates(cert_path.read_bytes())[0]
    except (OSError, ValueError, IndexError):
        return None


def issued_by_local_ca(cert_path: Path, ca: LocalCA) -> bool:
    """Whether the certificate in ``cert_path`` was issued by ``ca`` (signature checked)."""
    certificate = _served_certificate(cert_path)
    if certificate is None:
        return False
    try:
        certificate.verify_directly_issued_by(ca.certificate())
    except Exception:  # noqa: BLE001 - any mismatch means "not ours"
        return False
    return True


def ensure_managed_cert(
    cert_path: Path,
    key_path: Path,
    *,
    host: str = "localhost",
    now: datetime | None = None,
    ca_dir: Path | None = None,
) -> bool:
    """Make sure ``cert_path`` holds the certificate automailic should serve. Returns True when
    that is the managed one (issued by the local authority); False when the bind isn't loopback
    and a plain self-signed certificate is kept instead."""
    if host not in LOOPBACK_BIND_HOSTS:
        ensure_self_signed_cert(cert_path, key_path, host=host)
        return False
    now = now or datetime.now(timezone.utc)
    ca = ensure_local_ca(ca_dir)
    current = _served_certificate(cert_path) if key_path.is_file() else None
    fresh = current is not None and current.not_valid_after_utc - now > RENEW_BEFORE
    if not (fresh and issued_by_local_ca(cert_path, ca)):
        issue_server_cert(ca, cert_path, key_path, now=now)
    return True


# --- trusting the authority (the one human step) ----------------------------------------


@dataclass(frozen=True)
class TrustStep:
    platform: str  # "macos" | "windows" | "linux" | "other"
    commands: list[list[str]] = field(default_factory=list)  # empty: no automatic step here
    asks: str | None = None  # what the operating system will ask the person
    instructions: str = ""  # the manual way (and Firefox)


def _os_commands_enabled() -> bool:
    return os.environ.get(OS_COMMANDS_ENV, "on").strip().lower() not in {"off", "0", "false", "no"}


def _run(command: list[str], *, timeout: float) -> subprocess.CompletedProcess | None:
    if not _os_commands_enabled():
        return None
    try:
        return subprocess.run(command, capture_output=True, text=True, timeout=timeout, check=False)  # noqa: S603
    except (OSError, subprocess.SubprocessError):
        return None


def _login_keychain() -> Path:
    return Path.home() / "Library" / "Keychains" / "login.keychain-db"


def _nss_db() -> Path:
    return Path.home() / ".pki" / "nssdb"


def _nss_nickname(ca: LocalCA) -> str:
    """The NSS nickname is the authority's common name — read from the certificate, so an
    authority minted before the rename is still found under the name it was trusted with."""
    from cryptography.x509.oid import NameOID

    try:
        return str(ca.certificate().subject.get_attributes_for_oid(NameOID.COMMON_NAME)[0].value)
    except (OSError, ValueError, IndexError):
        return CA_COMMON_NAME


def trust_step(ca: LocalCA) -> TrustStep:
    firefox = _FIREFOX.format(path=ca.cert_path)
    if sys.platform == "darwin":
        return TrustStep(
            "macos",
            [["security", "add-trusted-cert", "-r", "trustRoot", "-p", "ssl", "-k", str(_login_keychain()), str(ca.cert_path)]],
            "macOS asks for your password or Touch ID to allow it.",
            f"Or open {ca.cert_path} in Keychain Access and set it to Always Trust. {firefox}",
        )
    if sys.platform.startswith("win"):
        return TrustStep(
            "windows",
            [["certutil", "-user", "-addstore", "Root", str(ca.cert_path)]],
            "Windows asks you to confirm installing the certificate.",
            f"Or double-click {ca.cert_path} and install it under 'Trusted Root Certification Authorities'. {firefox}",
        )
    if sys.platform.startswith("linux"):
        if shutil.which("certutil"):
            database = f"sql:{_nss_db()}"
            commands = [] if (_nss_db() / "cert9.db").is_file() else [["certutil", "-d", database, "-N", "--empty-password"]]
            commands.append(["certutil", "-d", database, "-A", "-t", "C,,", "-n", _nss_nickname(ca), "-i", str(ca.cert_path)])
            return TrustStep(
                "linux",
                commands,
                None,
                f"This covers Chrome, Chromium and Edge. {firefox} Other programs read the system store: ask your administrator.",
            )
        return TrustStep(
            "linux",
            [],
            None,
            "Install your distribution's NSS tools (libnss3-tools or nss-tools) and try again, or import "
            f"{ca.cert_path} into your browser's certificate authorities. {firefox}",
        )
    return TrustStep("other", [], None, f"Import {ca.cert_path} into your system's trusted certificate authorities. {firefox}")


def untrust_step(ca: LocalCA) -> TrustStep:
    if sys.platform == "darwin":
        return TrustStep(
            "macos",
            [
                ["security", "remove-trusted-cert", str(ca.cert_path)],
                ["security", "delete-certificate", "-Z", ca.fingerprint("sha1"), str(_login_keychain())],
            ],
            "macOS asks for your password or Touch ID to allow it.",
        )
    if sys.platform.startswith("win"):
        return TrustStep("windows", [["certutil", "-user", "-delstore", "Root", ca.fingerprint("sha1")]], "Windows asks you to confirm.")
    if sys.platform.startswith("linux") and shutil.which("certutil"):
        return TrustStep("linux", [["certutil", "-d", f"sql:{_nss_db()}", "-D", "-n", _nss_nickname(ca)]])
    return TrustStep("other", [], None, f"Remove '{_nss_nickname(ca)}' from your trusted certificate authorities.")


def trust_state(ca: LocalCA, server_cert: Path | None = None) -> str:
    """"trusted", "not_trusted" or "unknown" (can't tell here, or OS commands are off)."""
    if sys.platform == "darwin":
        with tempfile.TemporaryDirectory() as scratch:
            leaf = server_cert if server_cert is not None and issued_by_local_ca(server_cert, ca) else None
            if leaf is None:
                leaf = Path(scratch) / "probe.pem"
                issue_server_cert(ca, leaf, Path(scratch) / "probe-key.pem")
            result = _run(
                ["security", "verify-cert", "-c", str(leaf), "-c", str(ca.cert_path), "-p", "ssl", "-s", "localhost"],
                timeout=20,
            )
        if result is None:
            return "unknown"
        return "trusted" if result.returncode == 0 else "not_trusted"
    if sys.platform.startswith("win"):
        result = _run(["certutil", "-user", "-verifystore", "Root", ca.fingerprint("sha1")], timeout=20)
    elif sys.platform.startswith("linux") and shutil.which("certutil"):
        result = _run(["certutil", "-d", f"sql:{_nss_db()}", "-L", "-n", _nss_nickname(ca)], timeout=20)
    else:
        return "unknown"
    if result is None:
        return "unknown"
    return "trusted" if result.returncode == 0 else "not_trusted"


@dataclass(frozen=True)
class TrustOutcome:
    done: bool
    state: str  # trust_state() after the attempt
    message: str


def _change_trust(ca: LocalCA, step: TrustStep, *, want_trusted: bool) -> TrustOutcome:
    if not step.commands:
        return TrustOutcome(False, trust_state(ca), step.instructions)
    for command in step.commands:
        # The operating system's own dialog is the approval, so give the person time to answer.
        result = _run(command, timeout=300)
        if result is None:
            return TrustOutcome(False, trust_state(ca), "Could not run the system's certificate tool here. " + step.instructions)
        if result.returncode != 0:
            detail = (result.stderr or result.stdout or "").strip().splitlines()
            reason = detail[-1] if detail else f"exit code {result.returncode}"
            return TrustOutcome(False, trust_state(ca), f"The system didn't make the change ({reason}). {step.instructions}".strip())
    state = trust_state(ca)
    done = (state == "trusted") == want_trusted or state == "unknown"
    return TrustOutcome(done, state, "Done." if done else step.instructions)


def trust_local_ca(ca: LocalCA) -> TrustOutcome:
    """Ask the operating system to trust the authority; it asks the person (macOS, Windows)."""
    return _change_trust(ca, trust_step(ca), want_trusted=True)


def untrust_local_ca(ca: LocalCA) -> TrustOutcome:
    return _change_trust(ca, untrust_step(ca), want_trusted=False)


def managed_tls_summary(cert_path: str | Path | None) -> dict[str, object]:
    """What a person needs to know about the served certificate, for the UI and the console:
    whether this computer trusts it and how to fix that. ``cert_path`` is the managed
    certificate (None when automailic serves an operator-supplied or non-loopback one)."""
    if not cert_path:
        return {"managed": False}
    ca = ensure_local_ca()
    step = trust_step(ca)
    state = trust_state(ca, Path(cert_path))
    return {
        "managed": True,
        "state": state,
        "trusted": state == "trusted",
        "platform": step.platform,
        "can_trust_here": bool(step.commands),
        "asks": step.asks,
        "instructions": step.instructions,
        "ca_path": str(ca.cert_path),
        "ca_fingerprint_sha256": ca.fingerprint(),
        "scope": list(CA_SCOPE),
    }

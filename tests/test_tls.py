from __future__ import annotations

import ssl

from automailic.tls import ensure_self_signed_cert


def test_generates_cert_with_loopback_sans(tmp_path) -> None:
    cert = tmp_path / "cert.pem"
    key = tmp_path / "key.pem"

    ensure_self_signed_cert(cert, key, host="127.0.0.1")

    assert cert.is_file()
    assert key.is_file()
    # Key is written with owner-only permissions.
    assert (key.stat().st_mode & 0o077) == 0

    from cryptography import x509

    parsed = x509.load_pem_x509_certificate(cert.read_bytes())
    san = parsed.extensions.get_extension_for_class(x509.SubjectAlternativeName).value
    dns = san.get_values_for_type(x509.DNSName)
    ips = {str(ip) for ip in san.get_values_for_type(x509.IPAddress)}
    assert "localhost" in dns
    assert {"127.0.0.1", "::1"} <= ips


def test_loads_as_valid_tls_material(tmp_path) -> None:
    cert = tmp_path / "cert.pem"
    key = tmp_path / "key.pem"
    ensure_self_signed_cert(cert, key)

    # The generated pair must be loadable into a real TLS context.
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.load_cert_chain(certfile=str(cert), keyfile=str(key))


def test_is_idempotent(tmp_path) -> None:
    cert = tmp_path / "cert.pem"
    key = tmp_path / "key.pem"
    ensure_self_signed_cert(cert, key)
    first = cert.read_bytes()

    ensure_self_signed_cert(cert, key)

    # Existing material is reused, not regenerated.
    assert cert.read_bytes() == first

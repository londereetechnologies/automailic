from __future__ import annotations

from automailic.net_guard import is_private_host, is_safe_remote_url


def test_is_private_host_literals() -> None:
    assert is_private_host("localhost") is True
    assert is_private_host("app.localhost") is True
    assert is_private_host("127.0.0.1") is True
    assert is_private_host("10.0.0.5") is True
    assert is_private_host("192.168.1.1") is True
    assert is_private_host("169.254.169.254") is True
    assert is_private_host("::1") is True
    # A public address literal is not private.
    assert is_private_host("93.184.216.34") is False


def test_is_safe_remote_url_blocks_ssrf_targets() -> None:
    assert is_safe_remote_url("http://localhost/a.png") is False
    assert is_safe_remote_url("http://127.0.0.1/a.png") is False
    assert is_safe_remote_url("http://10.1.2.3/a.png") is False
    # Cloud metadata endpoint (link-local).
    assert is_safe_remote_url("http://169.254.169.254/latest/meta-data/") is False
    # Non-http schemes rejected.
    assert is_safe_remote_url("ftp://example.com/a.png") is False
    assert is_safe_remote_url("file:///etc/passwd") is False
    assert is_safe_remote_url("data:image/png;base64,AAAA") is False


def test_is_safe_remote_url_accepts_public_ip_literal() -> None:
    # A public IP literal resolves to itself (offline) and is allowed.
    assert is_safe_remote_url("https://93.184.216.34/image.png") is True

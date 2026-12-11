"""Web Push: payload encryption, VAPID, subscriptions, and alerts pushed to devices."""

from __future__ import annotations

import asyncio
import json
import time
from datetime import datetime, timedelta, timezone

import httpx
import pytest
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.hazmat.primitives.asymmetric.utils import encode_dss_signature
from fastapi.testclient import TestClient

from automailic.alerts.models import AlertRecord, AlertSeverity, AlertSource, AlertState, AudienceSpec
from automailic.api import ApiSettings, create_app
from automailic.persistence.base import PersistenceNotFoundError
from automailic.push.service import PushDispatcher, PushService, Subscription, alert_payload
from automailic.push.webpush import (
    VapidKey,
    WebPushError,
    b64url_decode,
    b64url_encode,
    check_endpoint,
    decrypt,
    encrypt,
)

from tests.support_setup_runtime import seed_setup_runtime
from tests.test_alert_api import _append_approval

H = {"X-Tenant-Id": "tenant_a"}
ENDPOINT = "https://fcm.googleapis.com/fcm/send/device-token-1"


def _device() -> tuple[ec.EllipticCurvePrivateKey, str, str]:
    """A browser's side of a subscription: its private key, p256dh and auth."""
    private = ec.generate_private_key(ec.SECP256R1())
    raw = private.public_key().public_bytes(serialization.Encoding.X962, serialization.PublicFormat.UncompressedPoint)
    return private, b64url_encode(raw), b64url_encode(b"0123456789abcdef")


# --- encryption (RFC 8291) ---------------------------------------------------------------


def test_encryption_matches_the_rfc_8291_example() -> None:
    # RFC 8291 Appendix A: fixed sender key and salt give a known message.
    sender = ec.derive_private_key(
        int.from_bytes(b64url_decode("yfWPiYE-n46HLnH0KqZOF1fJJU3MYrct3AELtAQ-oRw"), "big"), ec.SECP256R1()
    )
    body = encrypt(
        b"When I grow up, I want to be a watermelon",
        "BCVxsr7N_eNgVRqvHtD0zTZsEc6-VV-JvLexhqUzORcxaOzi6-AYWXvTBHm4bjyPjs7Vd8pZGH6SRpkNtoIAiw4",
        "BTBZMqHH6r4Tts7J_aSIgg",
        sender_private_key=sender,
        salt=b64url_decode("DGv6ra1nlYgDCS1FRnbzlw"),
    )
    assert b64url_encode(body) == (
        "DGv6ra1nlYgDCS1FRnbzlwAAEABBBP4z9KsN6nGRTbVYI_c7VJSPQTBtkgcy27mlmlMoZIIgDll6e3vCYLocInmYWAmS"
        "6TlzAC8wEqKK6PBru3jl7A_yl95bQpu6cVPTpK4Mqgkf1CXztLVBSt2Ks3oZwbuwXPXLWyouBWLVWGNWQexSgSxsj_Qulcy4a-fN"
    )


def test_a_device_can_decrypt_what_we_send() -> None:
    private, p256dh, auth = _device()
    first = encrypt(b'{"title":"hi"}', p256dh, auth)
    second = encrypt(b'{"title":"hi"}', p256dh, auth)
    assert first != second  # a fresh key and salt every message
    assert decrypt(first, private, auth) == b'{"title":"hi"}'


@pytest.mark.parametrize(
    ("p256dh", "auth"),
    [("not-a-key", "MDEyMzQ1Njc4OWFiY2RlZg"), (None, "short")],
)
def test_bad_subscription_keys_are_refused(p256dh, auth) -> None:
    p256dh = p256dh or _device()[1]
    with pytest.raises(WebPushError):
        encrypt(b"x", p256dh, auth)


# --- VAPID (RFC 8292) --------------------------------------------------------------------


def test_vapid_header_is_a_jwt_the_push_service_can_verify() -> None:
    key = VapidKey.generate()
    header = key.authorization(ENDPOINT, "https://cell.example.com", now=1_000_000)
    token, public = header.removeprefix("vapid t=").split(", k=")
    assert public == key.public_key()
    head, claims, signature = token.split(".")
    assert json.loads(b64url_decode(head)) == {"typ": "JWT", "alg": "ES256"}
    assert json.loads(b64url_decode(claims)) == {
        "aud": "https://fcm.googleapis.com",
        "exp": 1_000_000 + 12 * 3600,
        "sub": "https://cell.example.com",
    }
    raw = b64url_decode(signature)
    der = encode_dss_signature(int.from_bytes(raw[:32], "big"), int.from_bytes(raw[32:], "big"))
    verifier = ec.EllipticCurvePublicKey.from_encoded_point(ec.SECP256R1(), b64url_decode(public))
    verifier.verify(der, f"{head}.{claims}".encode(), ec.ECDSA(hashes.SHA256()))  # raises if wrong
    assert VapidKey.from_private_value(key.private_value()).public_key() == key.public_key()


@pytest.mark.parametrize(
    "endpoint",
    [
        "http://fcm.googleapis.com/fcm/send/x",
        "https://127.0.0.1/push",
        "https://169.254.169.254/latest/meta-data",
        "https://evil.example.com/push",
        "https://fcm.googleapis.com.evil.example.com/x",
        "https://user:pw@fcm.googleapis.com/x",
        "https://fcm.googleapis.com:8443/x",
    ],
)
def test_only_browser_push_services_are_accepted(endpoint) -> None:
    with pytest.raises(WebPushError):
        check_endpoint(endpoint)


def test_known_push_services_are_accepted() -> None:
    for endpoint in (
        ENDPOINT,
        "https://updates.push.services.mozilla.com/wpush/v2/abc",
        "https://web.push.apple.com/QGx",
        "https://wns2-par02p.notify.windows.com/w/?token=abc",
    ):
        assert check_endpoint(endpoint) == endpoint


# --- which alerts are pushed -------------------------------------------------------------


def _record(**changes) -> AlertRecord:
    now = datetime.now(timezone.utc)
    values = dict(
        id="a1",
        tenant_id="tenant_a",
        audience=AudienceSpec(kind="role", ref="org_admin"),
        severity=AlertSeverity.WARNING,
        category="approval",
        dedup_key="approval:c1:r1",
        source=AlertSource(kind="approval", conversation_id="c1"),
        title="Approve the Lisbon quote",
        reason="The agent wants to send a draft",
        first_seen=now,
        last_seen=now,
    )
    values.update(changes)
    return AlertRecord(**values)


def test_a_push_goes_out_once_per_firing() -> None:
    dispatcher = PushDispatcher(PushService(None), lambda: None, None)
    record = _record()
    assert dispatcher.should_push(record)
    assert not dispatcher.should_push(record)  # republished (seen, edited): no second push
    record.count = 2  # fired again
    assert dispatcher.should_push(record)
    assert not dispatcher.should_push(_record(id="b", severity=AlertSeverity.INFO))
    assert not dispatcher.should_push(_record(id="c", state=AlertState.SEEN))
    assert not dispatcher.should_push(_record(id="d", state=AlertState.CLAIMED))
    snoozed = _record(id="e", snoozed_until=datetime.now(timezone.utc) + timedelta(hours=1))
    assert not dispatcher.should_push(snoozed)
    # Resolved, then raised anew with the same id: it pushes again.
    record.state = AlertState.RESOLVED
    assert not dispatcher.should_push(record)
    assert dispatcher.should_push(_record(count=1))


def test_payload_opens_the_conversation() -> None:
    payload = alert_payload(_record(count=3))
    assert payload == {
        "title": "Approve the Lisbon quote (3)",
        "body": "The agent wants to send a draft",
        "tag": "approval:c1:r1",
        "url": "/ui?tenantId=tenant_a&conversation=c1",
    }


def _subscription(**changes) -> Subscription:
    values = dict(
        id="s", tenant_id="tenant_a", endpoint=ENDPOINT, p256dh="", auth="", user_id="u",
        label="", origin="", created_at="",
    )
    values.update(changes)
    return Subscription(**values)


def test_the_vapid_contact_is_one_push_services_accept() -> None:
    assert PushService(None, contact="mailto:ops@example.com")._subject(_subscription()) == "mailto:ops@example.com"
    assert PushService(None)._subject(_subscription(origin="https://acme.cells.example")) == "https://acme.cells.example"
    # Plain http (local development): never a reserved ".invalid" address, which FCM refuses with 410.
    assert PushService(None)._subject(_subscription(origin="http://127.0.0.1:8000")) == "mailto:push@localhost"


class _NoUsers:
    async def get_user(self, tenant_id, user_id):
        raise PersistenceNotFoundError(user_id)


def test_a_removed_user_gets_no_pushes() -> None:
    subscription = _subscription(user_id="gone")
    assert not asyncio.run(PushService(_NoUsers())._can_see(subscription, _record()))


# --- end to end --------------------------------------------------------------------------


class _PushServiceStub:
    """Stands in for the browser's push service."""

    def __init__(self, status: int = 201) -> None:
        self.status = status
        self.requests: list[httpx.Request] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        return httpx.Response(self.status)


def _wait_for(predicate, seconds: float = 5.0) -> bool:
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.05)
    return predicate()


def test_an_approval_is_pushed_to_a_subscribed_device(tmp_path) -> None:
    runtime, _, conversation_id = seed_setup_runtime(tmp_path)
    app = create_app(runtime, ApiSettings(docs_enabled=False))
    stub = _PushServiceStub()
    device_key, p256dh, auth = _device()

    with TestClient(app) as client:
        app.state.push_service._client = httpx.AsyncClient(transport=httpx.MockTransport(stub))
        key = client.get("/api/push/key", headers=H).json()["public_key"]
        assert key == client.get("/api/push/key", headers=H).json()["public_key"]  # stable

        added = client.post(
            "/api/push/subscriptions",
            headers=H,
            json={"endpoint": ENDPOINT, "keys": {"p256dh": p256dh, "auth": auth}, "label": "Browser on Mac"},
        )
        assert added.status_code == 200, added.text
        listed = client.get("/api/push/subscriptions", headers=H).json()["subscriptions"]
        assert [s["label"] for s in listed] == ["Browser on Mac"]
        assert "endpoint" not in listed[0] and "keys" not in listed[0]

        _append_approval(runtime, conversation_id, "req-1")
        client.get("/api/alerts", headers=H)  # projects the approval into an alert
        assert _wait_for(lambda: len(stub.requests) == 1)

        request = stub.requests[0]
        assert str(request.url) == ENDPOINT
        assert request.headers["content-encoding"] == "aes128gcm"
        assert request.headers["authorization"].endswith(f", k={key}")
        assert request.headers["urgency"] == "normal"
        assert request.headers["ttl"] == str(24 * 3600)
        payload = json.loads(decrypt(request.content, device_key, auth))
        assert payload["title"] == "tool_call: Approve draft send"
        assert payload["url"] == f"/ui?tenantId=tenant_a&conversation={conversation_id}"

        # Listing again re-publishes nothing new: still one push.
        client.get("/api/alerts", headers=H)
        time.sleep(0.3)
        assert len(stub.requests) == 1

        removed = client.post("/api/push/subscriptions/remove", headers=H, json={"endpoint": ENDPOINT})
        assert removed.json() == {"removed": True}
        assert client.get("/api/push/subscriptions", headers=H).json()["subscriptions"] == []


def test_a_device_that_unsubscribed_is_forgotten(tmp_path) -> None:
    runtime, _, _ = seed_setup_runtime(tmp_path)
    app = create_app(runtime, ApiSettings(docs_enabled=False))
    stub = _PushServiceStub(status=410)
    _, p256dh, auth = _device()

    with TestClient(app) as client:
        app.state.push_service._client = httpx.AsyncClient(transport=httpx.MockTransport(stub))
        client.post("/api/push/subscriptions", headers=H, json={"endpoint": ENDPOINT, "keys": {"p256dh": p256dh, "auth": auth}})
        result = client.post("/api/push/test", headers=H, json={"endpoint": ENDPOINT})
        assert result.json() == {"result": "gone"}
        assert client.get("/api/push/subscriptions", headers=H).json()["subscriptions"] == []


def test_subscriptions_are_validated(tmp_path) -> None:
    runtime, _, _ = seed_setup_runtime(tmp_path)
    app = create_app(runtime, ApiSettings(docs_enabled=False))
    _, p256dh, auth = _device()

    with TestClient(app) as client:
        internal = client.post(
            "/api/push/subscriptions",
            headers=H,
            json={"endpoint": "https://10.0.0.5/hook", "keys": {"p256dh": p256dh, "auth": auth}},
        )
        assert internal.status_code == 400
        bad_key = client.post(
            "/api/push/subscriptions", headers=H, json={"endpoint": ENDPOINT, "keys": {"p256dh": "AAAA", "auth": auth}}
        )
        assert bad_key.status_code == 400
        missing = client.post("/api/push/subscriptions", headers=H, json={"endpoint": ENDPOINT})
        assert missing.status_code == 400
        unknown = client.post("/api/push/test", headers=H, json={"endpoint": ENDPOINT})
        assert unknown.status_code == 404


# --- device sessions ---------------------------------------------------------------------


class _Config:
    """Just the config store calls PushService makes."""

    def __init__(self) -> None:
        self.values: dict[tuple[str, str], object] = {}

    async def get_config(self, tenant_id, key):
        return self.values.get((tenant_id, key))

    async def set_config(self, tenant_id, key, value):
        self.values[(tenant_id, key)] = value

    async def delete_config(self, tenant_id, key):
        return self.values.pop((tenant_id, key), None) is not None

    async def list_config_keys(self, tenant_id, prefix=""):
        return sorted(k for t, k in self.values if t == tenant_id and k.startswith(prefix))


def _subscribe(service: PushService, endpoint: str, device_id: str | None) -> Subscription:
    _, p256dh, auth = _device()
    return asyncio.run(
        service.subscribe(
            "tenant_a", endpoint=endpoint, p256dh=p256dh, auth=auth, user_id=None,
            label="", origin="https://cell.example", device_id=device_id,
        )
    )


def test_signing_a_device_out_forgets_its_subscriptions() -> None:
    service = PushService(_Config())
    _subscribe(service, ENDPOINT + "-phone", "dev-phone")
    _subscribe(service, ENDPOINT + "-phone-2", "dev-phone")
    _subscribe(service, ENDPOINT + "-laptop", "dev-laptop")
    assert asyncio.run(service.remove_for_device("tenant_a", "dev-phone")) == 2
    assert asyncio.run(service.remove_for_device("tenant_b", "dev-laptop")) == 0  # ids are per tenant
    assert [s.device_id for s in asyncio.run(service.list("tenant_a"))] == ["dev-laptop"]


def test_a_revoked_or_vanished_device_gets_no_pushes() -> None:
    config = _Config()
    stub = _PushServiceStub()
    service = PushService(config, client=httpx.AsyncClient(transport=httpx.MockTransport(stub)))
    config.values[("tenant_a", "device.dev-live")] = {"revoked": False}
    config.values[("tenant_a", "device.dev-revoked")] = {"revoked": True}
    _subscribe(service, ENDPOINT + "-live", "dev-live")
    _subscribe(service, ENDPOINT + "-revoked", "dev-revoked")
    _subscribe(service, ENDPOINT + "-vanished", "dev-vanished")  # no device record at all
    _subscribe(service, ENDPOINT + "-tab", None)  # a plain browser tab: not linked to a device

    assert asyncio.run(service.deliver(_record())) == 2
    assert sorted(str(r.url).rsplit("-", 1)[1] for r in stub.requests) == ["live", "tab"]
    # Subscriptions from signed-out devices are cleaned up, not just skipped.
    assert sorted(s.device_id or "tab" for s in asyncio.run(service.list("tenant_a"))) == ["dev-live", "tab"]


def test_the_device_check_can_come_from_device_sessions() -> None:
    # After the device-sessions merge this is DeviceService.is_live (expired sessions included).
    calls: list[str] = []

    async def is_live(tenant_id: str, device_id: str) -> bool:
        calls.append(device_id)
        return device_id != "dev-expired"

    stub = _PushServiceStub()
    service = PushService(_Config(), client=httpx.AsyncClient(transport=httpx.MockTransport(stub)), device_is_live=is_live)
    _subscribe(service, ENDPOINT + "-a", "dev-live")
    _subscribe(service, ENDPOINT + "-b", "dev-live")
    _subscribe(service, ENDPOINT + "-c", "dev-expired")

    assert asyncio.run(service.deliver(_record())) == 2
    assert sorted(calls) == ["dev-expired", "dev-live"]  # asked once per device per send

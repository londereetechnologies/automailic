"""The installable web app: manifest, service worker and the tags that point at them."""

from __future__ import annotations

from fastapi.testclient import TestClient

from automailic.api import ApiSettings, create_app
from automailic.web.routes import APP_STATIC_ROOT

from tests.support_setup_runtime import seed_setup_runtime


def _client(tmp_path) -> TestClient:
    runtime, _, _ = seed_setup_runtime(tmp_path)
    return TestClient(create_app(runtime, ApiSettings(docs_enabled=False)))


def test_manifest_opens_the_workspace_for_the_installing_tenant(tmp_path) -> None:
    with _client(tmp_path) as client:
        response = client.get("/ui/manifest.webmanifest", params={"tenantId": "tenant_a"})

    assert response.status_code == 200
    assert response.headers["content-type"].startswith("application/manifest+json")
    manifest = response.json()
    assert manifest["start_url"] == "/ui?tenantId=tenant_a"
    assert manifest["id"] == manifest["start_url"]
    assert manifest["scope"] == "/ui"
    assert manifest["display"] == "standalone"
    sizes = {icon["sizes"] for icon in manifest["icons"]}
    assert {"192x192", "512x512"} <= sizes
    assert any(icon["purpose"] == "maskable" for icon in manifest["icons"])


def test_manifest_ignores_a_malformed_tenant(tmp_path) -> None:
    with _client(tmp_path) as client:
        manifest = client.get("/ui/manifest.webmanifest", params={"tenantId": "x\"><script>"}).json()
        bare = client.get("/ui/manifest.webmanifest").json()

    assert manifest["start_url"] == "/ui"
    assert bare["start_url"] == "/ui"


def test_manifest_icons_and_offline_page_are_served(tmp_path) -> None:
    with _client(tmp_path) as client:
        manifest = client.get("/ui/manifest.webmanifest").json()
        for icon in manifest["icons"]:
            assert client.get(icon["src"]).status_code == 200, icon["src"]
        for path in (
            "/static/app/apple-touch-icon.png",
            "/static/app/offline.html",
            "/static/app/register-sw.js",
        ):
            assert client.get(path).status_code == 200, path


def test_service_worker_may_control_the_workspace_and_is_not_cached(tmp_path) -> None:
    with _client(tmp_path) as client:
        response = client.get("/ui/sw.js")

    assert response.status_code == 200
    assert response.headers["content-type"].startswith("text/javascript")
    assert response.headers["service-worker-allowed"] == "/ui"
    assert response.headers["cache-control"] == "no-cache"


def test_service_worker_leaves_api_and_streams_alone() -> None:
    # The fetch handler must only take over page loads; intercepting /api would get in the
    # way of event streams and long polls.
    source = (APP_STATIC_ROOT / "sw.js").read_text()
    assert 'event.request.mode !== "navigate"' in source


def test_notification_taps_reach_the_open_workspace() -> None:
    # The service worker hands a tapped notification's link to an open workspace window as a
    # message; the frontend listens for the same message type (frontend/src/lib/notify.ts).
    worker = (APP_STATIC_ROOT / "sw.js").read_text()
    frontend = (APP_STATIC_ROOT.parents[4] / "frontend" / "src" / "lib" / "notify.ts").read_text()
    assert 'type: "automailic:open"' in worker
    assert 'OPEN_MESSAGE = "automailic:open"' in frontend


def test_workspace_page_links_the_manifest_and_registers_optionally(tmp_path) -> None:
    with _client(tmp_path) as client:
        html = client.get("/ui", params={"tenantId": "tenant_a"}).text

    assert '<link rel="manifest" href="/ui/manifest.webmanifest?tenantId=tenant_a"' in html
    assert 'rel="apple-touch-icon"' in html
    assert 'name="theme-color"' in html
    assert '<script src="/static/app/register-sw.js" defer></script>' in html
    register = (APP_STATIC_ROOT / "register-sw.js").read_text()
    # Optional by design: skipped in iframes (mail add-ins) and where unsupported.
    assert "window.self !== window.top" in register
    assert '"serviceWorker" in navigator' in register


# --- Android app links (Trusted Web Activity) --------------------------------------------

_FINGERPRINT = ":".join(["AB"] * 32)


def test_asset_links_vouch_for_the_configured_android_app(tmp_path, monkeypatch) -> None:
    monkeypatch.setenv("AUTOMAILIC_ANDROID_APP_PACKAGE", "com.automailic.app")
    # Two certificates (upload key and Play App Signing), lower case and padded: normalised.
    monkeypatch.setenv("AUTOMAILIC_ANDROID_CERT_SHA256", f" {_FINGERPRINT.lower()} , {':'.join(['01'] * 32)}")
    runtime, _, _ = seed_setup_runtime(tmp_path)
    # Public even where every API call needs a session: Android fetches it signed out.
    with TestClient(create_app(runtime, ApiSettings(docs_enabled=False, require_session=True))) as client:
        response = client.get("/.well-known/assetlinks.json")

    assert response.status_code == 200
    assert response.headers["content-type"].startswith("application/json")
    assert response.json() == [
        {
            "relation": ["delegate_permission/common.handle_all_urls"],
            "target": {
                "namespace": "android_app",
                "package_name": "com.automailic.app",
                "sha256_cert_fingerprints": [_FINGERPRINT, ":".join(["01"] * 32)],
            },
        }
    ]


def test_asset_links_are_absent_until_an_app_is_configured(tmp_path, monkeypatch) -> None:
    monkeypatch.delenv("AUTOMAILIC_ANDROID_APP_PACKAGE", raising=False)
    monkeypatch.delenv("AUTOMAILIC_ANDROID_CERT_SHA256", raising=False)
    with _client(tmp_path) as client:
        assert client.get("/.well-known/assetlinks.json").status_code == 404


def test_asset_links_refuse_malformed_settings(tmp_path, monkeypatch) -> None:
    with _client(tmp_path) as client:
        for package, fingerprints in (
            ("com.automailic.app", "not-a-fingerprint"),
            ("com.automailic.app", _FINGERPRINT + ",AB:CD"),
            ("automailic", _FINGERPRINT),
            ('com.x"y', _FINGERPRINT),
        ):
            monkeypatch.setenv("AUTOMAILIC_ANDROID_APP_PACKAGE", package)
            monkeypatch.setenv("AUTOMAILIC_ANDROID_CERT_SHA256", fingerprints)
            assert client.get("/.well-known/assetlinks.json").status_code == 404, (package, fingerprints)


def test_install_offer_is_caught_before_the_app_bundle_runs() -> None:
    register = (APP_STATIC_ROOT / "register-sw.js").read_text()
    assert "beforeinstallprompt" in register
    assert "__automailicInstallPrompt" in register


def test_a_push_marks_the_app_icon() -> None:
    worker = (APP_STATIC_ROOT / "sw.js").read_text()
    assert "setAppBadge" in worker

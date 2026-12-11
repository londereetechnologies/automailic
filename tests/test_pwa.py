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

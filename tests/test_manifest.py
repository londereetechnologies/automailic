"""Unit tests for the Outlook add-in manifest/artifact generator.

These assert the generator produces structurally valid, well-formed manifests
across the three deployment scenarios, derives stable add-in IDs, gates the SSO
opt-in, and emits scenario-appropriate directions. (Authoritative XSD validation
is done by ``npx office-addin-manifest validate`` in the deployment runbook; here
we cover the logic the generator owns.)
"""

from __future__ import annotations

import uuid
from xml.etree import ElementTree

import pytest
from pydantic import ValidationError

from automailic.manifest import (
    OFFICE_SSO_CLIENT_IDS,
    OutlookDeploymentScenario,
    OutlookManifestConfig,
    admin_deployment_directions,
    azure_registration_directions,
    deployment_runbook,
    render_outlook_manifest,
    validate_manifest_xml,
)


def _config(**overrides) -> OutlookManifestConfig:
    base = {"public_url": "https://automailic.example.com"}
    base.update(overrides)
    return OutlookManifestConfig(**base)


# --------------------------------------------------------------------------- #
# Config validation
# --------------------------------------------------------------------------- #


def test_public_url_must_be_https():
    with pytest.raises(ValidationError):
        OutlookManifestConfig(public_url="http://localhost:3000")


def test_public_url_trailing_slash_normalized():
    cfg = _config(public_url="https://automailic.example.com/")
    assert cfg.public_url == "https://automailic.example.com"


def test_sso_requires_client_id():
    with pytest.raises(ValidationError):
        OutlookManifestConfig(public_url="https://x.com", sso=True)


def test_invalid_explicit_id_rejected():
    with pytest.raises(ValidationError):
        OutlookManifestConfig(public_url="https://x.com", add_in_id="not-a-guid")


def test_bad_permissions_rejected():
    with pytest.raises(ValidationError):
        OutlookManifestConfig(public_url="https://x.com", permissions="ReadEverything")


# --------------------------------------------------------------------------- #
# Derived values
# --------------------------------------------------------------------------- #


def test_add_in_id_is_deterministic_per_source_url():
    a = _config().resolved_id
    b = _config().resolved_id
    assert a == b
    # valid GUID
    uuid.UUID(a)


def test_distinct_source_urls_yield_distinct_ids():
    local = OutlookManifestConfig(public_url="https://localhost:3000").resolved_id
    server = OutlookManifestConfig(public_url="https://automailic.example.com").resolved_id
    assert local != server


def test_explicit_id_overrides_derivation():
    forced = "12345678-1234-1234-1234-123456789abc"
    assert _config(add_in_id=forced).resolved_id == forced


def test_application_id_uri_only_with_sso():
    assert _config().application_id_uri is None
    cfg = _config(sso=True, client_id="11111111-2222-3333-4444-555555555555")
    assert cfg.application_id_uri == "api://automailic.example.com/11111111-2222-3333-4444-555555555555"


def test_provider_name_defaults_to_app_name():
    assert _config(app_name="Acme Mail").resolved_provider_name == "Acme Mail"
    assert _config(app_name="Acme Mail", provider_name="Acme Inc").resolved_provider_name == "Acme Inc"


# --------------------------------------------------------------------------- #
# Manifest rendering
# --------------------------------------------------------------------------- #


def test_manifest_is_well_formed_and_passes_structural_validation():
    for scenario in OutlookDeploymentScenario:
        cfg = _config(scenario=scenario)
        xml = render_outlook_manifest(cfg)
        ElementTree.fromstring(xml)  # well-formed
        assert validate_manifest_xml(xml) == []


def test_manifest_embeds_derived_id_and_taskpane_url():
    cfg = _config()
    xml = render_outlook_manifest(cfg)
    assert f"<Id>{cfg.resolved_id}</Id>" in xml
    assert cfg.taskpane_url in xml
    assert "ShowTaskpane" in xml


def test_source_location_before_supports_pinning():
    # Office schema requires SourceLocation to precede SupportsPinning in an Action.
    xml = render_outlook_manifest(_config())
    assert xml.index("<SourceLocation resid=\"TaskpaneUrl\"/>") < xml.index("<SupportsPinning>")


def test_compose_surface_toggle():
    assert "MessageComposeCommandSurface" in render_outlook_manifest(_config(include_compose=True))
    assert "MessageComposeCommandSurface" not in render_outlook_manifest(_config(include_compose=False))


def test_sso_block_present_only_when_enabled():
    assert "WebApplicationInfo" not in render_outlook_manifest(_config())
    cfg = _config(sso=True, client_id="11111111-2222-3333-4444-555555555555")
    xml = render_outlook_manifest(cfg)
    assert "<WebApplicationInfo>" in xml
    assert "<Id>11111111-2222-3333-4444-555555555555</Id>" in xml
    assert "api://automailic.example.com/11111111-2222-3333-4444-555555555555" in xml
    assert "access_as_user" in xml


def test_xml_escaping_of_app_name():
    cfg = _config(app_name="A&B <Mail>")
    xml = render_outlook_manifest(cfg)
    ElementTree.fromstring(xml)  # must stay well-formed despite metacharacters
    assert "A&amp;B" in xml
    assert "<Mail>" not in xml.replace("<Mailbox", "")  # raw '<Mail>' never injected


def test_app_domains_present_only_when_backend_origin_differs():
    same = render_outlook_manifest(_config())
    assert "<AppDomains>" not in same
    diff = render_outlook_manifest(_config(backend_url="https://api.example.com"))
    assert "<AppDomain>https://api.example.com</AppDomain>" in diff


def test_validation_flags_http_url():
    bad = render_outlook_manifest(_config()).replace("https://automailic.example.com", "http://automailic.example.com")
    issues = validate_manifest_xml(bad)
    assert any("non-HTTPS" in issue for issue in issues)


def test_validation_flags_malformed_xml():
    assert validate_manifest_xml("<OfficeApp>broken") != []


# --------------------------------------------------------------------------- #
# Directions
# --------------------------------------------------------------------------- #


def test_backend_session_directions_make_no_expose_api_demands():
    text = azure_registration_directions(_config())
    assert "No \"Expose an API\" changes are required" in text
    assert "access_as_user" not in text


def test_sso_directions_walk_expose_api_and_pre_authorize_office_ids():
    cfg = _config(sso=True, client_id="11111111-2222-3333-4444-555555555555")
    text = azure_registration_directions(cfg)
    assert "Expose an API" in text
    assert "access_as_user" in text
    assert cfg.application_id_uri in text
    # every well-known Office client id is listed for pre-authorization
    for client_id, _label in OFFICE_SSO_CLIENT_IDS:
        assert client_id in text


def test_admin_directions_reference_integrated_apps_and_manifest_filename():
    text = admin_deployment_directions(_config(scenario=OutlookDeploymentScenario.ORG), "manifest-outlook.xml")
    assert "Integrated apps" in text
    assert "manifest-outlook.xml" in text


def test_runbook_local_includes_sideload_and_cert_trust_not_admin():
    text = deployment_runbook(_config(scenario=OutlookDeploymentScenario.LOCAL, public_url="https://localhost:3000"))
    assert "aka.ms/olksideload" in text
    # One-time trust of automailic's local certificate authority (automailic/tls.py).
    assert "local certificate authority" in text and "automailic tls trust" in text
    assert "Organization-wide deployment" not in text


def test_runbook_org_includes_admin_deployment():
    text = deployment_runbook(_config(scenario=OutlookDeploymentScenario.ORG))
    assert "Organization-wide deployment" in text
    assert "aka.ms/olksideload" in text  # sideload still offered for piloting

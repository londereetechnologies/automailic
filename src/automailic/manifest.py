"""Generate Outlook add-in artifacts (manifest XML + deployment directions).

This is the "system to generate the artifacts" an operator needs to launch the
Automailic plugin surface inside Outlook. It is deliberately pure (no FastAPI,
no Typer, no I/O beyond what the caller does) so it is trivially testable and
reusable from the CLI, the setup agent, or a future web endpoint.

Three deployment scenarios are supported, matching ``docs/deployment-sketch.md``:

* ``local``  — the add-in is sideloaded against a localhost Automailic instance
  (``https://localhost:<port>``). Personal / development use.
* ``server`` — the add-in points at a self-hosted Automailic server on a real
  HTTPS origin; sideloaded per-user or admin-deployed to a pilot group.
* ``org``    — the same server manifest, deployed organization-wide via the
  Microsoft 365 admin center (centralized deployment).

Authentication defaults to the backend-session / MSAL-popup flow already
implemented in :mod:`automailic.plugin_api` (no Azure "Expose an API" changes
required). Office single sign-on is opt-in: set ``sso=True`` (and supply the
Entra ``client_id``) to emit the ``<WebApplicationInfo>`` block and the matching
Azure runbook.

The manifest is the *classic* Outlook add-in XML, which is the format Outlook
centralized deployment and ``aka.ms/olksideload`` both fully support. The newer
unified JSON manifest can be added later behind the same config object.
"""

from __future__ import annotations

import uuid
from enum import StrEnum
from urllib.parse import urlsplit
from xml.etree import ElementTree
from xml.sax.saxutils import escape, quoteattr

from pydantic import BaseModel, ConfigDict, model_validator

from automailic.branding import DEFAULT_BRANDING

# Stable namespace for deriving a deterministic add-in GUID from the source URL.
# Deriving (rather than randomly generating) means re-running the generator for
# the same origin yields the same <Id>, so Microsoft treats it as an *update*
# of the existing add-in rather than a brand-new one.
_ADDIN_ID_NAMESPACE = uuid.UUID("6b2a9c1e-4f3d-4a8b-9c0d-1e2f3a4b5c6d")

# Well-known Microsoft Office client application IDs to pre-authorize for the
# add-in's "access_as_user" scope when Office SSO is enabled. These are stable,
# Microsoft-published GUIDs shared by every Office add-in that uses SSO. Verify
# against the current Microsoft list before relying on them:
# https://learn.microsoft.com/office/dev/add-ins/develop/register-sso-add-in-aad-v2#authorize-the-add-in
OFFICE_SSO_CLIENT_IDS: tuple[tuple[str, str], ...] = (
    ("d3590ed6-52b3-4102-aeff-aad2292ab01c", "Microsoft Office (desktop)"),
    ("ea5a67f6-b6f3-4338-b240-c655ddc3cc8e", "Microsoft Office"),
    ("57fb890c-0dab-4253-a5e0-7188c88b2bb4", "Office on the web (SharePoint)"),
    ("08e18876-6177-487e-b8b5-cf950c1e598c", "Office on the web"),
    ("bc59ab01-8403-45c6-8796-ac3ef710b3e3", "Outlook on the web"),
    ("93d53678-613d-4013-afc1-62e9e444a0a5", "Office on the web (other)"),
    ("27922004-5251-4030-b22d-91ecd9a37ea4", "Outlook mobile"),
)


class OutlookDeploymentScenario(StrEnum):
    LOCAL = "local"
    SERVER = "server"
    ORG = "org"


class ManifestConfigError(ValueError):
    """Raised when the supplied manifest configuration cannot produce a valid add-in."""


def _normalize_origin(url: str, *, field: str) -> str:
    """Validate an HTTPS origin/URL and return it without a trailing slash."""
    cleaned = url.strip().rstrip("/")
    if not cleaned:
        raise ManifestConfigError(f"{field} is required")
    parts = urlsplit(cleaned)
    if parts.scheme != "https":
        # Office refuses to load add-in content over plain HTTP, including on
        # localhost — automailic serves HTTPS everywhere (see tls.py).
        raise ManifestConfigError(
            f"{field} must be an https:// URL (Outlook will not load add-in content over http); got {cleaned!r}"
        )
    if not parts.netloc:
        raise ManifestConfigError(f"{field} must include a host; got {cleaned!r}")
    return cleaned


def _origin_of(url: str) -> str:
    parts = urlsplit(url)
    return f"{parts.scheme}://{parts.netloc}"


class OutlookManifestConfig(BaseModel):
    """Everything needed to render an Outlook add-in manifest + its directions."""

    model_config = ConfigDict(extra="forbid")

    scenario: OutlookDeploymentScenario = OutlookDeploymentScenario.LOCAL

    # Origin that serves the add-in's static shell + icons (the SourceLocation
    # host). For ``local`` this is the localhost instance; for server/org it is
    # the public Automailic URL.
    public_url: str

    # Where the shell's JavaScript talks to at runtime. Defaults to public_url;
    # set it only when the API is served from a different origin than the shell.
    backend_url: str | None = None

    app_name: str = DEFAULT_BRANDING["app_name"]
    provider_name: str | None = None
    description: str = "Automailic — see live agent activity, approve actions, and chat in context alongside your email."
    support_url: str | None = None
    version: str = "1.0.0.0"

    # Route the manifest points at for the taskpane shell. The shell itself is
    # built separately; until it ships the manifest validates but renders blank.
    taskpane_path: str = "/outlook/taskpane.html"
    # Directory (under public_url) serving icon-16/32/64/80/128.png.
    icon_base_path: str = "/static/outlook"

    permissions: str = "ReadItem"
    include_compose: bool = True
    requirement_min_version: str = "1.5"
    locale: str = "en-US"

    # Explicit GUID override; otherwise derived deterministically from the URL.
    add_in_id: str | None = None

    # Office single sign-on (opt-in).
    sso: bool = False
    client_id: str | None = None
    tenant_id: str | None = None

    @model_validator(mode="after")
    def _validate(self) -> OutlookManifestConfig:
        object.__setattr__(self, "public_url", _normalize_origin(self.public_url, field="public_url"))
        if self.backend_url is not None:
            object.__setattr__(self, "backend_url", _normalize_origin(self.backend_url, field="backend_url"))
        if not self.taskpane_path.startswith("/"):
            raise ManifestConfigError("taskpane_path must start with '/'")
        if not self.icon_base_path.startswith("/"):
            raise ManifestConfigError("icon_base_path must start with '/'")
        if self.permissions not in {"Restricted", "ReadItem", "ReadWriteItem", "ReadWriteMailbox"}:
            raise ManifestConfigError(f"unsupported permissions value {self.permissions!r}")
        if self.add_in_id is not None:
            try:
                object.__setattr__(self, "add_in_id", str(uuid.UUID(self.add_in_id)))
            except ValueError as exc:
                raise ManifestConfigError(f"add_in_id must be a GUID; got {self.add_in_id!r}") from exc
        if self.sso and not self.client_id:
            raise ManifestConfigError("sso=True requires client_id (the Entra application/client ID)")
        return self

    # -- derived ---------------------------------------------------------------

    @property
    def resolved_provider_name(self) -> str:
        return (self.provider_name or self.app_name).strip()

    @property
    def resolved_backend_url(self) -> str:
        return self.backend_url or self.public_url

    @property
    def backend_origin(self) -> str:
        return _origin_of(self.resolved_backend_url)

    @property
    def taskpane_url(self) -> str:
        return f"{self.public_url}{self.taskpane_path}"

    @property
    def resolved_id(self) -> str:
        if self.add_in_id:
            return self.add_in_id
        return str(uuid.uuid5(_ADDIN_ID_NAMESPACE, self.taskpane_url))

    @property
    def application_id_uri(self) -> str | None:
        if not self.sso or not self.client_id:
            return None
        host = urlsplit(self.public_url).netloc
        return f"api://{host}/{self.client_id}"

    def icon_url(self, size: int) -> str:
        return f"{self.public_url}{self.icon_base_path}/icon-{size}.png"


# --------------------------------------------------------------------------- #
# Manifest rendering
# --------------------------------------------------------------------------- #


def _attr(value: str) -> str:
    """Quote a value for use as an XML attribute (includes surrounding quotes)."""
    return quoteattr(value)


def render_outlook_manifest(config: OutlookManifestConfig) -> str:
    """Render the classic Outlook add-in manifest XML for ``config``."""

    app_name = escape(config.app_name)
    provider = escape(config.resolved_provider_name)
    description = escape(config.description)
    support_url = config.support_url or config.public_url

    sso_block = ""
    if config.sso:
        scopes = "\n".join(
            f"          <Scope>{escape(scope)}</Scope>"
            for scope in ("openid", "profile", "access_as_user")
        )
        sso_block = (
            "      <WebApplicationInfo>\n"
            f"        <Id>{escape(config.client_id or '')}</Id>\n"
            f"        <Resource>{escape(config.application_id_uri or '')}</Resource>\n"
            "        <Scopes>\n"
            f"{scopes}\n"
            "        </Scopes>\n"
            "      </WebApplicationInfo>\n"
        )

    compose_extension = ""
    if config.include_compose:
        compose_extension = f"""            <ExtensionPoint xsi:type="MessageComposeCommandSurface">
              <OfficeTab id="TabDefault">
                <Group id="automailicGroupCompose">
                  <Label resid="GroupLabel"/>
                  <Control xsi:type="Button" id="automailicOpenCompose">
                    <Label resid="ButtonLabel"/>
                    <Supertip>
                      <Title resid="ButtonTip"/>
                      <Description resid="ButtonTipDesc"/>
                    </Supertip>
                    <Icon>
                      <bt:Image size="16" resid="Icon16"/>
                      <bt:Image size="32" resid="Icon32"/>
                      <bt:Image size="80" resid="Icon80"/>
                    </Icon>
                    <Action xsi:type="ShowTaskpane">
                      <SourceLocation resid="TaskpaneUrl"/>
                    </Action>
                  </Control>
                </Group>
              </OfficeTab>
            </ExtensionPoint>
"""

    app_domains = ""
    if config.backend_origin != config.public_url:
        app_domains = (
            "  <AppDomains>\n"
            f"    <AppDomain>{escape(config.backend_origin)}</AppDomain>\n"
            "  </AppDomains>\n"
        )

    return f"""<?xml version="1.0" encoding="UTF-8"?>
<OfficeApp
  xmlns="http://schemas.microsoft.com/office/appforoffice/1.1"
  xmlns:xsi="http://www.w3.org/2001/XMLSchema-instance"
  xmlns:bt="http://schemas.microsoft.com/office/officeappbasictypes/1.0"
  xmlns:mailappor="http://schemas.microsoft.com/office/mailappversionoverrides/1.0"
  xsi:type="MailApp">
  <Id>{config.resolved_id}</Id>
  <Version>{escape(config.version)}</Version>
  <ProviderName>{provider}</ProviderName>
  <DefaultLocale>{escape(config.locale)}</DefaultLocale>
  <DisplayName DefaultValue={_attr(config.app_name)}/>
  <Description DefaultValue={_attr(config.description)}/>
  <IconUrl DefaultValue={_attr(config.icon_url(64))}/>
  <HighResolutionIconUrl DefaultValue={_attr(config.icon_url(128))}/>
  <SupportUrl DefaultValue={_attr(support_url)}/>
{app_domains}  <Hosts>
    <Host Name="Mailbox"/>
  </Hosts>
  <Requirements>
    <Sets>
      <Set Name="Mailbox" MinVersion="{escape(config.requirement_min_version)}"/>
    </Sets>
  </Requirements>
  <FormSettings>
    <Form xsi:type="ItemRead">
      <DesktopSettings>
        <SourceLocation DefaultValue={_attr(config.taskpane_url)}/>
        <RequestedHeight>450</RequestedHeight>
      </DesktopSettings>
    </Form>
  </FormSettings>
  <Permissions>{escape(config.permissions)}</Permissions>
  <Rule xsi:type="RuleCollection" Mode="Or">
    <Rule xsi:type="ItemIs" ItemType="Message" FormType="Read"/>
  </Rule>
  <DisableEntityHighlighting>false</DisableEntityHighlighting>
  <VersionOverrides xmlns="http://schemas.microsoft.com/office/mailappversionoverrides" xsi:type="VersionOverridesV1_0">
    <VersionOverrides xmlns="http://schemas.microsoft.com/office/mailappversionoverrides/1.1" xsi:type="VersionOverridesV1_1">
      <Requirements>
        <bt:Sets DefaultMinVersion="{escape(config.requirement_min_version)}">
          <bt:Set Name="Mailbox"/>
        </bt:Sets>
      </Requirements>
      <Hosts>
        <Host xsi:type="MailHost">
          <DesktopFormFactor>
            <ExtensionPoint xsi:type="MessageReadCommandSurface">
              <OfficeTab id="TabDefault">
                <Group id="automailicGroupRead">
                  <Label resid="GroupLabel"/>
                  <Control xsi:type="Button" id="automailicOpenRead">
                    <Label resid="ButtonLabel"/>
                    <Supertip>
                      <Title resid="ButtonTip"/>
                      <Description resid="ButtonTipDesc"/>
                    </Supertip>
                    <Icon>
                      <bt:Image size="16" resid="Icon16"/>
                      <bt:Image size="32" resid="Icon32"/>
                      <bt:Image size="80" resid="Icon80"/>
                    </Icon>
                    <Action xsi:type="ShowTaskpane">
                      <SourceLocation resid="TaskpaneUrl"/>
                      <SupportsPinning>true</SupportsPinning>
                    </Action>
                  </Control>
                </Group>
              </OfficeTab>
            </ExtensionPoint>
{compose_extension}          </DesktopFormFactor>
        </Host>
      </Hosts>
      <Resources>
        <bt:Images>
          <bt:Image id="Icon16" DefaultValue={_attr(config.icon_url(16))}/>
          <bt:Image id="Icon32" DefaultValue={_attr(config.icon_url(32))}/>
          <bt:Image id="Icon80" DefaultValue={_attr(config.icon_url(80))}/>
        </bt:Images>
        <bt:Urls>
          <bt:Url id="TaskpaneUrl" DefaultValue={_attr(config.taskpane_url)}/>
        </bt:Urls>
        <bt:ShortStrings>
          <bt:String id="GroupLabel" DefaultValue={_attr(config.app_name)}/>
          <bt:String id="ButtonLabel" DefaultValue={_attr(f"Open {config.app_name}")}/>
          <bt:String id="ButtonTip" DefaultValue={_attr(config.app_name)}/>
        </bt:ShortStrings>
        <bt:LongStrings>
          <bt:String id="ButtonTipDesc" DefaultValue={_attr(f"Open the {config.app_name} thread panel for this message.")}/>
        </bt:LongStrings>
      </Resources>
{sso_block}    </VersionOverrides>
  </VersionOverrides>
</OfficeApp>
"""


def validate_manifest_xml(xml_text: str) -> list[str]:
    """Lightweight structural checks. Returns a list of problems ([] == OK).

    This is not a full XSD validation (use ``npx office-addin-manifest validate``
    for that, noted in the runbook). It catches the mistakes the generator could
    plausibly make: malformed XML, a missing/invalid ``<Id>``, no taskpane
    source, and any non-HTTPS URL slipping through.
    """
    issues: list[str] = []
    try:
        root = ElementTree.fromstring(xml_text)
    except ElementTree.ParseError as exc:
        return [f"not well-formed XML: {exc}"]

    ns = "{http://schemas.microsoft.com/office/appforoffice/1.1}"
    id_el = root.find(f"{ns}Id")
    if id_el is None or not (id_el.text or "").strip():
        issues.append("missing <Id>")
    else:
        try:
            uuid.UUID(id_el.text.strip())
        except ValueError:
            issues.append(f"<Id> is not a GUID: {id_el.text!r}")

    # <VersionOverrides> declares its own namespace, so match by local name.
    if not any(child.tag.rsplit("}", 1)[-1] == "VersionOverrides" for child in root):
        issues.append("missing <VersionOverrides>")

    # Every DefaultValue/text URL must be HTTPS.
    for el in root.iter():
        for value in (el.attrib.get("DefaultValue"), el.text):
            if value and value.strip().lower().startswith("http://"):
                issues.append(f"non-HTTPS URL not allowed: {value.strip()}")

    if "ShowTaskpane" not in xml_text:
        issues.append("no ShowTaskpane action found")

    return issues


# --------------------------------------------------------------------------- #
# Deployment directions (Markdown)
# --------------------------------------------------------------------------- #


def azure_registration_directions(config: OutlookManifestConfig) -> str:
    """What the operator must do to the Entra (Azure AD) app registration.

    In backend-session mode the requirements are minimal; with ``sso=True`` the
    "Expose an API" runbook is emitted instead.
    """
    host = urlsplit(config.public_url).netloc
    if not config.sso:
        return f"""## Azure / Entra app registration — backend-session auth (default)

The add-in authenticates to Automailic with the backend-session / MSAL-popup flow
already implemented in `plugin_api.py`. Microsoft Graph mail access uses the
existing Automailic Entra app registration (Microsoft Entra ID → App registrations
→ your Automailic app). **No "Expose an API" changes are required.**

Two things to confirm so the popup sign-in works from the add-in origin
(`{config.public_url}`):

1. **Authentication → Platform configurations → Single-page application.**
   Add a redirect URI for the add-in origin so MSAL can return the token to the
   taskpane:
   - `{config.public_url}/outlook/auth-callback.html`
2. **CORS on the Automailic backend.** The backend at `{config.backend_origin}`
   must allow the add-in origin (`{config.public_url}`) and the Outlook web
   origins (`https://outlook.office.com`, `https://outlook.office365.com`) so the
   shell's `fetch`/WebSocket calls succeed.

To switch to Office single sign-on later (no popup, silent token), re-run the
generator with `--sso --client-id <app-id>` and follow the SSO runbook it prints.
"""

    pre_auth = "\n".join(
        f"   - `{client_id}` — {label}" for client_id, label in OFFICE_SSO_CLIENT_IDS
    )
    tenant_line = (
        f"Tenant: `{config.tenant_id}`. " if config.tenant_id else ""
    )
    return f"""## Azure / Entra app registration — Office single sign-on (SSO)

{tenant_line}These steps wire the Automailic Entra app so Office can mint a token
for the add-in silently. They must be done **before** the manifest will load,
even for a local sideload.

Open **Microsoft Entra ID → App registrations → your Automailic app** (client ID
`{config.client_id}`) and:

1. **Expose an API → Application ID URI.** Set it to exactly:
   - `api://{host}/{config.client_id}`
   (this must match the `<Resource>` in the generated manifest).
2. **Expose an API → Add a scope.**
   - Scope name: `access_as_user`
   - Who can consent: **Admins and users**
   - Admin consent display name / description: "Allow Office to call the
     Automailic API as the signed-in user."
   - State: **Enabled**
3. **Expose an API → Authorized client applications.** Add each well-known Office
   client ID below and authorize the `access_as_user` scope for it (verify the
   current list at the Microsoft link in `manifest.py`):
{pre_auth}
4. **API permissions.** Keep the existing Microsoft Graph *delegated* mail
   permissions, then **Grant admin consent** for the tenant so users are not
   prompted individually.
5. **Authentication → Single-page application.** Add redirect URI
   `{config.public_url}/outlook/auth-callback.html` (used as a fallback when SSO
   is unavailable, e.g. some mobile clients).

The generated manifest already contains the matching `<WebApplicationInfo>`
block (Id = `{config.client_id}`, Resource = `api://{host}/{config.client_id}`).
"""


def _sideload_section(config: OutlookManifestConfig, manifest_filename: str) -> str:
    localhost_note = ""
    if config.scenario is OutlookDeploymentScenario.LOCAL:
        localhost_note = f"""
**Local TLS trust (one time).** The add-in source is `{config.public_url}`,
served with a certificate from Automailic' own local certificate authority. Before
sideloading, trust it once on this computer: click **Trust automailic on this
computer** in Automailic, or run `automailic tls trust` (the computer asks you to
confirm). Otherwise Outlook silently fails to load the taskpane. The Automailic
server must be running whenever the add-in is open.
"""
    return f"""## Per-user sideload (developers & testers){localhost_note}

1. Save `{manifest_filename}` locally.
2. Go to **https://aka.ms/olksideload** (opens Outlook's add-in manager
   directly; the "Add from URL" option has been removed by Microsoft).
3. Sign in if prompted → **My add-ins** tab.
4. Scroll to **Custom Add-ins** → **Add a custom add-in** → **Add from File**.
5. Select `{manifest_filename}` → accept the prompts.

The add-in appears immediately in Outlook on the web. Classic Outlook for Windows
can take up to 24h to show it (local manifest caching). To test on mobile,
sideload via the web steps above first, then open a message → **⋯ More options**.
"""


def admin_deployment_directions(config: OutlookManifestConfig, manifest_filename: str) -> str:
    """Microsoft 365 admin center centralized (organization-wide) deployment."""
    assignment = (
        "**Entire organization**, or **Specific users/groups** for a phased "
        "rollout (recommended for the first deployment)."
    )
    return f"""## Organization-wide deployment (Microsoft 365 admin)

**Prerequisites:** a Global Administrator, Exchange Administrator, or Integrated
Apps Administrator role; target mailboxes on Exchange Online. The add-in source
(`{config.public_url}`) must be a stable, publicly reachable HTTPS origin — a
localhost manifest **cannot** be centrally deployed.

1. Sign in to the **Microsoft 365 admin center** (https://admin.cloud.microsoft).
2. **Settings → Integrated apps** (click **Show all** if the nav is collapsed).
3. Click **Upload custom apps**.
4. App type: **Office Add-in** → **Upload manifest file (.xml) from device** →
   select `{manifest_filename}`. It validates on upload.
5. **Assign users:** {assignment}
6. **Accept permissions** (`{config.permissions}`{', Microsoft Graph SSO' if config.sso else ''}) → **Finish deployment**.

**Propagation** takes up to 24–72h to reach every desktop client; users may need
to relaunch Outlook. **Updating:** changing the web app code needs *no* re-upload;
changing manifest metadata (icons, labels, URLs, SSO) requires selecting the
add-in in Integrated apps and clicking **Update** with the regenerated XML.
"""


def deployment_runbook(config: OutlookManifestConfig, *, manifest_filename: str = "manifest-outlook.xml") -> str:
    """Compose the scenario-appropriate end-to-end runbook for an operator."""
    header = f"""# Outlook add-in deployment — {config.scenario.value} scenario

- **Add-in name:** {config.app_name}
- **Add-in ID (GUID):** {config.resolved_id}
- **Source (taskpane) URL:** {config.taskpane_url}
- **Backend API origin:** {config.backend_origin}
- **Auth model:** {"Office SSO (WebApplicationInfo)" if config.sso else "backend session / MSAL popup"}
- **Manifest file:** {manifest_filename}

> The generated manifest is valid, but the taskpane shell at
> `{config.taskpane_path}` and the icon assets under `{config.icon_base_path}/`
> are served by Automailic separately. Until that shell ships, Outlook loads the
> add-in button but the panel renders blank.
"""
    sections = [header, azure_registration_directions(config)]
    if config.scenario is OutlookDeploymentScenario.ORG:
        sections.append(admin_deployment_directions(config, manifest_filename))
        sections.append(_sideload_section(config, manifest_filename))
    else:
        sections.append(_sideload_section(config, manifest_filename))
        if config.scenario is OutlookDeploymentScenario.SERVER:
            sections.append(admin_deployment_directions(config, manifest_filename))

    sections.append(
        "## Validate the manifest (optional, requires Node)\n\n"
        f"```bash\nnpx -y office-addin-manifest validate {manifest_filename}\n```\n"
    )
    return "\n\n".join(section.rstrip() for section in sections) + "\n"

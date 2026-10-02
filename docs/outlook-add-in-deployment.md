# Outlook Add-in Deployment

How to generate the Outlook add-in artifacts that launch the Automailic plugin
surface inside Outlook, and how to deploy them in each of the three supported
contexts: **local**, **self-hosted server**, and **organization-wide**.

This is the operational companion to the architecture in
[email-client-integration.md](email-client-integration.md) (thin shell + user-
configured backend) and the deployment modes in
[deployment-sketch.md](deployment-sketch.md). The generator itself lives in
[`src/automailic/manifest.py`](../src/automailic/manifest.py) and is exposed as the
`automailic manifest outlook` CLI command.

> **Current gap (by design).** This pass ships the *artifact generator* and the
> *deployment directions* only. The taskpane shell that the manifest points at
> (`/outlook/taskpane.html`) and the icon assets (`/static/outlook/icon-*.png`)
> are served by Automailic separately and are not built yet. The generated
> manifest is schema-valid and installs cleanly — but until the shell ships,
> Outlook shows the ribbon button and the panel renders blank. Office single
> sign-on is likewise opt-in (`--sso`) and off by default.

---

## The artifact generator

```bash
automailic manifest outlook [OPTIONS]
```

It writes a classic Outlook add-in manifest (`manifest-outlook.xml`) and prints a
scenario-tailored runbook (Azure registration + sideload/admin steps). Classic
XML is used because it is the format Outlook centralized deployment and
`aka.ms/olksideload` both fully support; the newer unified JSON manifest can be
added later behind the same config object.

| Option | Default | Purpose |
|---|---|---|
| `--scenario` | `local` | `local` \| `server` \| `org` — selects URL defaults and which directions are emitted. |
| `--public-url` | local server URL | HTTPS origin serving the add-in shell + icons. Required for `server`/`org`. |
| `--backend-url` | = `--public-url` | Backend API origin, if served from a different host than the shell. |
| `--app-name` | `Automailic` | Add-in display name (ribbon label, taskpane title). |
| `--provider-name` | = app name | Company/provider name. |
| `--sso` | off | Emit Office SSO (`WebApplicationInfo`) + the Azure "Expose an API" runbook. |
| `--client-id` | — | Entra application (client) ID. **Required with `--sso`.** |
| `--tenant-id` | saved tenant | Entra tenant ID (used in directions only). |
| `--id` | derived | Override the add-in GUID. By default it is derived deterministically (UUIDv5) from the source URL, so regenerating for the same origin produces the same ID and Microsoft treats it as an *update*. |
| `--no-compose` | off | Omit the message-compose ribbon button (read surface only). |
| `--out` | `manifest-outlook.xml` | Manifest output path. |
| `--directions-out` | (stdout) | Write the runbook to a file instead of printing it. |

The command structurally validates its own output before writing. For an
authoritative XSD check (catches schema/ordering issues), run the Microsoft
validator — both generated variants pass it:

```bash
npx -y office-addin-manifest validate manifest-outlook.xml
```

---

## Scenario 1 — Local (sideload against localhost)

Personal / development use: the add-in loads from your running local Automailic
instance.

```bash
# Defaults --public-url to your saved local server (https://localhost:<port>)
automailic manifest outlook --scenario local
```

1. **Trust the local cert once.** The add-in source is `https://localhost:<port>`,
   served with Automailic' self-signed certificate ([tls.py](../src/automailic/tls.py)).
   Open that URL in your browser and accept the warning once — otherwise Outlook
   silently fails to load the taskpane. The server must be running whenever the
   add-in is open.
2. **Sideload** via `https://aka.ms/olksideload` → **My add-ins** → **Custom
   Add-ins** → **Add a custom add-in** → **Add from File** → pick
   `manifest-outlook.xml`.

Appears immediately in Outlook on the web; classic Outlook for Windows can take
up to 24h (local manifest caching). No Azure changes are required in the default
backend-session auth mode.

---

## Scenario 2 — Self-hosted server

A persistent Automailic server on a real HTTPS origin, installed per-user
(sideload) or pushed to a pilot group (admin).

```bash
automailic manifest outlook \
  --scenario server \
  --public-url https://automailic.mycompany.com
```

Requirements:
- The origin must be a stable, publicly reachable HTTPS URL with a valid
  (non-self-signed) certificate.
- The backend must set CORS to allow the add-in origin and the Outlook web
  origins (`https://outlook.office.com`, `https://outlook.office365.com`).

Then either sideload (as in Scenario 1, minus the cert-trust step) or deploy to a
pilot group via the admin steps in Scenario 3.

---

## Scenario 3 — Organization-wide

The same server manifest, deployed to everyone (or to security groups) by an
M365 admin. Recommended with Office SSO so users never see a sign-in popup.

```bash
automailic manifest outlook \
  --scenario org \
  --public-url https://automailic.mycompany.com \
  --sso --client-id <entra-app-client-id> \
  --tenant-id <entra-tenant-id>
```

**Admin deployment** (Microsoft 365 admin center):

1. Sign in to **https://admin.cloud.microsoft** as a Global Administrator,
   Exchange Administrator, or Integrated Apps Administrator.
2. **Settings → Integrated apps** (click **Show all** if the nav is collapsed).
3. **Upload custom apps** → app type **Office Add-in** → **Upload manifest file
   (.xml) from device** → select `manifest-outlook.xml`. It validates on upload.
4. **Assign users:** *Entire organization*, or *Specific users/groups* for a
   phased rollout (recommended for the first deployment — you can widen later
   without redeploying).
5. **Accept permissions** → **Finish deployment**.

Propagation takes up to 24–72h to reach every desktop client; users may need to
relaunch Outlook. **Updating:** web-app code changes need *no* re-upload; manifest
metadata changes (icons, labels, URLs, SSO) require selecting the add-in in
Integrated apps and clicking **Update** with the regenerated XML.

---

## Azure / Entra app registration

### Default — backend-session auth (no `--sso`)

The add-in authenticates to Automailic with the backend-session / MSAL-popup flow
in [`plugin_api.py`](../src/automailic/plugin_api.py). Microsoft Graph mail access
uses the **existing** Automailic Entra app registration (the one the setup agent
walks you through — see the Graph runbook in
[`builtin_skills.py`](../src/automailic/builtin_skills.py)). **No "Expose an API"
changes are needed.** Confirm only:

- **Authentication → Single-page application** redirect URI:
  `https://<your-host>/outlook/auth-callback.html`
- **Backend CORS** allows the add-in origin and the Outlook web origins.

### Opt-in — Office single sign-on (`--sso`)

SSO mints the token silently (no popup) but requires Azure changes **before** the
manifest will load, even for a local sideload. On the Automailic Entra app:

1. **Expose an API → Application ID URI:** set to `api://<host>/<client_id>`
   (must match the manifest's `<Resource>`).
2. **Add a scope** `access_as_user`, consentable by admins and users.
3. **Authorized client applications:** add each well-known Office client ID and
   authorize `access_as_user`. The current list is maintained in
   [`manifest.py`](../src/automailic/manifest.py) (`OFFICE_SSO_CLIENT_IDS`) with a
   link to the authoritative Microsoft doc — verify it before relying on it.
4. **API permissions:** keep the Graph delegated mail permissions and **Grant
   admin consent** for the tenant.

The generated manifest already contains the matching `<WebApplicationInfo>`
block. The exact, current steps (with your values filled in) are printed by the
generator and can be saved with `--directions-out`.

---

## Troubleshooting

| Symptom | Likely cause |
|---|---|
| Button appears, panel is blank | Expected for now — the taskpane shell isn't built yet (see the gap note above). |
| Taskpane fails to load on localhost | Self-signed cert not trusted in the browser, or the local server isn't running. |
| Add-in doesn't appear after admin deploy | Within the 24–72h propagation window; have the user relaunch Outlook. |
| SSO returns 13xxx errors | Application ID URI / `WebApplicationInfo` `<Resource>` mismatch, or Office client IDs not pre-authorized. |
| `office-addin-manifest validate` fails | Re-run the generator; do not hand-edit the XML. File an issue with the validator output. |

## See also

- [email-client-integration.md](email-client-integration.md) — the thin-shell architecture.
- [deployment-sketch.md](deployment-sketch.md) — local / cloud / plugin / library modes.
- [tasks/completed/phase6/6.3-outlook-plugin.md](../tasks/completed/phase6/6.3-outlook-plugin.md) — the full add-in task list (shell, context bridge, badge — the remaining work).

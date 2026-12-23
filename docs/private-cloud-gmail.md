# Move a Gmail workspace to a private cloud server

**Status:** Draft. The pieces are tested on their own (see "What has been checked" at the end).
The whole path hasn't been run end to end yet.

This walks through moving an Automailic workspace that runs on a laptop and reads a Gmail
mailbox onto an always-on Azure VM that:

- **is not reachable from the internet.** Only devices on your Tailscale network (your tailnet)
  can open it. No app port is open on the VM.
- **lets you sign in with your Google account**, on a phone as well as a computer.

There are two locks in a row. To reach the page at all, a device has to be signed in to your
tailnet. You can sign in to the Tailscale app with Google. To get into Automailic, you then sign
in with Google again. That sign-in is accepted only from your own Google OAuth client, and only
for the address of a user or mailbox in the workspace.

```
phone / laptop ──(Tailscale, WireGuard)──► Azure VM ─► Tailscale Serve (HTTPS, *.ts.net)
                                                     └► Automailic container ──► Gmail (IMAP/SMTP)
```

Background reading: [customer-hosted.md](customer-hosted.md) (the Azure template, §4.6 for
Tailscale), [container-deployment.md §2a](container-deployment.md) (Google sign-in) and
[migration.md](migration.md) (moving a workspace).

---

## 0. Before you start

| You need | Notes |
|---|---|
| An Azure subscription, and the Azure CLI signed in (`az account show`) | Owner, or Contributor + User Access Administrator, on the resource group. |
| A **signed release** that includes Google sign-in | The VM runs only images signed by this repository's release workflow, pinned by digest ([customer-hosted.md §2](customer-hosted.md)). Take the digest from the release notes. |
| A Tailscale account | The free Personal plan is enough. You can sign up with your Google account. |
| A Google Cloud project | Only for the OAuth client that sign-in uses. It needs no Gmail permissions and no client secret. |
| The workspace you are moving, on the laptop | e.g. `AUTOMAILIC_HOME=~/.automailic-gmail-test2`. |

**Cost.** One `Standard_B2s` VM, a 64 GB Premium SSD data disk, a static public IP (used only
for outbound traffic in this mode) and a Key Vault. Check current prices with the
[Azure pricing calculator](https://azure.microsoft.com/pricing/calculator/). A smaller VM size
(`vmSize`) works for a single mailbox.

Set these once in your shell:

```bash
RG=automailic
LOCATION=eastus
TAILNET=tail1234.ts.net          # Tailscale admin console → DNS
MACHINE=automailic
HOST="$MACHINE.$TAILNET"
```

---

## 1. Tailscale

1. Install Tailscale on your **laptop** and your **phone** (App Store / Play Store) and sign in
   to both with the same account, e.g. *Sign in with Google*.
2. In the [admin console](https://login.tailscale.com/admin) → **DNS**: turn on **MagicDNS** and
   **HTTPS Certificates**. Copy the tailnet DNS name into `TAILNET` above.
3. **Settings → Keys → Generate auth key**: one-off (not reusable), **pre-approved**, expiring in
   1 hour. Keep it for step 4. It is used once, when the VM joins.

A personal tailnet lets every device on it reach every other device, which here means your
laptop, your phone and the VM. To limit the VM further, tag it and add an access rule, for
example `{"action": "accept", "src": ["autogroup:member"], "dst": ["tag:automailic:443"]}`.

## 2. Google sign-in client

Follow [container-deployment.md §2a](container-deployment.md):

- OAuth consent screen: **External**, publishing status **Testing**, and your Google address as
  the only **test user**.
- Client type **Web application**, with
  - Authorized JavaScript origins: `https://automailic.tail1234.ts.net` (your `$HOST`)
  - Authorized redirect URIs: `https://automailic.tail1234.ts.net/ui`

Copy the **client ID** (`…apps.googleusercontent.com`).

The moved mailbox keeps its app password, so signing in needs nothing more. To add further
mailboxes by signing in to them (such as a work Microsoft 365 one), follow
[container-deployment.md §2b](container-deployment.md) and pass `googleClientSecret=…` and/or
`entraClientSecret=…` on the deployment command line. For Gmail, that also means leaving *Testing*.

If Google refuses the `ts.net` address for the origin or redirect URI, put your own domain in
front instead. That isn't covered here.

## 3. Parameters

```bash
cp deploy/azure/main.example.bicepparam deploy/azure/main.bicepparam
```

Edit `deploy/azure/main.bicepparam`:

```bicep
using 'main.bicep'

param image = 'ghcr.io/londereetechnologies/automailic@sha256:<digest from the release notes>'

param accessMode = 'tailscale'
param tailscaleMachineName = 'automailic'
param tailnetDnsName = 'tail1234.ts.net'

param googleClientId = '<client ID>.apps.googleusercontent.com'
param ownerEmail = '<your Gmail address>'

// param agentBaseUrl = 'https://api.anthropic.com'

param adminSshPublicKey = 'ssh-ed25519 AAAA… you@laptop'
```

Remove the `dnsLabel` and the two `entra…` lines from the copy. `ownerEmail` must be the Google
address you sign in with. For a Gmail mailbox that is usually the mailbox's own address, and
sign-in also accepts the address of any mailbox the workspace user owns.

## 4. Deploy

```bash
az group create --name "$RG" --location "$LOCATION"
```

The encryption root and the Tailscale auth key are passed **only on this first deployment**.
Paste the auth key when prompted:

```bash
az deployment group create --resource-group "$RG" \
  --template-file deploy/azure/main.bicep \
  --parameters deploy/azure/main.bicepparam \
  --parameters masterKey="$(openssl rand -base64 32)" \
  --parameters tailscaleAuthKey="$(read -rs k && echo "$k")"
```

First boot takes a few minutes. It installs Docker, prepares the data disk, checks the image
signature, reads the keys from Key Vault and joins the tailnet. Watch it:

```bash
az vm run-command invoke -g "$RG" -n vm-automailic --command-id RunShellScript \
  --scripts "journalctl -u automailic -n 40 --no-pager; docker ps --format '{{.Names}} {{.Status}}'"
```

When `automailic-tailscale-1` is up, the machine appears in the Tailscale admin console. Turn off
**key expiry** for it there, unless you tagged it. From the laptop (on the tailnet):

```bash
curl -fsS "https://$HOST/health"
```

## 5. Move the workspace

### 5.1 Export on the laptop

Stop the laptop's server first (quit the desktop app, or stop `automailic serve`). Then export.
This also **hands off** the mailbox: the laptop stops watching it, so the two deployments never
both act on the same mail ([migration.md](migration.md)).

```bash
AUTOMAILIC_HOME=~/.automailic-gmail-test2 automailic migrate export -o ~/automailic-move.acbak
```

If the command fails with `ModuleNotFoundError: No module named 'automailic'`, the virtual
environment's editable install points at a checkout that has moved. Run `pip install -e .` again
from the repository, inside that environment.

It asks for a bundle passphrase (12+ characters). The bundle includes the Gmail app password, so
treat it like a password-manager export.

### 5.2 Upload it for the VM

The VM has no SSH open, so the bundle goes through a temporary private storage container, with a
one-hour read-only link:

```bash
SA="automailicmove$RANDOM"
az storage account create -g "$RG" -n "$SA" --sku Standard_LRS \
  --allow-blob-public-access false --min-tls-version TLS1_2
```

```bash
az storage container create --account-name "$SA" -n handoff
```

```bash
az storage blob upload --account-name "$SA" -c handoff -n move.acbak -f ~/automailic-move.acbak
```

```bash
BUNDLE_URL=$(az storage blob generate-sas --account-name "$SA" -c handoff -n move.acbak \
  --permissions r --https-only --full-uri -o tsv \
  --expiry "$(date -u -v+1H +%Y-%m-%dT%H:%MZ 2>/dev/null || date -u -d '+1 hour' +%Y-%m-%dT%H:%MZ)")
```

### 5.3 Import on the VM

Write the import script:

```bash
cat > /tmp/automailic-import.sh <<'SH'
set -euo pipefail
dest=/srv/automailic/data/move.acbak
curl -fsS -o "$dest" "$BUNDLE_URL"
chown 10001:10001 "$dest"
chmod 600 "$dest"
docker exec -e AUTOMAILIC_MIGRATION_PASSPHRASE automailic-automailic-1 \
  automailic migrate import /data/move.acbak
rm -f "$dest"
systemctl restart automailic
SH
```

Then run it as a managed run command. The link and the passphrase go in as **protected
parameters**, so Azure doesn't keep them in the run command's history. Paste the bundle
passphrase when prompted:

```bash
az vm run-command create -g "$RG" --vm-name vm-automailic --name import-workspace \
  --script @/tmp/automailic-import.sh --timeout-in-seconds 900 \
  --protected-parameters name=BUNDLE_URL value="$BUNDLE_URL" \
  --protected-parameters name=AUTOMAILIC_MIGRATION_PASSPHRASE value="$(read -rs p && echo "$p")"
```

```bash
az vm run-command show -g "$RG" --vm-name vm-automailic --name import-workspace \
  --instance-view --query "instanceView.{state:executionState, exit:exitCode, out:output, err:error}"
```

### 5.4 Clean up

```bash
az vm run-command delete -g "$RG" --vm-name vm-automailic --name import-workspace --yes
```

```bash
az storage account delete -g "$RG" -n "$SA" --yes
```

```bash
rm -P ~/automailic-move.acbak /tmp/automailic-import.sh
```

## 6. Sign in from your phone

1. Turn Tailscale on in the phone app.
2. Open `https://automailic.tail1234.ts.net/ui` (your `$HOST`) in Safari or Chrome.
3. Tap **Continue with Google** and pick your account.
4. **Add to Home Screen.** The installed app is a remembered device: it stays signed in while
   you use it (30 days idle, 90 days at most). You can sign it out from any other device.

Do the same on the laptop. The laptop's local workspace is now handed off and watches nothing.
Keep it until you are happy with the cloud copy, then delete it.

## 7. If something goes wrong

| Symptom | Likely cause |
|---|---|
| `start.sh` says *no sign-in configured* | `googleClientId` (or both Entra IDs) not set. |
| *has not joined your tailnet yet* | The auth key was missing, expired or already used. Make a new one, redeploy with `tailscaleAuthKey=…`, restart the service. |
| Page doesn't load on the phone | Tailscale is off on the phone, or HTTPS Certificates are off in the tailnet. |
| Google says `redirect_uri_mismatch` | The redirect URI on the Google client isn't exactly `https://<HOST>/ui`. |
| *this Google sign-in was issued to a different app* | `googleClientId` is a different client than the one the page used. |
| *no account in this workspace for …* | You signed in with a Google address that isn't `ownerEmail` or the mailbox address. |
| Gmail shows "needs sign-in" after the move | The mailbox's credential didn't travel (exported with `--no-secrets`?). Re-enter the Gmail app password in the web UI. |

**Going back to the laptop:** `automailic migrate resume` on the laptop takes the mail back. Stop
the VM first (`az vm deallocate -g "$RG" -n vm-automailic`) so the two never watch at once.

---

## What has been checked

- Google sign-in: unit and API tests (`tests/test_google_sign_in.py`). These cover a token for
  another client, wrong issuer, expiry, unverified email, an unknown account, and Google
  refused when no client ID is set. The real call to Google's tokeninfo endpoint is not
  exercised by the tests.
- Azure template: `az bicep build` and `az bicep lint` are clean. The scripts pass `shellcheck`.
  `docker compose config` shows the `tailscale` profile publishes no port.
- **Not yet done:** a real deployment, a real tailnet join, a real Google redirect, and a real
  migration import on the VM.

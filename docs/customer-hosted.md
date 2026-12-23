# Run Automailic in your own Azure subscription

**Status:** Draft: passes Azure's what-if preflight, not yet deployed end to end (see §10) · **Companion
to:** [container-deployment.md](container-deployment.md) (the container contract) and
[deployment-runbook.md](deployment-runbook.md) (the hardening checklist)

This guide is for an organization that runs Automailic **itself**, in its own Azure
subscription, from a signed release. You install it, you hold every key, and you decide when to
upgrade. The Automailic maintainers get no account, no role and no data from your deployment.

What you get, from [`deploy/azure/main.bicep`](../deploy/azure/main.bicep):

- one Ubuntu 24.04 VM (Trusted Launch: secure boot + vTPM) running the Automailic container;
- HTTPS in front of it, one of two ways (`accessMode`):
  - **`public`** (default): Caddy with an automatic Let's Encrypt certificate, on the internet;
  - **`tailscale`**: Tailscale Serve, reachable **only from devices on your tailnet**, with no app
    port open to the internet (§4.6);
- a separate managed data disk for the workspace (mail, your automation program, encrypted
  secrets), kept if the VM is deleted, with a delete lock;
- a Key Vault holding the encryption root, read at start-up by the VM's managed identity;
- a firewall that opens only ports 80 and 443 (`public`) or only WireGuard's UDP port
  (`tailscale`). SSH stays closed unless you open it.

The VM checks the image's signature on **every start** and refuses to run anything this project's
release workflow didn't sign.

---

## 1. Who can see what

| Party | What they can see | Why |
|---|---|---|
| **Automailic maintainers** | **Nothing from your deployment.** No role in your subscription, no telemetry, no remote access, no update push. | The template grants roles only to the VM's own identity. The app has no analytics or phone-home code. You pull upgrades; nothing is pushed to you. |
| | Anonymous download counts of the public image | GitHub's registry statistics. GitHub itself sees the pulling IP address. |
| **You (your Azure admins)** | Everything | It's your subscription. Anyone with Contributor on the resource group, the VM (`run-command` runs as root) or the Key Vault can read the workspace. Scope those roles to the people who run it. |
| **Microsoft (Azure)** | What any cloud provider can | Data is on Azure disks, encrypted at rest by the platform. |
| **Your model provider** (Anthropic, OpenAI, …) | The mail and prompts the agent sends it | Unavoidable while the agent uses a hosted model. Use a provider and plan with zero data retention, or a model you host. |
| **Your mail provider** | What it already has | Automailic reads and sends through it. |
| **Let's Encrypt and the public** | Your server's **hostname** | Every certificate is published in Certificate Transparency logs. Don't put anything sensitive in the hostname. |

**Telemetry:** none by default, and there is no setting that turns any on. Container logs stay on
the VM (Docker's `local` driver, rotated). The audit trail (`GET /api/audit`) stays in your
workspace. If you want logs centrally, ship them to *your* Log Analytics workspace yourself.

---

## 2. Verify a release before you use it

Every release on GitHub lists the image **digest** (`ghcr.io/londereetechnologies/automailic@sha256:…`).
Always deploy the digest, never a tag such as `1.4.0`: a tag can be moved; a digest can't.

Check the signature with [cosign](https://docs.sigstore.dev/cosign/system_config/installation/):

```bash
IMAGE=ghcr.io/londereetechnologies/automailic@sha256:<digest from the release notes>
```

```bash
cosign verify "$IMAGE" \
  --certificate-identity-regexp '^https://github\.com/londereetechnologies/automailic/\.github/workflows/release\.yml@refs/tags/v' \
  --certificate-oidc-issuer https://token.actions.githubusercontent.com
```

This proves the image was built and signed by this repository's release workflow, from a
version tag, and recorded in the public Sigstore transparency log. A build from a branch, a fork,
or a maintainer's laptop fails this check.

Optionally check the build provenance (which commit, which workflow run) and the SBOM with the
GitHub CLI:

```bash
gh attestation verify "oci://$IMAGE" --repo londereetechnologies/automailic
```

```bash
gh attestation verify "oci://$IMAGE" --repo londereetechnologies/automailic \
  --predicate-type https://spdx.dev/Document/v2.3
```

You don't strictly have to run these yourself: the VM runs the same cosign check on every start.
But checking before you deploy means a bad digest fails on your laptop, not at boot.

---

## 3. Before you start

You need:

- an Azure subscription, and on the target resource group either **Owner**, or **Contributor**
  plus **User Access Administrator** (the template creates one role assignment, for the VM's own
  identity, and a delete lock);
- the [Azure CLI](https://learn.microsoft.com/cli/azure/install-azure-cli) with Bicep
  (`az bicep install`);
- an SSH public key (Azure requires one for a Linux VM; SSH itself stays closed);
- a model provider API key (Anthropic, OpenAI or any OpenAI-compatible endpoint).

Pick a resource group, a region and a DNS label. Your server's address will be
`https://<dnsLabel>.<region>.cloudapp.azure.com`, unless you use your own hostname (§4.3).

```bash
RG=automailic
LOCATION=westeurope
DNS_LABEL=acme-automailic   # must be unique in the region
HOST="$DNS_LABEL.$LOCATION.cloudapp.azure.com"
```

---

## 4. Install

### 4.1 Register the sign-in app (Entra ID or Google)

**Signing in with Google instead?** Create a Google OAuth "Web application" client as in
[container-deployment.md §2a](container-deployment.md), with redirect URI `https://<HOST>/ui`,
and set `googleClientId` instead of the two Entra IDs. You can also set both.

Automailic can sign you in with your organization's Entra ID. Sign-in is pinned to one app in one
directory, so an account from any other directory can't get in
([container-deployment.md §2](container-deployment.md)).

1. Entra admin center → **App registrations** → **New registration**.
2. Name it (e.g. *Automailic sign-in*) and choose **Accounts in this organizational directory
   only**.
3. **Authentication** → **Add a platform** → **Single-page application** → redirect URI
   `https://<HOST>/ui` (exactly; `$HOST` from §3).
4. **API permissions**: `User.Read` (delegated) is all sign-in needs.
5. Note the **Application (client) ID** and the **Directory (tenant) ID**.

Connecting a mailbox later may use a separate app registration with mail permissions; the
setup flow in the web UI walks you through that.

### 4.2 Fill in the parameters

```bash
cp deploy/azure/main.example.bicepparam deploy/azure/main.bicepparam
```

Edit `deploy/azure/main.bicepparam`: the image digest (§2), `dnsLabel`, the two Entra IDs, your
sign-in email as `ownerEmail`, and your SSH public key. Every parameter is described in
[`main.bicep`](../deploy/azure/main.bicep).

### 4.3 Optional: your own hostname

Set `customHostname` (e.g. `mail-agent.example.com`), and before deploying create a DNS
**CNAME** from it to `<dnsLabel>.<region>.cloudapp.azure.com`. Use that hostname in the Entra
redirect URI instead.

### 4.4 Deploy

The first deployment is the **only** time you pass the encryption root. It is generated on your
machine, sent once to your Key Vault, and never shown or saved anywhere else:

```bash
az group create --name "$RG" --location "$LOCATION"
```

```bash
az deployment group create --resource-group "$RG" \
  --template-file deploy/azure/main.bicep \
  --parameters deploy/azure/main.bicepparam \
  --parameters masterKey="$(openssl rand -base64 32)"
```

To store the model API key in Key Vault too (rather than typing it into the web UI), add
`llmApiKey="$(read -rs k && echo "$k")"` and paste the key when prompted.

The deployment prints `url` and `signInRedirectUri`. First boot takes a few minutes: the VM
installs Docker, prepares the data disk, verifies the image signature, fetches the key and
obtains the HTTPS certificate.

Check progress without SSH:

```bash
az vm run-command invoke -g "$RG" -n vm-automailic --command-id RunShellScript \
  --scripts "systemctl status automailic --no-pager; journalctl -u automailic -n 50 --no-pager"
```

### 4.5 First sign-in

1. Open the `url` output (`https://<HOST>/ui`) and sign in with the account you set as
   `ownerEmail`.
2. Set the model endpoint and key if you didn't pass them at deploy time.
3. Connect your mailbox.
4. **Set a recovery passphrase and export a first backup** (§6). Do this before you rely on it.

### 4.6 Private access with Tailscale (`accessMode = 'tailscale'`)

Use this when the server should not be reachable from the internet at all. The VM joins your
[tailnet](https://tailscale.com/) and serves HTTPS on `https://<machine>.<tailnet>.ts.net`
through Tailscale Serve. Only devices signed in to your tailnet can open it. Your phone runs the
Tailscale app, which you can sign in to with your Google account. The app's own sign-in (Google
or Entra) still applies on top, so reaching the page is not enough to get in.

What changes:

| | `public` | `tailscale` |
|---|---|---|
| Inbound ports | TCP 80, 443 | UDP 41641 only (WireGuard; answers only authenticated tailnet peers, and is optional) |
| Front end | Caddy, Let's Encrypt | Tailscale Serve, certificate for the `ts.net` name |
| Hostname | `<dnsLabel>.<region>.cloudapp.azure.com` or yours | `<tailscaleMachineName>.<tailnetDnsName>` |
| Graph push (`enableGraphPush`) | works | ignored: Microsoft can't reach the server, so mail is polled |

Before deploying, in the [Tailscale admin console](https://login.tailscale.com/admin):

1. **DNS:** turn on **MagicDNS** and **HTTPS Certificates**. Note your tailnet DNS name
   (e.g. `tail1234.ts.net`): it is `tailnetDnsName`.
2. **Settings → Keys → Generate auth key:** one-off (not reusable), **pre-approved**, 1-hour
   expiry. Add a tag (e.g. `tag:automailic`) if your access controls use tags. A tagged node's
   key doesn't expire; an untagged one does, so for an untagged node turn off key expiry on the
   machine after it joins.

Set `accessMode = 'tailscale'`, `tailnetDnsName`, and optionally `tailscaleMachineName`
(default `automailic`); `dnsLabel` isn't needed. On the first deployment pass the auth key with
the encryption root:

```bash
az deployment group create --resource-group "$RG" \
  --template-file deploy/azure/main.bicep \
  --parameters deploy/azure/main.bicepparam \
  --parameters masterKey="$(openssl rand -base64 32)" \
  --parameters tailscaleAuthKey="$(read -rs k && echo "$k")"
```

The key is stored in Key Vault and used only until the VM has joined. The node's identity then
lives on the data disk (`/srv/automailic/tailscale`), so it keeps its name across restarts,
redeploys and VM replacement. You can delete the auth key afterwards.

The certificate for the `ts.net` name is also published in Certificate Transparency logs, so the
machine and tailnet names are public, even though nobody outside the tailnet can connect.

A step-by-step for moving a laptop workspace onto this setup and signing in from a phone is in
[private-cloud-gmail.md](private-cloud-gmail.md).

---

## 5. Upgrade

Upgrades happen only when you run them.

1. Read the release notes, take the new **digest**, and verify it (§2).
2. Snapshot the data disk, so you can roll back the data as well as the code:

   ```bash
   az snapshot create -g "$RG" -n "automailic-before-$(date +%Y%m%d)" \
     --source "$(az disk show -g "$RG" -n disk-automailic-data --query id -o tsv)"
   ```

3. Put the new digest in `main.bicepparam` (`param image = …@sha256:<new>`) and redeploy
   **without `masterKey`**, so the stored key stays as it is:

   ```bash
   az deployment group create --resource-group "$RG" \
     --template-file deploy/azure/main.bicep --parameters deploy/azure/main.bicepparam
   ```

4. Restart the service. It re-reads its settings, verifies the new image's signature, and
   replaces the container:

   ```bash
   az vm run-command invoke -g "$RG" -n vm-automailic --command-id RunShellScript \
     --scripts "systemctl restart automailic && journalctl -u automailic -n 20 --no-pager"
   ```

5. Open the app and check it's healthy (`https://<HOST>/health`).

**Rolling back:** redeploy the previous digest and restart. If the new version had already
changed the database, restore the snapshot first (stop the VM, swap the data disk for one created
from the snapshot, start the VM).

The same redeploy-then-restart step applies any setting change (Entra IDs, model endpoint,
Graph push).

**Updating the deployment scripts themselves.** The VM's first-boot setup (`deploy/azure/vm/*`)
is fixed when the VM is created; Azure refuses to change it afterwards. If a release changes
those scripts, the release notes will say so. To apply them, delete the VM only (`az vm delete`;
the data disk is kept and locked) and redeploy. The new VM mounts the existing disk.

---

## 6. Backups and restore

Two independent layers. Use both.

**1. Automailic's encrypted backup (portable).** In the web UI, set a **recovery passphrase** and
export a backup (or `POST /api/backups/export`). The archive holds your automation program and,
for a full backup, your mail content and history. It is encrypted under your passphrase and
**contains no secrets** (API keys and mail passwords are re-entered after a restore). Store it
outside this subscription. Without the passphrase nobody, including the maintainers, can open it,
so keep the passphrase somewhere you won't lose it.

**2. Disk snapshots (fast rollback).** `az snapshot create` as in §5, or Azure Backup on the data
disk. A snapshot is a copy of the live disk. Mail content on it is protected only by Azure's
platform encryption, and the secrets on it are encrypted under the key in Key Vault. **Treat a
snapshot plus Key Vault access as full access**, and restrict who can read snapshots.

**Restore drill (do it once).** Deploy into a second resource group with a new `masterKey`, sign
in, import the backup archive, re-enter the model key and mailbox credentials, and check your
rules and recent mail are there. Then delete the drill resource group.

---

## 7. Keys

- The **encryption root** (`automailic-master-key` in Key Vault) wraps the key that encrypts every
  stored secret. Only the VM's managed identity can read it. Key Vault keeps deleted secrets for
  90 days and has purge protection, so a mistaken delete is recoverable.
- **Don't replace it in place.** The stored data key is wrapped under the current root, and the
  server fails closed (refuses to start) when the root doesn't match. If you must change it
  (e.g. an admin with Key Vault access has left), export a backup, deploy a fresh instance with a
  new `masterKey`, import the backup, re-enter credentials, and rotate the upstream credentials
  (mailbox, model key) at their source. See
  [secret-security.md §9](secret-security.md) and [deployment-runbook.md §7](deployment-runbook.md).
- If the secret is missing, the VM refuses to start rather than letting the app create an
  unprotected key file on the data disk.

---

## 8. Day-to-day operations

| Task | How |
|---|---|
| Service status and logs | `az vm run-command invoke … --scripts "journalctl -u automailic -n 100 --no-pager"` |
| App logs | `… --scripts "docker logs --tail 200 automailic-automailic-1"` (front end: `automailic-caddy-1` or `automailic-tailscale-1`) |
| Restart | `… --scripts "systemctl restart automailic"` |
| OS security updates | Ubuntu's unattended upgrades are on by default. Reboot occasionally (`az vm restart`); the service starts on boot. |
| Audit trail | `GET /api/audit` in the app |
| Temporarily open SSH | Redeploy with `sshSourceAddressPrefix='<your IP>/32'`; redeploy without it afterwards. |

---

## 9. How it works (for reviewers)

- **Settings live in VM tags, secrets in Key Vault.** `start.sh` reads the VM's own tags from the
  instance metadata service and fetches the secrets with the managed identity on every start. It
  writes the container environment to `/run` (memory only, root-only). The first-boot
  configuration holds only scripts, no settings.
- **Fail closed.** The service won't start if the image isn't pinned by digest, if its signature
  doesn't match the expected release workflow, or if the encryption root is missing.
- **Container hardening** follows [container-deployment.md](container-deployment.md): uid 10001,
  read-only root filesystem, all capabilities dropped, `no-new-privileges`. The app runs in
  proxy-TLS mode behind Caddy, which always requires sign-in, keeps CSRF and rate limits, and
  marks cookies `Secure`. Only Caddy's fixed address may set forwarded headers.
- **One instance only.** The workspace is SQLite on a local block disk and the app must never run
  twice against it, which is why this is a single VM rather than an autoscaling service.

Files: [`deploy/azure/main.bicep`](../deploy/azure/main.bicep), [`deploy/azure/vm/`](../deploy/azure/vm/),
[`.github/workflows/release.yml`](../.github/workflows/release.yml).

---

## 10. Known limits

- **Not yet deployed end to end.** The template builds and lints cleanly (Bicep 0.49.2), the
  scripts pass shellcheck, and Azure's `what-if` preflight accepted the template (every resource
  would be created; nothing was). A first real deployment (first boot, certificate, sign-in) may
  still surface fixes. Please report anything that breaks.
- **The encryption root is visible to root on the VM.** Docker stores a container's environment
  in its configuration on the OS disk (root-only, platform-encrypted). Reading the key from a
  file (`AUTOMAILIC_MASTER_KEY_FILE`) instead is a planned improvement.
- **x86-64 only** (`linux/amd64` images).
- **Images are reproducible where practical.** Timestamps are fixed to the commit time, but Python
  dependencies are not locked yet, so two builds of the same tag can differ. The signature, not a
  rebuild, is what proves where an image came from.
- **Gmail add-on plugin sessions aren't pinned to a Google client ID yet.** Web sign-in with
  Google is pinned (`googleClientId`). Don't install the Gmail add-on against a `public`
  instance until plugin sessions are pinned too.
- **Tailscale mode is new and hasn't been deployed end to end yet either.** The compose profile
  and scripts are checked locally; joining a real tailnet hasn't been exercised.
- **Private registry mirror.** To run from your own Azure Container Registry, copy the image with
  `cosign copy` (which keeps the signature and attestations) and grant the VM's identity
  `AcrPull`. The template doesn't automate this yet.

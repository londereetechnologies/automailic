# Automailic on Azure (customer-hosted)

Deploys one signed Automailic release into **your own** Azure subscription: a VM, a data disk,
a Key Vault and HTTPS. The full procedure, including verifying the release, upgrades and backups,
is in [docs/customer-hosted.md](../../docs/customer-hosted.md).

| File | What it is |
|---|---|
| `main.bicep` | The template. Every parameter is documented inline. |
| `main.example.bicepparam` | Parameter file to copy and fill in. |
| `vm/cloud-init.yaml` | First boot: packages, the scripts below, the service. Holds no settings or secrets. |
| `vm/prepare-disk.sh` | Formats the data disk only if it is blank, then mounts it at `/srv/automailic`. |
| `vm/install-cosign.sh` | Installs a pinned, checksum-verified cosign. |
| `vm/start.sh` | Every start: reads settings from the VM's tags and secrets from Key Vault, verifies the image signature, starts the containers. |
| `vm/compose.yaml` | The app and Caddy (TLS). |
| `vm/automailic.service` | systemd unit that runs `start.sh`. |

**Why Bicep, not Terraform:** it is native to Azure and needs only the Azure CLI. More
importantly, there's no state file: Terraform's state would hold the encryption root in plain
text in whatever backend stores it, which is one more place a customer's key could leak from.

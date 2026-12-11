#!/bin/bash
# Start (or restart) Automailic on this VM. Run by automailic.service on every boot and on
# every `systemctl restart automailic` (which is how an upgrade is applied).
#
# 1. Read this deployment's settings from the VM's own tags (instance metadata). The Bicep
#    template is the single source of truth: redeploying it changes the tags, and the next
#    restart picks them up. Nothing here is baked in at first boot.
# 2. Fetch the secrets from the customer's Key Vault with the VM's managed identity.
# 3. Refuse to run an image that isn't pinned by digest or isn't signed by the expected
#    release workflow (cosign keyless verification).
# 4. Start the app and Caddy (TLS) with docker compose.
#
# Secrets are written only to /run (tmpfs, root-only) and are never printed.
set -euo pipefail
umask 077

IMDS=http://169.254.169.254/metadata
RUN_DIR=/run/automailic
ENV_FILE=$RUN_DIR/automailic.env
COMPOSE_FILE=/etc/automailic/compose.yaml
CADDY_IP=172.31.255.2

log() { echo "automailic-start: $*" >&2; }
die() { log "$*"; exit 1; }

mkdir -p "$RUN_DIR"
chmod 700 "$RUN_DIR"

tags_json=$(curl -fsS --retry 5 -H Metadata:true "$IMDS/instance/compute/tagsList?api-version=2021-02-01")
tag() { jq -r --arg name "$1" '[.[] | select(.name == $name) | .value][0] // ""' <<< "$tags_json"; }

image=$(tag automailic-image)
signer=$(tag automailic-signer-identity-regexp)
issuer=$(tag automailic-signer-oidc-issuer)
caddy_image=$(tag automailic-caddy-image)
hostname=$(tag automailic-hostname)
vault=$(tag automailic-key-vault)
identity_resource_id=$(tag automailic-identity-resource-id)

[[ "$image" == *@sha256:* ]] || die "automailic-image must be pinned by digest (…@sha256:…), got '$image'"
[[ "$caddy_image" == *@sha256:* ]] || die "automailic-caddy-image must be pinned by digest, got '$caddy_image'"
[[ -n "$signer" && -n "$issuer" ]] || die "signer identity tags are missing"
[[ -n "$hostname" && -n "$vault" && -n "$identity_resource_id" ]] || die "hostname, key vault or identity tag is missing"
identity_param=$(jq -rn --arg id "$identity_resource_id" '$id | @uri')

# --- Key Vault (managed identity). A new role assignment can take a few minutes to apply, so
# retry 403s for a while on first boot.
vault_token() {
  curl -fsS -H Metadata:true \
    "$IMDS/identity/oauth2/token?api-version=2018-02-01&resource=https%3A%2F%2Fvault.azure.net&msi_res_id=${identity_param}" \
    | jq -r .access_token
}

# Prints the secret's value; prints nothing when the secret doesn't exist.
get_secret() {
  local name=$1 response code
  response=$(curl -sS -w $'\n%{http_code}' -H "Authorization: Bearer ${token}" \
    "https://${vault}.vault.azure.net/secrets/${name}?api-version=7.4")
  code=${response##*$'\n'}
  case "$code" in
    200) jq -r .value <<< "${response%$'\n'*}" ;;
    404) ;;
    *) return 1 ;;
  esac
}

master_key=""
for attempt in $(seq 1 30); do
  if token=$(vault_token) && [[ -n "$token" ]] && master_key=$(get_secret automailic-master-key); then
    break
  fi
  log "Key Vault not reachable yet (attempt $attempt); retrying"
  sleep 10
done
[[ -n "$master_key" ]] || die "secret 'automailic-master-key' is missing from Key Vault '$vault'; refusing to start (the app would otherwise mint an unprotected key file on the data disk)"
llm_api_key=$(get_secret automailic-llm-api-key) || die "could not read 'automailic-llm-api-key' from Key Vault"

# --- Signature check. Digest-pinned, so what is verified is exactly what is pulled and run.
cosign verify "$image" \
  --certificate-identity-regexp "$signer" \
  --certificate-oidc-issuer "$issuer" > /dev/null \
  || die "signature verification FAILED for $image; not starting"
log "signature verified for $image"

# --- Environment for the app container (docs/container-deployment.md §1 "Settings").
graph_push_url=""
if [[ "$(tag automailic-graph-push)" == "true" ]]; then
  graph_push_url="https://${hostname}/api/mail/webhooks/graph"
fi

write_var() {
  local value=$2
  [[ "$value" != *$'\n'* ]] || die "setting $1 contains a newline"
  printf '%s=%s\n' "$1" "$value"
}

{
  write_var AUTOMAILIC_MASTER_KEY "$master_key"
  write_var AUTOMAILIC_TLS_TERMINATED_BY_PROXY 1
  write_var AUTOMAILIC_FORWARDED_ALLOW_IPS "$CADDY_IP"
  write_var AUTOMAILIC_ENTRA_CLIENT_ID "$(tag automailic-entra-client-id)"
  write_var AUTOMAILIC_ENTRA_TENANT_ID "$(tag automailic-entra-tenant-id)"
  write_var AUTOMAILIC_OWNER_EMAIL "$(tag automailic-owner-email)"
  [[ -z "$(tag automailic-agent-base-url)" ]] || write_var AUTOMAILIC_AGENT_BASE_URL "$(tag automailic-agent-base-url)"
  [[ -z "$(tag automailic-agent-model)" ]] || write_var AUTOMAILIC_AGENT_MODEL "$(tag automailic-agent-model)"
  [[ -z "$llm_api_key" ]] || write_var AUTOMAILIC_LLM_API_KEY "$llm_api_key"
  [[ -z "$graph_push_url" ]] || write_var AUTOMAILIC_MAIL_WATCH_NOTIFICATION_URL "$graph_push_url"
} > "$ENV_FILE.tmp"
mv "$ENV_FILE.tmp" "$ENV_FILE"
unset master_key llm_api_key token

export AUTOMAILIC_IMAGE=$image CADDY_IMAGE=$caddy_image AUTOMAILIC_HOSTNAME=$hostname
docker compose -f "$COMPOSE_FILE" up -d --pull missing --remove-orphans
log "started $image at https://${hostname}"

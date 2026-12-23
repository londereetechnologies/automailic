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
# 4. Start the app and its front end with docker compose: Caddy (accessMode "public", HTTPS on
#    the internet) or Tailscale (accessMode "tailscale", HTTPS only inside your tailnet).
#
# Secrets are written only to /run (tmpfs, root-only) and are never printed.
set -euo pipefail
umask 077

IMDS=http://169.254.169.254/metadata
RUN_DIR=/run/automailic
ENV_FILE=$RUN_DIR/automailic.env
COMPOSE_FILE=/etc/automailic/compose.yaml
CADDY_IP=172.31.255.2
TAILSCALE_IP=172.31.255.4
TAILSCALE_STATE=/srv/automailic/tailscale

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
access_mode=$(tag automailic-access-mode)
access_mode=${access_mode:-public}
tailscale_image=$(tag automailic-tailscale-image)
google_client_id=$(tag automailic-google-client-id)
entra_client_id=$(tag automailic-entra-client-id)
entra_tenant_id=$(tag automailic-entra-tenant-id)

[[ "$image" == *@sha256:* ]] || die "automailic-image must be pinned by digest (…@sha256:…), got '$image'"
[[ "$caddy_image" == *@sha256:* ]] || die "automailic-caddy-image must be pinned by digest, got '$caddy_image'"
[[ -n "$signer" && -n "$issuer" ]] || die "signer identity tags are missing"
[[ -n "$hostname" && -n "$vault" && -n "$identity_resource_id" ]] || die "hostname, key vault or identity tag is missing"
[[ "$access_mode" == public || "$access_mode" == tailscale ]] || die "automailic-access-mode must be public or tailscale, got '$access_mode'"
if [[ "$access_mode" == tailscale ]]; then
  [[ "$tailscale_image" == *@sha256:* ]] || die "automailic-tailscale-image must be pinned by digest, got '$tailscale_image'"
  [[ "$hostname" == *.ts.net ]] || die "in tailscale mode the hostname must be <machine>.<tailnet>.ts.net, got '$hostname' (set tailnetDnsName)"
fi
# The container always enforces sign-in, so it needs at least one way to sign in.
[[ -n "$google_client_id" || ( -n "$entra_client_id" && -n "$entra_tenant_id" ) ]] \
  || die "no sign-in configured: set googleClientId, or entraClientId + entraTenantId"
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
# Only with the matching client ID: the app refuses a secret without one.
google_client_secret=""
if [[ -n "$google_client_id" ]]; then
  google_client_secret=$(get_secret automailic-google-client-secret) || die "could not read 'automailic-google-client-secret' from Key Vault"
fi
entra_client_secret=""
if [[ -n "$entra_client_id" ]]; then
  entra_client_secret=$(get_secret automailic-entra-client-secret) || die "could not read 'automailic-entra-client-secret' from Key Vault"
fi
tailscale_auth_key=""
if [[ "$access_mode" == tailscale ]]; then
  mkdir -p "$TAILSCALE_STATE"
  chmod 700 "$TAILSCALE_STATE"
  tailscale_auth_key=$(get_secret automailic-tailscale-auth-key) || die "could not read 'automailic-tailscale-auth-key' from Key Vault"
  # The key is needed only until the node has joined: its identity then lives on the data disk.
  if [[ -z "$tailscale_auth_key" && -z "$(ls -A "$TAILSCALE_STATE")" ]]; then
    die "this VM has not joined your tailnet yet and Key Vault has no 'automailic-tailscale-auth-key'"
  fi
fi

# --- Signature check. Digest-pinned, so what is verified is exactly what is pulled and run.
cosign verify "$image" \
  --certificate-identity-regexp "$signer" \
  --certificate-oidc-issuer "$issuer" > /dev/null \
  || die "signature verification FAILED for $image; not starting"
log "signature verified for $image"

# --- Environment for the app container (docs/container-deployment.md §1 "Settings").
graph_push_url=""
if [[ "$(tag automailic-graph-push)" == "true" ]]; then
  if [[ "$access_mode" == tailscale ]]; then
    # Microsoft can't reach a tailnet-only server; mail is polled instead.
    log "Graph push is off in tailscale mode (the server is not reachable from the internet)"
  else
    graph_push_url="https://${hostname}/api/mail/webhooks/graph"
  fi
fi
proxy_ip=$CADDY_IP
[[ "$access_mode" == public ]] || proxy_ip=$TAILSCALE_IP

write_var() {
  local value=$2
  [[ "$value" != *$'\n'* ]] || die "setting $1 contains a newline"
  printf '%s=%s\n' "$1" "$value"
}

{
  write_var AUTOMAILIC_MASTER_KEY "$master_key"
  write_var AUTOMAILIC_TLS_TERMINATED_BY_PROXY 1
  write_var AUTOMAILIC_FORWARDED_ALLOW_IPS "$proxy_ip"
  [[ -z "$entra_client_id" ]] || write_var AUTOMAILIC_ENTRA_CLIENT_ID "$entra_client_id"
  [[ -z "$entra_tenant_id" ]] || write_var AUTOMAILIC_ENTRA_TENANT_ID "$entra_tenant_id"
  [[ -z "$google_client_id" ]] || write_var AUTOMAILIC_GOOGLE_CLIENT_ID "$google_client_id"
  [[ -z "$google_client_secret" ]] || write_var AUTOMAILIC_GOOGLE_CLIENT_SECRET "$google_client_secret"
  [[ -z "$entra_client_secret" ]] || write_var AUTOMAILIC_ENTRA_CLIENT_SECRET "$entra_client_secret"
  write_var AUTOMAILIC_OWNER_EMAIL "$(tag automailic-owner-email)"
  [[ -z "$(tag automailic-agent-base-url)" ]] || write_var AUTOMAILIC_AGENT_BASE_URL "$(tag automailic-agent-base-url)"
  [[ -z "$(tag automailic-agent-model)" ]] || write_var AUTOMAILIC_AGENT_MODEL "$(tag automailic-agent-model)"
  [[ -z "$llm_api_key" ]] || write_var AUTOMAILIC_LLM_API_KEY "$llm_api_key"
  [[ -z "$graph_push_url" ]] || write_var AUTOMAILIC_MAIL_WATCH_NOTIFICATION_URL "$graph_push_url"
} > "$ENV_FILE.tmp"
mv "$ENV_FILE.tmp" "$ENV_FILE"

# --- Tailscale: join the tailnet (first start only) and serve HTTPS on the tailnet name.
# Userspace networking: the container needs no extra capabilities and no /dev/net/tun.
{
  if [[ "$access_mode" == tailscale ]]; then
    write_var TS_HOSTNAME "$(tag automailic-tailscale-machine-name)"
    [[ -z "$tailscale_auth_key" ]] || write_var TS_AUTHKEY "$tailscale_auth_key"
  fi
} > "$RUN_DIR/tailscale.env.tmp"
mv "$RUN_DIR/tailscale.env.tmp" "$RUN_DIR/tailscale.env"
# ${TS_CERT_DOMAIN} is filled in by the Tailscale container with this node's tailnet name.
cat > "$RUN_DIR/tailscale-serve.json" <<'JSON'
{"TCP": {"443": {"HTTPS": true}},
 "Web": {"${TS_CERT_DOMAIN}:443": {"Handlers": {"/": {"Proxy": "http://172.31.255.3:3000"}}}}}
JSON
unset master_key llm_api_key token tailscale_auth_key

export AUTOMAILIC_IMAGE=$image CADDY_IMAGE=$caddy_image TAILSCALE_IMAGE=$tailscale_image AUTOMAILIC_HOSTNAME=$hostname
# Switching modes: stop the other mode's front end first (it is in an inactive profile, so
# --remove-orphans would leave it running).
docker compose -f "$COMPOSE_FILE" --profile public --profile tailscale stop \
  "$([[ "$access_mode" == public ]] && echo tailscale || echo caddy)" 2>/dev/null || true
COMPOSE_PROFILES=$access_mode docker compose -f "$COMPOSE_FILE" up -d --pull missing --remove-orphans
log "started $image at https://${hostname} (access: $access_mode)"

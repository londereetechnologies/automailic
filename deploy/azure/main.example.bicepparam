// Copy to main.bicepparam (gitignored names are up to you) and fill in. Secrets are NOT set
// here: pass masterKey on the command line on the first deployment only (docs/customer-hosted.md §4).
using 'main.bicep'

// The release to run: the digest from the GitHub release notes, never a tag.
param image = 'ghcr.io/londereetechnologies/automailic@sha256:0000000000000000000000000000000000000000000000000000000000000000'

// How it is reached (docs/customer-hosted.md §4.6):
//   'public'    — HTTPS on the internet at https://<dnsLabel>.<region>.cloudapp.azure.com
//   'tailscale' — only from devices on your tailnet, at https://<tailscaleMachineName>.<tailnetDnsName>
param accessMode = 'public'
param dnsLabel = 'acme-automailic'
// param customHostname = 'mail-agent.example.com'

// accessMode = 'tailscale' instead of dnsLabel (pass tailscaleAuthKey on the command line):
// param accessMode = 'tailscale'
// param tailscaleMachineName = 'automailic'
// param tailnetDnsName = 'tail1234.ts.net'

// Sign-in: a Google OAuth client, an Entra app, or both.
// param googleClientId = '1234567890-abc.apps.googleusercontent.com'
param entraTenantId = '00000000-0000-0000-0000-000000000000'
param entraClientId = '00000000-0000-0000-0000-000000000000'
// To connect mailboxes by signing in to them, also pass googleClientSecret / entraClientSecret on
// the command line (never in this file); see docs/container-deployment.md §2b.
param ownerEmail = 'you@example.com'

// param agentBaseUrl = 'https://api.anthropic.com'
// param agentModel = ''

param adminSshPublicKey = 'ssh-ed25519 AAAA... you@laptop'

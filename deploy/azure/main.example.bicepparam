// Copy to main.bicepparam (gitignored names are up to you) and fill in. Secrets are NOT set
// here: pass masterKey on the command line on the first deployment only (docs/customer-hosted.md §4).
using 'main.bicep'

// The release to run: the digest from the GitHub release notes, never a tag.
param image = 'ghcr.io/londereetechnologies/automailic@sha256:0000000000000000000000000000000000000000000000000000000000000000'

param dnsLabel = 'acme-automailic'
// param customHostname = 'mail-agent.example.com'

param entraTenantId = '00000000-0000-0000-0000-000000000000'
param entraClientId = '00000000-0000-0000-0000-000000000000'
param ownerEmail = 'you@example.com'

// param agentBaseUrl = 'https://api.anthropic.com'
// param agentModel = ''

param adminSshPublicKey = 'ssh-ed25519 AAAA... you@laptop'

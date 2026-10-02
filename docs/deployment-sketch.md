# Deployment Specification

> **Status: DESIGN SKETCH (as of 2026-06-25).** This documents intended deployment configurations and
> their trade-offs, not a fully implemented deployment system. Code samples (e.g. the embedded-library
> API) are illustrative. A `Dockerfile` and dev-setup instructions are provided separately (see
> [../CONTRIBUTING.md](../CONTRIBUTING.md) and the repo `Dockerfile`); other configurations described
> here may not yet be wired end-to-end.

## Overview

Automailic is designed to run anywhere—on a developer's laptop for personal use, on a cloud server for teams, or embedded as a library inside an existing product. This document specifies the deployment configurations, their trade-offs, and the design constraints that make all of them possible from a single codebase.

## Deployment Configurations

### 1. Local Instance (Individual)

A single-user deployment running entirely on the user's machine. The fastest path from zero to working agent.

**Characteristics:**
- Single process: API server, agent runtime, and persistence all in one.
- SQLite for storage (zero-config, file-based).
- Agents execute locally using the user's configured model provider API keys.
- Mail UI served on `localhost`.
- No external infrastructure required beyond an internet connection (for email and model APIs).

**Setup:**
```bash
# One command to start
npx automailic init
# or
brew install automailic && automailic start
# or
docker run -p 3000:3000 automailic/automailic
```

**What happens on `init`:**
1. Creates a data directory (`~/.automailic/` or configurable).
2. Initializes SQLite database.
3. Starts the local server on an available port.
4. Opens the browser to the setup conversation (thread UI).
5. The setup agent walks through email provider connection and model provider configuration.

**Trade-offs:**
- Agents only run while the process is running (no 24/7 unless the machine is always on).
- Single user, single tenant.
- No external accessibility (plugins on other devices must reach localhost, which requires tunneling or LAN access).
- Simple backup: copy the data directory.

**Use cases:**
- Trying Automailic for the first time.
- Personal email automation on a developer's workstation.
- Development and testing of custom drivers or tools.

### 2. Cloud Server (Team / Always-On)

A persistent deployment on cloud infrastructure that provides 24/7 agent execution, multi-user access, and a stable endpoint for email client plugins.

**Characteristics:**
- Runs as a long-lived server process (or container) with a public or private URL.
- Postgres (or equivalent) for storage.
- Agents run continuously—can respond to emails at any hour.
- Serves the mail UI and plugin API over HTTPS.
- Supports multiple users and tenants.
- Stable endpoint for webhook-based email notifications (push from providers).

**Deployment options:**

| Platform | Method |
|----------|--------|
| Any VPS (DigitalOcean, Linode, EC2) | Docker container or direct install |
| Railway / Render / Fly.io | One-click deploy from repo |
| Kubernetes | Helm chart |
| Self-hosted bare metal | Systemd service |

**Minimal cloud deploy:**
```bash
# Using Docker
docker run -d \
  -p 443:3000 \
  -v /data/automailic:/data \
  -e DATABASE_URL=postgres://... \
  -e AUTOMAILIC_SECRET=... \
  automailic/automailic

# Using a platform deploy button
# (deploy.json / railway.json / render.yaml provided in repo)
```

**What the cloud server provides:**
- **API server:** REST + WebSocket endpoints for the mail UI, plugins, and administrative tools.
- **Agent runtime:** Executes agent turns in response to incoming email events or user interactions.
- **Event processor:** Receives push notifications from email providers (Microsoft Graph webhooks, Gmail push notifications) and ingests new messages.
- **Scheduler:** Runs periodic tasks (polling for providers without push, rule-scheduled actions, health checks).
- **Plugin endpoint:** Stable HTTPS URL that email client plugins connect to.

**Trade-offs:**
- Requires infrastructure management (or a managed platform).
- Ongoing cost (compute, database, model API usage).
- Must handle TLS, authentication, and network security.
- More complex backup and recovery.
- Gains: always-on agents, multi-device access, stable plugin endpoint.

**Use cases:**
- Teams sharing automated email workflows.
- Individuals who want 24/7 agent availability.
- Organizations deploying managed Automailic for their staff.

### 3. Email Client Plugin (Thin Shell)

Not a standalone deployment, but a distribution mechanism that connects to either a local or cloud instance. Detailed in email-client-integration.md.

**Characteristics:**
- The plugin itself is a thin static shell with minimal logic.
- On first use, the user configures it to point to their Automailic instance URL.
- All computation, storage, and agent execution happens on the backend.
- The plugin provides: context bridge (current message ID), thread panel UI, and notification badges.

**Supported hosts:**
- Outlook (Office Add-in manifest)
- Gmail (Chrome extension or Google Workspace Add-on)
- Thunderbird (WebExtension)

**Connection flow:**
```
Plugin shell → User enters backend URL → Plugin verifies connectivity
            → Exchanges auth token → Plugin is operational
```

**Trade-offs:**
- Requires a running backend (local or cloud) to function.
- Limited by host client's plugin API (sidebar width, lifecycle constraints).
- Zero computation cost on the client side.

### 4. Library / Dependency Mode (Embedded)

Automailic as an importable package that other applications integrate into their own backend. For CRM vendors, custom email clients, or any product that wants agentic email capabilities.

**Characteristics:**
- Published as a library package (npm, pip, or similar depending on implementation language).
- Consumer provides their own persistence driver and email driver implementations.
- Automailic provides: agent runtime, rules engine, conversation management, tool framework.
- No standalone server—the consumer wraps it in their own API layer.

**Integration surface:**
```
import { AutomailicEngine } from 'automailic';

const engine = new AutomailicEngine({
  persistence: new MyCustomPersistenceDriver(),   // implements persistence interface
  email: new MyCRMEmailDriver(),                  // implements email server interface
  models: new MyModelRouter(),                    // implements model routing interface
  tools: [...builtinTools, ...myCustomTools],
});

// Process an incoming email event
await engine.handleIncomingMessage(rawMessage);

// Get conversation state for UI rendering
const events = await engine.getConversationEvents(conversationId);

// Send user chat message
await engine.userChat(conversationId, "Draft a reply");
```

**What the consumer must provide:**
- Persistence driver (see persistence.md for interface contract).
- Email server driver (see email-server-integration.md for interface contract).
- Model routing (or use Automailic' default router with their own API keys).
- HTTP/WebSocket layer if they want to expose the mail UI or plugin API.

**What Automailic provides as a library:**
- Agent runtime and lifecycle management.
- Rules engine evaluation.
- Conversation and event management.
- Tool framework and built-in tools.
- Prompt assembly pipeline.
- Thread UI component (as an embeddable web component or React component).

**Trade-offs:**
- Most flexibility, most integration effort.
- Consumer owns deployment, scaling, and operations.
- No opinions about infrastructure.
- Can be deeply customized (custom event types, custom tool types, custom UI widgets).

**Use cases:**
- CRM platforms adding agentic email to their product.
- Custom email clients wanting AI capabilities.
- Enterprise platforms with strict infrastructure requirements.
- Developers building novel email-centric applications.

## Architecture: What's Shared Across All Modes

The codebase is structured so that all deployment modes share the same core:

```
┌─────────────────────────────────────────────────────────┐
│                    Automailic Core                         │
│                                                          │
│  ┌──────────┐  ┌──────────┐  ┌──────────┐  ┌────────┐ │
│  │  Agent    │  │  Rules   │  │  Convo   │  │  Tool  │ │
│  │  Runtime  │  │  Engine  │  │  Manager │  │  Frame │ │
│  └──────────┘  └──────────┘  └──────────┘  └────────┘ │
│  ┌──────────┐  ┌──────────┐  ┌──────────┐             │
│  │  Prompt  │  │  Event   │  │  Identity│             │
│  │  Assembly│  │  Store   │  │  Resolver│             │
│  └──────────┘  └──────────┘  └──────────┘             │
└───────────────────────┬─────────────────────────────────┘
                        │
            ┌───────────┼───────────┐
            │           │           │
    ┌───────▼──┐  ┌─────▼────┐  ┌──▼───────┐
    │Persistence│  │  Email   │  │  Model   │
    │  Driver   │  │  Driver  │  │  Router  │
    │(interface)│  │(interface)│  │(interface)│
    └───────────┘  └──────────┘  └──────────┘
```

**Local mode** bundles: Core + SQLite driver + direct IMAP/Graph driver + built-in HTTP server + mail UI static assets.

**Cloud mode** bundles: Core + Postgres driver + email drivers + HTTP server + mail UI + scheduler + webhook receiver.

**Plugin mode** is just a UI shell that calls the HTTP server's API.

**Library mode** exports: Core only. Consumer provides drivers and server layer.

## Configuration Model

All deployment modes use the same configuration schema, with sensible defaults per mode:

```yaml
# automailic.config.yaml (or env vars, or setup-agent-configured)

mode: local | cloud | library    # Determines defaults

server:
  host: "0.0.0.0"
  port: 3000
  tls:
    enabled: false              # true for cloud
    cert: /path/to/cert
    key: /path/to/key
  cors:
    origins: ["*"]              # restricted for cloud

persistence:
  driver: sqlite | postgres | custom
  sqlite:
    path: ~/.automailic/data.db
  postgres:
    url: postgres://...
    pool_size: 10

email:
  driver: imap | microsoft_graph | gmail_api | custom
  # Driver-specific config...

models:
  default_provider: openai | anthropic | local | custom
  # Provider-specific config...

auth:
  strategy: none | local_token | oauth | custom
  # Local mode defaults to 'none' or 'local_token'
  # Cloud mode requires 'oauth' or equivalent

agents:
  max_concurrent: 5             # per-instance limit
  execution_timeout: 300s
  checkpoint_interval: 30s

features:
  mail_ui: true
  plugin_api: true
  webhooks: true                # cloud mode
  scheduler: true               # cloud mode
```

## Security by Deployment Mode

| Concern | Local | Cloud | Plugin | Library |
|---------|-------|-------|--------|---------|
| Network exposure | localhost only | Public HTTPS required | N/A (uses backend) | Consumer's responsibility |
| Authentication | Optional (single user) | Required (multi-user) | Token from backend | Consumer's responsibility |
| TLS | Not needed | Required | N/A | Consumer's responsibility |
| Secrets storage | OS keychain or encrypted file | Vault / env vars / managed secrets | N/A | Consumer's responsibility |
| Multi-tenant isolation | N/A (single tenant) | Required (DB-level isolation) | N/A | Consumer's responsibility |
| API rate limiting | Not needed | Required | N/A | Consumer's responsibility |
| Audit logging | File-based | Structured + exportable | Via backend | Consumer's responsibility |

### Secret confidentiality & the trust boundary (required for production)

Secrets are encrypted at rest (see [secret-security.md](secret-security.md)): a per-tenant DEK
encrypts every secret, wrapped by an operational root from a tiered `KeyProvider`. This defeats
**offline theft** of the DB/backup/disk. It does **not** defend code running *as the service* — an
attacker who can edit the app's code or execute as the service user inherits whatever the process
can decrypt (T5/T6/T7). That boundary is enforced by deployment, so production deployments **must**:

1. **Run the daemon as a low-privilege account that does not own its own code** (code owned by
   root/deploy, non-writable by the runtime user). Editing the code then requires privilege
   escalation, not just the service account.
2. **Deliver the app read-only / immutable** — a read-only container image or signed package on a
   read-only mount (`dm-verity` / verified boot where available), so code changes go through the
   build pipeline and are auditable.
3. **Use a hardware/KMS-held operational root, not the `0600` key file** — set
   `AUTOMAILIC_MASTER_KEY` from a KMS/secret-manager (off the data volume), or
   `AUTOMAILIC_KEY_PROVIDER=keychain`, or a TPM/HSM. The file tier is the local/dev floor only.
   Keep the key file (when used) **out of the backup set**.
4. **Least privilege + decrypt audit logging + EDR/anomaly detection** — bound blast radius and make
   exfiltration visible.

For deployed instances, prefer **env-injected secrets** (`AUTOMAILIC_SECRET__*`, `AUTOMAILIC_LLM_API_KEY`,
…) so the orchestrator owns rotation and those secrets never touch the at-rest store or any backup.

## Scaling (Cloud Mode)

For small deployments (< 10 users), a single server instance is sufficient. For larger deployments:

### Horizontal Scaling

```
Load Balancer
    │
    ├── API Server (stateless, N instances)
    │       │
    │       └── Shared Postgres + Redis (locks, pubsub)
    │
    ├── Agent Worker (N instances, pulls from queue)
    │       │
    │       └── Shared Postgres + Redis
    │
    └── Webhook Receiver (stateless, N instances)
            │
            └── Event queue → Agent Workers
```

- API servers are stateless; scale horizontally behind a load balancer.
- Agent workers pull conversation turns from a queue; scale based on load.
- Singleton enforcement uses distributed locks (Redis or Postgres advisory locks).
- WebSocket connections for real-time updates use Redis pub/sub for cross-instance delivery.

### Resource Estimation

| Scale | Users | Conversations/day | Recommended Infrastructure |
|-------|-------|-------------------|---------------------------|
| Personal | 1 | 10-50 | Single process, SQLite, 512MB RAM |
| Small team | 2-10 | 50-500 | Single server, Postgres, 2GB RAM |
| Organization | 10-100 | 500-5000 | 2-4 instances, managed Postgres, 8GB+ RAM |
| Large | 100+ | 5000+ | Kubernetes, auto-scaling, managed everything |

## Migration Between Modes

Users should be able to start local and move to cloud without data loss:

### Local → Cloud

```bash
# Export local data
automailic export --format pg-dump > backup.sql

# Import on cloud instance
automailic import --from backup.sql

# Or use built-in migration
automailic migrate --from sqlite:~/.automailic/data.db --to postgres://...
```

### Cloud → Cloud (different provider)

```bash
# Standard database migration tools work
pg_dump automailic | psql -h new-host automailic

# Or use Automailic export/import for provider-agnostic format
automailic export --format portable > export.json
automailic import --from export.json
```

## Plugin Distribution

### For Individual Users

- Install plugin from marketplace (Outlook Add-ins store, Chrome Web Store, Thunderbird Add-ons).
- On first open, enter backend URL and authenticate.
- Plugin is operational.

### For Organizations

- Admin deploys plugin via MDM / Google Workspace Admin / Microsoft 365 Admin.
- Backend URL is pre-configured in the deployment manifest.
- Users authenticate with their organizational credentials (SSO).
- No per-user configuration needed.

### For Development

- Sideload the plugin directly in the email client (dev mode).
- Point to `localhost` backend.
- Hot-reload for UI development.

## Embedding Automailic (Library Mode Details)

### Package Structure

```
automailic/
  core/           → Agent runtime, rules engine, conversation manager
  tools/          → Built-in tool definitions
  drivers/
    sqlite/       → Reference SQLite persistence driver
    postgres/     → Reference Postgres persistence driver
    imap/         → Reference IMAP email driver
    graph/        → Reference Microsoft Graph email driver
    gmail/        → Reference Gmail API email driver
  ui/
    thread/       → Thread panel web component
    mail/         → Mail UI application (optional)
  server/         → HTTP/WS server (optional, for standalone use)
  cli/            → CLI commands (optional)
```

Consumers import only what they need:

```
// Minimal: just the engine
import { AutomailicEngine } from 'automailic/core';

// With a built-in driver
import { PostgresDriver } from 'automailic/drivers/postgres';

// With the UI component
import { ThreadPanel } from 'automailic/ui/thread';
```

### Custom Driver Development

The driver interfaces (persistence and email) are fully documented with:
- TypeScript interface definitions.
- Conformance test suites that validate any implementation.
- Reference implementations to study.

```bash
# Run conformance tests against a custom driver
automailic test-driver --type persistence --module ./my-driver.js
automailic test-driver --type email --module ./my-email-driver.js
```

### Versioning and Compatibility

- Core interfaces are versioned with semver.
- Breaking changes to driver interfaces require a major version bump.
- The library ships with migration utilities for schema changes between versions.

## Monitoring and Observability

### Local Mode

- Logs to stdout/file.
- Built-in status page at `localhost:PORT/status`.
- Health check endpoint for process managers.

### Cloud Mode

- Structured JSON logging (compatible with any log aggregator).
- Prometheus metrics endpoint (`/metrics`).
- Health check endpoints (`/health`, `/ready`).
- OpenTelemetry trace export for distributed tracing.
- Key metrics: agent turn latency, queue depth, model API latency, error rates, active conversations.

### Alerting (Cloud)

- Configurable alerts for: agent errors, high queue depth, model API failures, email driver disconnections.
- Webhook or email notification for alerts.

## Relationship to Other Documents

- **Agentic execution:** Defines the runtime behavior that all deployment modes must support.
- **Persistence spec:** The driver interface that local (SQLite) and cloud (Postgres) both implement.
- **Email server integration:** The driver interface for connecting to mail providers.
- **Email client integration:** Details the plugin architecture referenced here.
- **Setup UX:** The first-run experience that initializes any deployment mode.
- **Product spec:** The functional requirements that all modes must satisfy.
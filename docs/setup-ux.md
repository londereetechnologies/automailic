# Setup User Experience

> **Status: DESIGN / aspirational (as of 2026-06-25).** Agent-assisted, config-aware setup exists, but
> the specific onboarding flows described here are not all built. In particular the `npx automailic init`
> and `brew install` distribution paths do **not** exist — the shipped CLI is the Python/Typer
> `automailic` command (`automailic quickstart`, `automailic serve`, `automailic status`, etc.). Read this
> as the intended UX, not a description of current commands.

## Overview

Getting started with Automailic requires connecting three core subsystems: a persistence layer, an email provider, and a language model provider. The setup experience must accommodate diverse deployment contexts while remaining approachable for individual users and manageable for enterprise administrators.

Setup itself should be agent-assisted. Automailic can use its own thread UI and agentic tooling to guide users through configuration, validate connections, and resolve issues, while keeping sensitive credentials out of the agent's context window.

## Design Goals

- Setup should feel like a conversation rather than a multi-page wizard.
- The system should support fully local, fully cloud, and hybrid deployments without requiring different setup paths.
- Sensitive values like database credentials, email passwords, and API keys should never appear in the agent's context or conversation history.
- The setup agent should be able to perform administrative tasks like creating database schemas, testing email connectivity, and validating model access, with the user providing secrets through dedicated secure-input widgets.
- The configuration model should be declarative and versionable so environments can be reproduced or audited.

## Deployment Contexts

### Local Deployment

A single user running Automailic on their own machine.

- Persistence might be SQLite, a local Postgres instance, or a file-based store.
- Email access might be direct IMAP/SMTP, a local mail client API, or a provider-specific OAuth flow.
- The language model might be a local inference server, a cloud API, or a mix.
- Setup should be possible entirely from the command line or a local web UI.

The local CLI (`automailic`) keeps the terminal path deliberately thin: running it
with no arguments opens the web config/chat UI if a server is already up, and
otherwise drops into an optional terminal setup that asks for *only* the model
API base URL and key. The model is inferred from the base URL (e.g.
`api.openai.com` / `api.anthropic.com`) and is reconfigurable later in the web UI.
Internal concerns — data directory, host/port, workspace name, and which page to
open — are not prompted for; they have silent defaults and CLI flags. The user
email is a property of the connected mailbox, not setup config. Because the CLI
setup runs outside any agent context, pasting the API key there is safe; it is
entered with hidden input and confirmed only as a masked preview.

### Cloud Deployment

Automailic hosted as a service for one or more users.

- Persistence is a managed database or object store.
- Email access is via OAuth-connected cloud APIs (Microsoft Graph, Gmail API, etc.) or webhooks.
- Language models are accessed through cloud inference APIs.
- Setup might be performed by an administrator through a management console or API, with per-user onboarding handled through the thread UI.

### Enterprise Email Client Integration

Automailic embedded as a plugin inside an existing email client (Outlook add-in, Gmail extension, etc.).

- Persistence may be provided by the host platform or a backend service.
- Email access may be mediated entirely through the host client's extension API.
- Language model access is configured at the organization or tenant level.
- Setup is split between admin-level provisioning and per-user activation.

### Hybrid and Custom

Organizations may combine local processing with cloud-hosted models, or use on-premises email infrastructure with a hosted Automailic backend.

- The setup flow must not assume any single topology.
- Each subsystem connection should be independently configurable.

## Setup Flow Structure

### Phase 1: Persistence

The first thing Automailic needs is somewhere to store conversations, messages, events, and configuration.

Steps:

1. Choose or detect a persistence driver (SQLite for local, Postgres for shared, cloud-native for managed).
2. Provide connection details. For local SQLite, this may be automatic. For networked databases, the user provides host, port, and credentials through a secure-input widget.
3. The setup agent tests connectivity, creates or migrates the schema, and confirms readiness.
4. The agent reports success or surfaces actionable diagnostics.

### Phase 2: Email Provider

Automailic needs access to at least one mailbox.

Steps:

1. Choose an email client driver (IMAP/SMTP, Microsoft Graph, Gmail API, client extension bridge, etc.).
2. Authenticate. OAuth flows should open in the user's browser. Direct credential entry should use secure-input widgets.
3. The setup agent tests message retrieval and, optionally, send capability.
4. The agent confirms which mailboxes are accessible and asks which should be monitored.

### Phase 3: Language Model Provider

Automailic needs access to at least one model for agent execution.

Steps:

1. Choose a provider (OpenAI, Anthropic, local Ollama/vLLM, Azure OpenAI, custom endpoint, etc.).
2. Provide API keys or endpoint URLs through secure-input widgets.
3. The setup agent sends a lightweight test prompt to verify connectivity and model availability.
4. The agent confirms available models and suggests defaults.

### Phase 4: Validation and First Run

Once all three subsystems are connected:

1. The setup agent performs an end-to-end validation: fetch a recent message, store it, and run a trivial model call against it.
2. The agent presents a summary of the configured environment.
3. The user is invited to open their first email thread in the Automailic panel.

## Agent-Assisted Setup

### The Setup Agent

The setup process is itself an Automailic conversation. A dedicated setup agent uses specialized administrative tools to:

- Detect local environment capabilities (installed databases, available ports, existing config files).
- Create database schemas and run migrations.
- Initiate and complete OAuth flows.
- Test IMAP/SMTP connectivity.
- Validate model API endpoints.
- Write configuration files.
- Report diagnostics and suggest fixes.

The setup agent operates under the same thread-view model as email conversations: the user sees a timeline of what the agent did, can inspect each step, and can intervene or retry.

### Administrative Tools

The setup agent has access to tools such as:

- `db.detect` — Detect available local database engines.
- `db.connect` — Test a database connection using provided credentials.
- `db.migrate` — Create or update the Automailic schema.
- `email.oauth_start` — Initiate an OAuth flow for a supported provider.
- `email.test_fetch` — Attempt to retrieve recent messages from a configured mailbox.
- `email.test_send` — Send a test message if send access is configured.
- `model.test` — Send a test prompt to a configured model endpoint.
- `config.write` — Persist validated configuration.
- `config.read` — Read current configuration state.

These tools are available only during setup and administration flows, not during normal email-thread agent runs (unless explicitly granted by policy).

### Secure Input Widgets

Sensitive values must never enter the agent's context window. The thread UI provides dedicated secure-input widgets for:

- Database connection strings or credentials.
- Email server passwords or OAuth tokens.
- API keys for language model providers.
- Any other secrets required by custom drivers.

These widgets:

- Render inline in the conversation timeline as interactive form elements.
- Accept user input and pass it directly to the relevant tool or configuration store.
- Never include the entered value in the conversation event payload visible to the agent.
- Confirm to the agent only that a value was provided successfully or that the user declined.
- Support masked display so the user can verify what they entered without exposing it in the chat history.

The agent can request a secret by emitting a structured event that the UI renders as a secure-input widget. Once the user provides the value, the system injects it into the tool call's execution environment without routing it through the model context.

### Error Handling and Diagnostics

When a setup step fails:

- The agent should surface a clear, actionable error message in the timeline.
- The agent should suggest potential causes and remediation steps.
- The user should be able to retry the failing step, provide corrected input, or skip it.
- Partial progress should be preserved so the user can resume later without starting over.

## Configuration Persistence

### Configuration Model

The final configuration should be stored as a structured, versionable artifact:

- A primary configuration file (YAML, TOML, or JSON) defining driver selections and non-secret parameters.
- A separate secrets store (environment variables, OS keychain, vault integration, or encrypted file) for credentials.
- An optional lock file recording validated driver versions and schema states.

### Reconfiguration

Users should be able to re-enter setup at any time to:

- Add additional mailboxes or email providers.
- Switch persistence drivers (e.g., migrate from SQLite to Postgres).
- Add or rotate language model providers.
- Update credentials.

Reconfiguration should use the same agent-assisted thread UI and secure-input widgets as initial setup.

## Multi-Tenant and Enterprise Considerations

### Admin vs User Setup

In multi-tenant deployments, setup is split:

- Administrators configure shared infrastructure: database, model endpoints, tenant policies.
- Individual users connect their mailboxes and personalize agent behavior.

The admin setup flow may use a separate management interface or a privileged setup agent with broader tool access.

### Provisioning Automation

For enterprise deployments, setup should support:

- Headless or scripted provisioning via configuration files and CLI commands.
- Bulk user onboarding through directory integration.
- Centralized secret management through vault or key-management systems.
- Audit logging of all administrative actions.

### Tenant Isolation During Setup

The setup agent for one tenant must never have access to another tenant's credentials, configuration, or data, even when running on shared infrastructure.

## UX Principles

- Never block the user on a single step. Allow skipping and returning.
- Show progress clearly. The setup timeline should make it obvious what has been completed, what remains, and what failed.
- Prefer detection over manual entry. If a local database is already running, offer to use it rather than asking the user to type a connection string.
- Confirm before writing. The agent should summarize what it intends to do and let the user approve before creating schemas, writing files, or initiating OAuth.
- Make it reversible. Provide clear paths to undo or redo any setup step.
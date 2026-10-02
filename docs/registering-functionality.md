# Registering Functionality Specification

> **Status: partially implemented (as of 2026-06-25).** Agent-assisted registration and the
> `automailic skills import` / `automailic mcp add` / `automailic rules` CLI commands are **built**. The
> generic `automailic tools install` / `automailic tools import` CLI surface described here does **not**
> exist as a single `tools` subcommand — treat those specific commands as **planned**. The conceptual
> model (granular per-context enablement via the rules engine, manifest import) reflects real
> behaviour; individual CLI invocations should be verified against `automailic --help`.

## Overview

Automailic agents are only as capable as the tools and skills available to them. This document specifies how users register, configure, enable, and manage custom functionality—tools, skills, and integrations—with the goal of making it dead simple to import existing tool stacks from other agentic systems (Claude Code, OpenClaw, VS Code Copilot, etc.) and to configure which functionality is available in which contexts.

## Design Principles

- **Zero-friction import:** If you already have MCP servers, tool definitions, or skill libraries, bring them in with a single command or a conversation with an agent.
- **Agent-assisted setup:** The primary way to register functionality is through a conversation. Tell the agent what you're trying to accomplish, and it configures the tools for you.
- **Granular enablement:** Tools and skills can be enabled or disabled per thread, per contact, per organization, per folder, or globally—controlled through the rules engine.
- **No code required for basic use:** Non-technical users add tools through conversation. Power users can drop in manifests or run CLI commands.
- **Discoverable:** The system should help users understand what tools are available, what they do, and when they're active.

## Functionality Types

### Tools

Individual callable functions with defined inputs, outputs, and side effects. Tools are the atomic unit of agent capability.

**Examples:** Web search, calendar lookup, CRM query, code execution, file conversion.

### Skills

Composable higher-level behaviors built from tools and prompts. A skill is a reusable pattern of tool use with associated instructions.

**Examples:** "Research a company before replying," "Schedule a meeting considering all attendees' availability," "Prepare a weekly summary from labeled threads."

### MCP Servers

Model Context Protocol servers that expose tools, resources, and prompts through a standardized interface. This is the primary mechanism for importing external functionality.

### Integrations

Pre-built connectors to specific services (Google Workspace, Microsoft 365, Salesforce, HubSpot, Slack, etc.) that expose multiple tools under a unified authentication umbrella.

## Registration Methods

### 1. Conversational Setup (Primary)

The recommended way for most users. Start a configuration thread and describe what you need:

```
User: "I need the agent to be able to look up contacts in our HubSpot CRM 
       when replying to sales emails."

Agent: "I can set that up. I'll need:
        1. Your HubSpot API key or OAuth connection
        2. Which contact fields you'd like me to access
        
        Let me install the HubSpot MCP server first..."

[Agent installs hubspot-mcp, requests credentials via secure-input widget,
 tests the connection, and creates a rule enabling the tool for emails
 labeled 'sales' or from contacts in the sales pipeline]

Agent: "Done. The HubSpot contact lookup tool is now available for sales 
        conversations. I'll pull up contact info automatically when replying 
        to known leads. Want me to also enable deal stage lookup?"
```

The agent uses internal tool-registration tools to:
- Install MCP servers or tool packages.
- Configure authentication.
- Test connectivity.
- Create rules for when the tool should be active.
- Document the tool's purpose and usage in the system.

### 2. CLI Installation

For users comfortable with the command line, or for automation/scripting:

```bash
# Install an MCP server
automailic tools install @hubspot/mcp-server
automailic tools install ./path/to/local-mcp-server
automailic tools install https://registry.example.com/my-tool-server

# Import from existing tool configs
automailic tools import --from claude-code    # reads ~/.claude/tools.json or similar
automailic tools import --from vscode         # reads MCP config from VS Code settings
automailic tools import --from openclaws      # reads OpenClaw tool manifest

# List registered tools
automailic tools list
automailic tools list --active-for thread:<conversation-id>

# Enable/disable
automailic tools enable hubspot.contact_lookup --scope global
automailic tools disable hubspot.contact_lookup --scope "org:acme-corp"
```

### 3. Manifest File

Drop a manifest file into the configuration directory:

```yaml
# tools.d/hubspot.yaml
name: hubspot
type: mcp_server
command: npx
args: ["@hubspot/mcp-server"]
env:
  HUBSPOT_API_KEY: "${secrets.hubspot_api_key}"
enabled: true
scope:
  default: enabled
  rules:
    - match: { label: "sales" }
      enabled: true
    - match: { org: "competitors" }
      enabled: false
```

### 4. Bulk Import Script

For organizations migrating existing tool stacks:

```bash
# Generate a migration manifest from an existing system
automailic tools export-template --format yaml > my-tools.yaml

# Or have the agent generate rules from a description
automailic tools generate-rules --from-description "
  Enable CRM tools for sales threads.
  Enable legal tools for anything from legal@ourcompany.com.
  Enable scheduling tools globally.
  Disable all external API tools for threads marked confidential.
"
```

## MCP Server Integration

### Discovery and Installation

MCP servers are the standard extensibility mechanism. Automailic supports:

- **npm packages:** `automailic tools install @org/mcp-server`
- **Local paths:** `automailic tools install ./my-server`
- **Docker containers:** `automailic tools install docker:image-name`
- **Remote URLs:** `automailic tools install https://...` (with verification)
- **Built-in registry:** A curated list of known-good MCP servers with one-click install through the agent conversation.

### Configuration

Each MCP server registration includes:

```yaml
name: string              # Unique identifier
type: mcp_server
transport: stdio | http | websocket
command: string           # For stdio: the command to run
args: string[]            # Command arguments
url: string              # For http/websocket: endpoint URL
env:                     # Environment variables (supports secret references)
  KEY: value | "${secrets.name}"
capabilities:            # Declared capabilities
  tools: true
  resources: true
  prompts: true
health_check:            # How to verify the server is working
  interval: 60s
  timeout: 5s
```

### Importing from Other Systems

Automailic reads tool configurations from known systems:

| Source System | Config Location | Import Command |
|--------------|----------------|----------------|
| Claude Code | `~/.claude/` project configs | `automailic tools import --from claude-code` |
| VS Code / Copilot | `.vscode/mcp.json`, settings.json | `automailic tools import --from vscode` |
| OpenClaw | OpenClaw manifest files | `automailic tools import --from openclaws` |
| Custom | Any MCP-compatible manifest | `automailic tools import --from ./path/to/manifest` |

The import process:
1. Reads the source configuration.
2. Maps tool definitions to Automailic format.
3. Identifies required credentials and prompts for them.
4. Tests connectivity.
5. Registers the tools with default enablement rules.
6. Reports what was imported and suggests scope rules.

## Tool Registration Data Model

```
Tool {
  id: string (unique)
  name: string (display name)
  description: string
  source: {
    type: mcp_server | builtin | integration | custom
    server_id: string (if MCP)
    integration_id: string (if integration)
  }
  parameters: JSONSchema
  returns: JSONSchema
  side_effects: boolean
  requires_approval: boolean (default based on side_effects)
  cost_estimate: { model_calls?: number, api_calls?: number, tokens?: number }
  tags: string[]
  enabled: boolean (global default)
  registered_at: timestamp
  last_used: timestamp
  health: healthy | degraded | unavailable
}
```

## Skills Definition

Skills combine tools with instructions into reusable behaviors:

```yaml
name: research-before-reply
description: "Research the sender and their company before drafting a reply"
triggers:
  - event: email_received
    conditions:
      - sender_not_in: contacts
      - label: sales
steps:
  - tool: web.search
    input: "{{sender.name}} {{sender.domain}}"
  - tool: crm.lookup
    input: "{{sender.email}}"
  - inject_context: |
      Sender research results:
      Web: {{steps[0].result}}
      CRM: {{steps[1].result}}
  - instruction: |
      Use the research context to personalize your reply.
      Reference specific details about their company or role.
```

Skills are registered the same way as tools (conversation, CLI, or manifest) and are subject to the same enablement rules.

## Enablement and Scoping

### Scope Hierarchy

Tools and skills can be enabled or disabled at multiple levels. More specific scopes override less specific ones:

```
Global default
  └── Per-mailbox
       └── Per-folder/label
            └── Per-organization (sender domain)
                 └── Per-contact (sender address)
                      └── Per-conversation
```

### Rules Engine Integration

Tool enablement is controlled through the rules engine (see rules-engine.md). Examples:

```yaml
# Enable CRM tools for sales conversations
- match: { label: "sales" }
  enable_tools: [crm.*]

# Disable external APIs for confidential threads
- match: { label: "confidential" }
  disable_tools: [web.*, external.*]

# Enable legal review tools only for legal department
- match: { sender_org: "legal.ourcompany.com" }
  enable_tools: [legal.*]

# Require approval for any tool with side effects in automated mode
- match: { automation_mode: "automated", tool_has_side_effects: true }
  require_approval: true
```

### Dynamic Enablement via Conversation

Users can adjust tool availability directly from a thread:

```
User: "Don't use the CRM lookup for this thread, it's a personal conversation."

Agent: "Got it. I've disabled CRM tools for this conversation. 
        Want me to also disable them for this contact going forward?"
```

## Agentic Configuration Tools

The agent itself has tools for managing the tool registry:

### `tools.register`

Registers a new tool or MCP server.

**Parameters:**
- `manifest` (object) — Tool/server configuration.
- `test_connection` (boolean) — Whether to verify the tool works. Default: `true`.

### `tools.unregister`

Removes a tool or MCP server.

**Parameters:**
- `tool_id` (string)

### `tools.enable` / `tools.disable`

Changes enablement for a tool at a given scope.

**Parameters:**
- `tool_id` (string)
- `scope` (object) — The scope to apply (global, mailbox, folder, org, contact, conversation).
- `reason` (string, optional) — Why the change was made (for audit).

### `tools.list`

Lists registered tools with their current status.

**Parameters:**
- `scope` (object, optional) — Filter to tools active in a given scope.
- `include_health` (boolean) — Include health check status.

### `tools.test`

Tests a tool's connectivity and basic functionality.

**Parameters:**
- `tool_id` (string)
- `sample_input` (object, optional) — Test input to try.

### `tools.import`

Imports tools from an external system.

**Parameters:**
- `source` (enum: `claude_code` | `vscode` | `openclaws` | `manifest_file`)
- `path` (string, optional) — Path to source config.
- `auto_enable` (boolean) — Whether to enable imported tools immediately. Default: `false`.

## Health Monitoring

- MCP servers are health-checked periodically (configurable interval).
- Unhealthy tools are automatically disabled with a notification to the user.
- The agent can suggest alternatives when a tool becomes unavailable.
- Health status is visible in the configuration thread and the admin overview.

## Security

- Tool credentials are stored in the secrets store, never in the event log or agent context.
- MCP servers run in isolated processes with resource limits.
- Tools with side effects (`side_effects: true`) default to requiring approval.
- The system logs all tool registrations and enablement changes as auditable events.
- Imported tools are validated against a known-good registry when available.
- Untrusted MCP servers can be sandboxed (process isolation, network restrictions).

## UX: Tool Management Panel

While primary management happens through conversation, a structured view is also available:

- **Registered tools list:** Name, source, health, last used, scope summary.
- **Per-tool detail:** Full configuration, usage history, associated rules.
- **Quick actions:** Enable/disable, test, reconfigure, unregister.
- **Import wizard:** Step-by-step import from supported systems.

This panel is accessible from the mail UI's settings and also through the administrative thread interface.

## Example Flows

### New User: "I want my agent to check my calendar before scheduling"

1. User opens a configuration thread.
2. Says: "I need you to check my Google Calendar when people ask to schedule meetings."
3. Agent installs the Google Calendar MCP server.
4. Agent requests OAuth connection via secure-input widget.
5. User authenticates.
6. Agent tests the connection, lists available calendars.
7. Agent creates a rule: enable `calendar.*` tools for conversations where intent is "scheduling."
8. Agent confirms setup, suggests a test.

### Power User: "Import my whole Claude Code setup"

1. User runs `automailic tools import --from claude-code`.
2. System reads Claude Code's tool configuration.
3. Lists all found tools and MCP servers.
4. Prompts for any missing credentials.
5. Tests each server.
6. Registers all tools with global enablement.
7. Suggests scope rules based on tool categories.

### Organization Admin: "Deploy standard tools for the sales team"

1. Admin creates a manifest file with all approved tools.
2. Deploys it via the enterprise provisioning system.
3. Tools are registered for all users in the sales tenant.
4. Rules are pre-configured for standard sales workflows.
5. Individual users can still disable tools in their own conversations but cannot remove the registration.
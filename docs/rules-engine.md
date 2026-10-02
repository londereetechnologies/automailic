# Rules Engine Specification (superseded)

> **Superseded (2026-09-15).** The priority cascade described below has been replaced by
> **automation programs**: one ordered document per plane (organization / mailbox), executed
> top to bottom, with classifiers as steps, `stop` as an action, assignment semantics for
> settings, and a compiler that refuses unreachable references. See
> [automation-program.md](automation-program.md). The condition vocabulary tables below are
> still accurate (minus `previous_rule_fired`, `tool_name`, `tool_has_side_effects`,
> `automation_mode`; plus `fired`); everything about `priority`, effect merging, scope
> fusion and `run_classifiers` is historical.

# Rules Engine Specification

> **Status: reconciled against code (as of 2026-06-25).** Condition and effect tables match
> `RuleMatchConditions` / `RuleEffects` in `src/automailic/rules.py`; the agent tool list matches the
> builtin rule tools in `setup_tools.py`. Conceptual sections (prompt assembly, safety, views) are
> design-level and may run ahead of the implementation in spots — the tables and tool list are the
> authoritative, verified parts.

## Overview

The rules engine is the control system that governs dynamic behavior across all of Automailic. It determines which prompts are assembled, which tools are enabled, when automation is allowed, what context is injected, and how the agent should behave in any given situation. It is the mechanism through which progressive autonomy is configured—simple enough for a non-technical user to set up through conversation, flexible enough for a power user to encode complex organizational policies.

Functionally, the rules engine is a form of configuration. But unlike static config files, rules are dynamic, conditional, composable, and can be managed entirely through agentic conversations.

## Design Principles

- **Conversational first:** The primary way to create and manage rules is by talking to an agent. "Always auto-reply to scheduling emails from my team" is a valid rule specification.
- **Progressive complexity:** Simple rules are simple. Complex rules are possible. Users are never forced to understand the full rule syntax to accomplish basic goals.
- **Transparent execution:** When a rule fires, the user can see why. Rules produce auditable events explaining their effect.
- **Composable:** Rules can be layered, combined, and overridden. Specificity determines precedence.
- **Safe by default:** New rules default to requiring confirmation before taking effect on existing conversations.
- **Bulk-scriptable:** Power users and admins can generate hundreds of rules programmatically.

## What Rules Control

### 1. Prompt Assembly

Rules determine which prompts, instructions, and persona definitions are active for a given conversation.

- Assign a base system prompt to all conversations.
- Assign specialized prompts per organization, contact, topic, or label.
- Inject additional context or instructions conditionally.
- Override tone, formality, or response style based on sender.

### 2. Tool Enablement

Rules control which tools and skills are available to the agent (see registering-functionality.md).

- Enable or disable tools per scope (global, mailbox, folder, org, contact, thread).
- Require approval for specific tools in specific contexts.
- Auto-approve certain tool uses under defined conditions.

### 3. Automation Mode

Rules can set or constrain the automation level for conversations.

- Default automation mode per organization or label.
- Escalate to manual mode for certain senders or topics.
- Allow fully automated operation for specific well-understood workflows.

### 4. Forced Executions

Rules can trigger automatic tool calls or workflows when conditions are met.

- Auto-summarize every incoming email from a certain sender.
- Auto-extract structured data from invoices.
- Auto-classify messages and apply labels.
- Auto-run a skill when a new thread matches criteria.

### 5. Context Injection

Rules can inject information into the agent's context when conditions match.

- Inject "This sender is from {organization}, a {tier} customer" when the sender domain matches.
- Inject "This thread is about {project}" when certain keywords or labels are present.
- Inject historical context from previous conversations with the same contact.

### 6. Notification and Escalation

Rules can trigger notifications or escalation actions.

- Notify the user immediately when a VIP sender emails.
- Escalate to a human when the agent's confidence is low.
- Alert when a rule fires unexpectedly or a tool fails.

### 7. Response Policy

Rules can constrain how the agent responds.

- Maximum response length for certain contexts.
- Required disclaimers or signatures.
- Forbidden topics or content types.
- Required review before sending to external recipients.

## Rule Structure

### Anatomy of a Rule

```yaml
id: rule_001
name: "Auto-reply to scheduling from team"
description: "Automatically handle scheduling emails from internal team members"
priority: 100                    # Higher = evaluated first
enabled: true
created_by: user | agent | system
created_at: timestamp

# When does this rule apply?
match:
  sender_domain: "ourcompany.com"
  intent: "scheduling"
  # ... any number of conditions (AND by default)

# What does this rule do?
effects:
  automation_mode: automated
  enable_tools: [calendar.*, scheduling.*]
  inject_context: "This is an internal scheduling request. Handle it autonomously."
  prompt_overlay: "Be concise and direct. Use the team's preferred meeting tool."

# Optional: when should this rule NOT apply?
exceptions:
  - sender: "ceo@ourcompany.com"    # CEO's emails always need human review
  - label: "confidential"

# Lifecycle
expires_at: null                    # Optional expiration
review_after: "30d"                # Suggest review after 30 days
```

### Match Conditions

Rules fire when ALL conditions in their `match` block are true (AND logic). For OR logic, create multiple rules.

#### Available Match Criteria

| Criterion | Type | Description |
|-----------|------|-------------|
| `sender` | string/list | Email address or glob pattern |
| `sender_domain` | string/list | Domain of the sender |
| `recipient` | string/list | Any recipient matches |
| `subject` | string/list | Subject line pattern |
| `label` | string/list | Message has this label |
| `tag` | string/list | Message carries this tag (from a classifier) |
| `missing_tag` | string/list | Message does **not** carry this tag |
| `skill_active` | string/list | A given skill is active on the conversation |
| `folder` | string/list | Message is in this folder |
| `has_attachment` | boolean | Message has attachments |
| `attachment_type` | string/list | MIME type of attachments |
| `intent` | string/list | Detected intent |
| `thread_length` | number/range | Number of messages in thread |
| `automation_mode` | enum | Current mode of the conversation |
| `time_of_day` | range | Time when the message arrived |
| `day_of_week` | array | Days when the rule applies |
| `conversation_age` | range | How long the conversation has been active |
| `previous_rule_fired` | string/list | Another rule fired earlier in this evaluation |
| `tool_name` | string/list | The tool being invoked (for tool-specific rules) |
| `tool_has_side_effects` | boolean | Whether the tool modifies external state |
| `custom` | object | Structured predicate (validated at authoring time — see note) |

Most string criteria also accept a **list** (any-of match). The `custom` criterion is a structured
predicate object (`dict`), not a free-form expression string; it is validated when the rule is authored
so a malformed predicate is rejected immediately rather than silently evaluating to `False`.

#### Pattern Matching

- Glob patterns: `*@ourcompany.com`, `*.pdf`
- Regex: `/urgent|asap|deadline/i`
- Ranges: `thread_length: { gt: 5 }`, `time_of_day: { between: ["09:00", "17:00"] }`
- Lists: `sender_domain: ["partner1.com", "partner2.com"]`

### Effects

When a rule matches, its effects are applied. Multiple rules can match simultaneously; their effects are merged with priority-based conflict resolution.

| Effect | Type | Description |
|--------|------|-------------|
| `automation_mode` | enum | Set the conversation's automation level |
| `initialization_policy` | enum | How the agent is started on this conversation |
| `enable_tools` | string[] | Enable these tools (glob patterns supported) |
| `disable_tools` | string[] | Disable these tools |
| `require_approval` | boolean | Require approval for gated agent actions |
| `required_permission` | string | Role an operator must hold to approve gated calls here |
| `auto_approve_tools` | string[] | Auto-approve these specific tools |
| `tool_argument_defaults` | object | Per-tool default arguments to merge in |
| `tool_context_overlays` | object | Per-tool context overlays injected at call time |
| `inject_context` | string[] | Add text to the agent's context window |
| `prompt_overlay` | string[] | Append instructions to the active prompt |
| `assign_prompt` | string | Replace the base prompt entirely |
| `assign_model` | string | Pin the model used for this conversation/turn |
| `assign_skill` | string[] | Activate skill(s) for this conversation |
| `run_classifiers` | string[] | Opt-in: classify the message with these classifiers (glob) |
| `skip_classifiers` | string[] | Subtract classifiers a lower-priority rule turned on |
| `force_tool` | object | Immediately execute a tool call |
| `route` | object | Routing policy (inbox-plane handoff / labels) |
| `notify` | object[] | Send notification(s) |
| `set_label` | string[] | Apply label(s) to the message |
| `set_priority` | string | Set conversation priority |
| `set_response_policy` | object | Constraints on agent responses |
| `escalate` | object | Escalate to human or different mode |
| `signature_policy` | enum | `keep` \| `strip` \| `compress` outbound signature handling |
| `body_char_budget` | number | Cap the rendered body length fed to the agent |
| `inline_image_limit` | number | Cap inline images embedded from the message |
| `fetch_remote_images` | boolean | Opt-in: fetch remote (https) inline images at ingest |
| `remote_image_max_bytes` | number | Size cap for fetched remote images |
| `start_global_orchestration` | boolean | Promote conversation to org-shared orchestration |

List-typed effects (`enable_tools`, `inject_context`, `set_label`, `assign_skill`, `notify`, …) also
accept a single value, which is coerced to a one-element list.

### Effect Planes (inbox vs orchestration)

Effects split into two **planes** by capability (Domain 10):

- **Inbox-plane effects** are deterministic, act on the message/view, and need no LLM:
  `route`, `set_label`, `set_priority`, `notify`, `escalate`, `start_global_orchestration`.
- **Orchestration-plane effects** shape the agentic run or depend on the model: everything else
  (`enable_tools`, `assign_model`, `inject_context`, `force_tool`, …).

New effects default to the **orchestration plane** (the fail-closed choice). **USER-scope (personal)
rules may carry inbox-plane effects only** — `restrict_to_inbox_plane()` drops any run-shaping effects
from a personal rule, so an individual's rules can sort/route/label their own mail but cannot reshape
the shared orchestration run. (`INBOX_PLANE_EFFECTS` / `orchestration_plane_effects_present()` in
`rules.py`.)

### Priority and Conflict Resolution

When multiple rules match:

1. Rules are sorted by `priority` (highest first).
2. Effects are applied in priority order.
3. For conflicting effects (e.g., two rules set different automation modes), the higher-priority rule wins.
4. Additive effects (e.g., context injections, tool enablements) accumulate from all matching rules.
5. Explicit `disable` effects override `enable` effects at equal priority.
6. Exception blocks prevent a rule from firing regardless of its match.

### Rule Evaluation Timing

Rules are evaluated at specific trigger points:

- **On message arrival:** When a new email is received, rules determine initial handling.
- **On conversation start:** When a new agent conversation is created.
- **On tool invocation:** Before a tool call executes (for approval and enablement rules).
- **On agent response:** Before a response is sent (for policy rules).
- **On schedule:** Time-based rules (e.g., "summarize all unread at 9 AM").
- **On demand:** When explicitly triggered by the user or another rule.

## Agentic Rule Management

### Creating Rules Through Conversation

The agent has tools for rule CRUD operations:

```
User: "Whenever I get an email from anyone at acme.com, inject a note 
       that they're our biggest client and we should prioritize them."

Agent: "I'll create a rule for that. Here's what I'll set up:

        Rule: 'ACME priority context'
        Match: sender_domain = 'acme.com'
        Effect: inject_context = 'ACME Corp is our largest client. 
                Prioritize responsiveness and quality.'
        
        Should I also set their conversations to higher priority?"

User: "Yes, and auto-enable CRM lookup for them."

Agent: "Done. Rule created with these effects:
        - Context injection about ACME's importance
        - Priority: high
        - Enable tools: crm.*
        
        This will apply to all future emails from @acme.com. 
        Want me to apply it retroactively to existing ACME conversations?"
```

### Agent Rule Tools

The builtin rule tools the agent can call are exactly: **`rules.create`, `rules.update`,
`rules.delete`, `rules.list`, `rules.test`** (defined in `setup_tools.py`). All are **skill-gated** —
they are hidden until the rules-management skill is active, so an ordinary mail agent doesn't see them.
(There is no `rules.explain`, `rules.generate`, or `rules.bulk_create` tool.)

#### `rules.create`

Creates a new rule.

**Parameters:**
- `rule` (object) — Full rule definition (match + effects). A rule carries its own `dry_run` flag; a
  dry-run rule that matches emits an `automation.rule_dry_run` event recording what *would* have applied
  instead of applying it.

#### `rules.update`

Modifies an existing rule.

**Parameters:**
- `rule_id` (string)
- `changes` (object) — Partial rule definition (merged with existing).

#### `rules.delete`

Removes a rule.

**Parameters:**
- `rule_id` (string)

#### `rules.list`

Lists rules.

**Parameters:**
- `enabled_only` (boolean) — Only return enabled rules.

#### `rules.test`

Dry-run rule evaluation against a supplied context (no persistence).

**Parameters:**
- `rule` / context inputs — A rule and a simulated message/context to evaluate against.

**Returns:**
- Whether the rule would fire and which effects would be applied.

> **Natural-language rule authoring** (e.g. "always auto-reply to scheduling from my team") is handled
> by the agent *calling `rules.create`* with a structured rule it composes from the conversation — not
> by a dedicated `rules.generate` tool. Likewise, "explain why a rule fired" is answered from the
> `automation.rule_fired` / `automation.rule_dry_run` events in the conversation stream, not a
> `rules.explain` tool.

## Bulk Rule Management

> **Status: the `automailic rules` CLI implements `list`, `create`, `update`, `delete`, and `test`.**
> The `generate` / `import` / `export` subcommands shown below are **not implemented** — treat them as
> planned. For bulk setup today, drive `rules.create` through the agent or script `automailic rules
> create`.

```bash
# PLANNED (not yet implemented):
automailic rules generate --from-file ./our-email-policies.md
automailic rules import ./rules.yaml
automailic rules export --format yaml > current-rules.yaml
```

The agent can also generate rules from observation:

```
User: "Look at my last 30 days of email and suggest automation rules 
       based on patterns you see."

Agent: "I analyzed your email patterns. Here are my suggestions:

        1. Scheduling emails from @ourcompany.com (47 instances)
           → Suggest: auto-handle with calendar tools
        
        2. Weekly reports from analytics@tool.com (4 instances)
           → Suggest: auto-summarize and archive
        
        3. Vendor invoices (12 instances)
           → Suggest: auto-extract amounts, auto-label as 'invoices'
        
        Want me to create any of these?"
```

## Dynamic Prompt Assembly

One of the rules engine's most powerful capabilities is assembling the agent's prompt dynamically based on context:

### Prompt Layers

```
Base system prompt (global)
  + Tenant/organization layer
    + Mailbox-specific layer
      + Rule-injected overlays (from matching rules)
        + Skill instructions (if a skill is active)
          + Conversation-specific context (injected by rules)
            = Final assembled prompt for this turn
```

### Example

For a message from `cfo@acme.com` about an invoice, labeled "finance":

```
Base prompt: "You are an email assistant..."
+ Tenant layer: "Our company is Widget Corp, a B2B SaaS company..."
+ Rule (acme.com): "ACME Corp is our largest client. Prioritize quality."
+ Rule (finance label): "For financial discussions, be precise with numbers."
+ Rule (invoice intent): "Extract invoice details using auto.extract."
+ Skill (invoice-processing): "When you receive an invoice: 1. Extract..."
= Complete context for the agent's next turn
```

## User-Facing Rule Views

### Rule List (in configuration thread or admin panel)

- Shows all rules with name, match summary, effect summary, status, fire count.
- Sortable by priority, last fired, creation date.
- Filterable by scope, effect type, or enabled status.
- Quick enable/disable toggle.

### Rule Visualization

- For complex rule sets, a visual representation showing:
  - Which rules overlap in their match criteria.
  - Priority ordering and conflict resolution.
  - Coverage: what percentage of incoming mail matches at least one rule.
  - Gap analysis: patterns in email that no rule covers.

### Rule Activity Log

- Every time a rule fires, an event is logged.
- Users can review: "Why did the agent do X?" → "Rule Y fired because Z."
- Accessible from the thread panel (system notes show rule firing) and from the admin view.

## Safety and Guardrails

### Preventing Dangerous Rules

- Rules that enable fully automated sending to external recipients require elevated confirmation.
- Rules created by the agent (from pattern observation) default to `dry_run` mode for a trial period.
- Rules affecting multiple conversations show an impact preview before activation.
- Rules cannot override security policies set by tenant administrators.

### Admin Override

- Tenant admins can set non-overridable rules (e.g., "all external emails require review").
- Admin rules have a reserved priority band that user rules cannot exceed.
- Admin rules are visible to users but not editable by them.

### Expiration and Review

- Rules can have an `expires_at` timestamp for temporary policies.
- Rules can have a `review_after` duration that prompts the user to confirm the rule is still wanted.
- Unused rules (never fired in N days) surface a suggestion to archive them.

## Performance

- Rule evaluation must be fast (< 10ms for typical rule sets).
- Rules are compiled into an optimized evaluation structure on creation/modification.
- Complex pattern matching (regex, intent detection) may be pre-computed when messages arrive.
- The rule set is cached in memory; persistence is for durability, not runtime evaluation.

## Data Model

```
Rule {
  id: string
  tenant_id: string
  name: string
  description: string
  priority: number
  enabled: boolean
  match: MatchConditions
  effects: Effects
  exceptions: MatchConditions[]
  created_by: string (user_id or "agent" or "system")
  created_at: timestamp
  updated_at: timestamp
  expires_at: timestamp | null
  review_after: duration | null
  fire_count: number
  last_fired_at: timestamp | null
  dry_run: boolean
  tags: string[]
}
```

## Relationship to Other Documents

- **Registering functionality:** Tool enablement rules are a primary use case.
- **Media tooling:** Forced automation tools (summarize, extract, classify) are triggered by rules.
- **Agentic execution:** Rules determine the agent's runtime configuration for each turn.
- **Product spec:** Progressive autonomy is implemented through rules that upgrade automation modes.
- **Thread UI:** Rule firing events appear as system notes; rule creation happens through the chat interface.
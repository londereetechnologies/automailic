# Ad-hoc Rules Base Configuration Stories

**Primary phase alignment:** 7.2, 7.3, 7.4  
**Secondary phase alignment:** 8.1-8.4, 9.1-9.2  
**Related tasks:** tasks/phase7/7.2-configuration-agents.md, tasks/phase7/7.3-cli.md, tasks/phase7/7.4-served-config-ui.md, tasks/phase8/8.1-server-packaging.md, tasks/phase8/8.2-horizontal-scaling-support.md, tasks/phase8/8.3-observability.md, tasks/phase8/8.4-data-management.md, tasks/phase9/9.1-package-structure.md, tasks/phase9/9.2-developer-experience.md

The rules engine already exists as an internal primitive. These stories close the remaining gap between internal rule evaluation and a usable operator-facing configuration system, including automation start policies and context-sensitive tool behavior.

---

## Phase 7 Stories

### US7-ARC-01: Propose a Rule from Plain Language

As an operator, I want to describe an automation policy in natural language so that I can create rules without writing raw JSON.

**Acceptance criteria**

- The system turns a natural-language request into a structured draft based on the existing rule schema.
- The draft shows match conditions, effects, scope, and approval consequences before it is saved.
- The operator can edit, approve, or discard the draft without mutating live rules until confirmation.

### US7-ARC-02: Manage Rules Through Shared CRUD Surfaces

As an operator, I want the same rule definition model available from API, CLI, and agent tools so that rule management is consistent across all configuration surfaces.

**Acceptance criteria**

- Rule create, list, update, and delete operations use one shared schema and validation path.
- API, CLI, and agent-invoked rule actions return consistent payloads and errors.
- Rule changes are attributable to an actor and can be replayed from an audit trail.

### US7-ARC-03: Force Specific Tools When a Rule Matches

As an operator, I want a rule to require a specific tool call when certain mail arrives so that required processing steps happen even before the agent improvises.

**Acceptance criteria**

- A rule can declare a force-tool effect with validated tool name and arguments.
- Matching force-tool rules execute through the normal tool framework and approval boundary model.
- Forced execution is visible in the conversation timeline and audit history.

### US7-ARC-04: Promote Ad-hoc Conversation Guidance into Reusable Rules

As an operator, I want to turn a one-off conversation instruction into a reusable rule so that repeated guidance becomes maintainable automation.

**Acceptance criteria**

- A conversation surface can propose a reusable rule based on a current conversation or event.
- The operator can choose tenant, mailbox, sender/contact, label, or conversation scope.
- Promotion preserves an explanation of where the rule came from and why it was created.

### US7-ARC-05: Review Conflicts, Dry-runs, and Rollback Before Committing

As an operator, I want to preview how a rule behaves so that I do not accidentally create unsafe or redundant automation.

**Acceptance criteria**

- The system can dry-run a proposed rule against representative messages or conversations.
- The preview highlights conflicts, overlap, precedence, and merged effects with existing rules.
- Operators can roll back the most recent change or restore a previously known-good rule version.

### US7-ARC-06: Work with Compact Rule and Approval Widgets

As an operator, I want rule and approval controls rendered as compact widgets so that I can safely configure automation from narrow plugin-style panels.

**Acceptance criteria**

- Rule proposals, tool-call status, and approval requests render as specialized widgets instead of generic JSON-only cards.
- Approval widgets support approve, deny, and later modify flows without leaving the current surface.
- Widget density stays usable in narrow 320-420px containers as well as full browser views.

### US7-ARC-07: Choose How Automation Initializes

As an operator, I want rules to choose whether automation starts on user view, user input, message receipt, or an explicit button so that each workflow starts at the right moment.

**Acceptance criteria**

- The shared rule schema supports initialization modes `user_view`, `user_input`, `message_received`, and `button`.
- The default remains waiting for the first user input unless a rule explicitly overrides that behavior.
- Message-received initialization can start an agent run as part of ingestion without requiring an initial user chat event.
- User-view and button-triggered starts record distinct wake reasons that appear in timeline, audit, and dry-run output.

### US7-ARC-08: Control Tool Acceptance with Rules

As an operator, I want rules to decide whether tools run automatically or wait for approval so that low-risk actions can flow while sensitive actions remain gated.

**Acceptance criteria**

- Rules can require approval, auto-approve, or inherit default approval behavior per tool pattern, category, or other matched context.
- Rule proposals and dry-runs show which tools change approval mode and why.
- Tool-call history records when approval behavior came from a rule instead of the tool definition's default configuration.

### US7-ARC-09: Inject Contextual Tool Defaults and Configuration

As an operator, I want rules to prefill tool inputs and adjust tool configuration from conversation context so that automation starts from the right defaults without hardcoding every case.

**Acceptance criteria**

- Rules can supply default tool inputs, metadata, or configuration overlays derived from the matched context.
- Dry-run previews and live tool widgets show both rule-supplied defaults and the final resolved inputs.
- Contextual defaults stay auditable and can still be reviewed or refined before high-impact execution.

---

## Phase 8 Stories

### US8-ARC-07: Ship a Baseline Rules Configuration with Deployment

As a deployer, I want to package default automation and approval rules with a deployment so that new environments start from a known baseline.

**Acceptance criteria**

- Packaged deployments can load an initial rules baseline or seed bundle.
- Startup validates rule schema compatibility before enabling the baseline.
- Baseline bundles can include automation initialization policies and tool approval/default-input policies in addition to standard match/effect rules.
- Baseline changes are documented as part of release and upgrade notes.

### US8-ARC-08: Observe Rule Firings and Forced Tool Activity in Production

As an operator, I want to see rule matches, forced tools, and approval bottlenecks in production so that I can debug policy behavior quickly.

**Acceptance criteria**

- Logs, metrics, and traces identify rule IDs, rule names, tool calls, and conversation IDs.
- Dashboards and diagnostics distinguish matched, skipped, blocked, and failed rule-triggered actions.
- Diagnostics expose wake causes such as `user_view`, `user_input`, `message_received`, and `button`, plus resolved tool approval and default-input overlays.
- Audit and operational views make it possible to answer why an automation path happened.

### US8-ARC-09: Run Rule-triggered Work Safely Across Multiple Nodes

As a deployer, I want forced rules to behave correctly in a distributed system so that scaling out does not duplicate high-impact actions.

**Acceptance criteria**

- Rule-triggered tool execution is idempotent across retries and worker failover.
- Distributed execution preserves approval boundaries and auditability.
- Distributed execution deduplicates rule-selected auto-start paths for message receipt, user view, and button initiation.
- The system exposes diagnostics for duplicated, abandoned, or skipped rule-triggered work.

### US8-ARC-10: Export, Restore, and Migrate Rule Baselines

As an operator, I want rules to travel safely between local and hosted deployments so that automation policy is portable.

**Acceptance criteria**

- Export and import formats include rules, audits, and baseline metadata.
- Backup and restore workflows preserve rule IDs and dependencies.
- Automation start policies, tool approval overrides, and contextual tool defaults survive export, restore, and migration intact.
- SQLite and Postgres migration paths verify that rule definitions survive intact.

---

## Phase 9 Stories

### US9-ARC-11: Embed Rule Authoring Outside the Reference Server

As an integrator, I want reusable rule management contracts so that I can embed rule authoring into another product without depending on Automailic-specific pages.

**Acceptance criteria**

- Shared backend interfaces cover rule CRUD, dry-run, conflict explanation, audit retrieval, automation start policy, and tool configuration overlays.
- Shared frontend interfaces can render rule proposals, rule summaries, and approval widgets in embedded hosts.
- Public contracts describe which parts of rule authoring are stable for external consumers.

### US9-ARC-12: Reuse Compact Rule Widgets Across Hosts

As an integrator, I want rule and approval widgets packaged separately from host glue so that Outlook, Gmail, Thunderbird, and custom hosts reuse the same interaction model.

**Acceptance criteria**

- Shared UI packages expose the compact rule and approval widgets independently of any single shell.
- Host adapters stay thin and do not fork the core widget behavior.
- Embedded hosts can reuse compact controls for explicit run buttons and wake-source-aware rule widgets without rebuilding the interaction model.
- Narrow-host rendering rules remain part of the supported package contract.

### US9-ARC-13: Validate External Rule Integrations with Docs and Conformance Suites

As an integrator, I want examples and test harnesses for rule configuration so that I can extend the system safely.

**Acceptance criteria**

- Documentation shows how to create, dry-run, apply, export, observe, and trigger rules from embedded environments.
- Example integrations demonstrate shared rule APIs and widgets in a non-reference host.
- Conformance checks validate rule payload compatibility, audit behavior, wake-policy behavior, tool-default overlays, and host rendering constraints.
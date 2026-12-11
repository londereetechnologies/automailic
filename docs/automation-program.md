# Automation Programs — a replacement for the priority cascade

> **Status: accepted and implemented (2026-09-15) on `domain-14-deployment`; revised
> 2026-09-26 by the agent-contract pass (§9).** Code: `src/automailic/program/` (model,
> parse, render, compile, migrate, reference, summary), `src/automailic/rules.py` (executor +
> `RulesEngine` program store), `src/automailic/setup/programs.py` (get / put / upsert_step /
> remove_step / explain), tools `program.*`. Deviations from the original proposal are in §8;
> §9 is the contract an agent can rely on and how it was tested. Supersedes the
> priority/scope-fusion model in `docs/rules-engine.md`.

## 1. Why the current engine cannot be fixed in place

The engine in `src/automailic/rules.py` is a **priority cascade**: every rule carries an integer,
all rules whose scope applies are unioned, sorted by `(priority, created_at)`, evaluated in one
pass, and their effects merged (lists append, scalars highest-priority-wins, budgets min-clamp,
maps first-writer-wins with a conflict log). Classifiers are separate objects selected by name
from `run_classifiers`, executed by the runtime, after which the cascade is re-run so tag rules can
fire.

Three properties follow from that shape, and none is a bug:

1. **Order is invisible at write time.** An agent creating a rule sees only its own rule and
   invents a number. Whether that number lands above or below the classifier it depends on is
   unknowable without listing every other rule. The lint I added last session
   (`dependency_warnings`) detects some of the resulting dead rules after the fact. That is a
   symptom detector bolted onto the cause.
2. **Dependencies are implicit and unenforced.** A rule that matches on `tag: junk` has a hard
   dependency on the classifier that emits `junk`, but the model has no edge for it. The runtime
   compensates with a multi-pass "classify, then re-evaluate everything" loop. A dependency that
   is expressed only by "hope the numbers line up" is not a dependency.
3. **Scope fusion multiplies edge cases.** GLOBAL, MAILBOX and USER rules are unioned into one
   sorted list. Precedence between planes is therefore also a number, plus a plane restriction,
   plus a scope-ceiling validator, plus `start_user_orchestration` forks. Every feature added to
   one plane has to be re-checked against the merge semantics of the other.

The fix is not another lint. It is to make execution order and dependency **the same thing the
author writes**, so that the question "what runs, when, and why" has exactly one answer that is
visible in one place.

## 2. What other systems do

| System | Order model | Dependency model | Stop / short-circuit | Lesson for us |
|---|---|---|---|---|
| **Sieve (RFC 5228)**, procmail | Script order. `if / elsif / else` blocks run top to bottom. | Implicit: earlier statements set state later ones read (variables ext.). | `stop` ends the script; `fileinto`/`discard` cancel the implicit keep. | One file, top-to-bottom, is fully explainable by reading it. Nobody has ever asked what Sieve's "priority" is. |
| **Outlook / Exchange inbox rules** | Ordered list, user drags to reorder. | None. | Per-rule "stop processing more rules". | The non-programmer model. Order and stop are the only two concepts. |
| **Gmail filters** | Unordered; every matching filter applies. | None. | None; conflicts resolved by fixed built-in precedence. | Works only because the action vocabulary is tiny. Not viable once actions call LLMs and tools. |
| **Drools / OPS5 / Rete** production rules | Unordered; `salience` (priority) + agenda groups + activation groups resolve conflicts. | Implicit via working-memory facts; re-fires on every fact change. | Retract facts / halt. | **This is what we built.** The literature on Drools is largely about how hard salience makes reasoning about execution. The multi-pass re-evaluate loop is the Rete agenda, hand-rolled. |
| **GitHub Actions** | Jobs are a DAG. | Explicit `needs:`; `if:` may read `needs.<job>.outputs.*`. | `if:` false skips the job; dependents of a skipped job are skipped unless they opt in. | Named nodes, explicit edges, outputs referenced by node name. Reading a workflow tells you exactly what runs. |
| **Airflow / Dagster / Argo** | DAG; scheduler topologically sorts. | Explicit edges (`>>`, `needs`, `depends_on`); Dagster also derives edges from asset references. | `ShortCircuitOperator` / branch operators skip downstream. | Parallelism is free wherever there is no edge. Short-circuit is a node, not a global flag. |
| **Terraform / Make / Bazel** | Derived topological order. | **Derived from references**: using `aws_vpc.main.id` creates the edge; `depends_on` only for hidden effects. | n/a | The author never writes an order. Referencing an output *is* declaring the dependency, and an undefined reference is a compile error. |
| **OPA Rego / Datalog** | Stratified by reference. | Rule bodies reference other rules' heads. | n/a | Same principle as Terraform, in a logic setting. Unordered but fully determined. |
| **Home Assistant / n8n / Zapier** | Each automation is an independent trigger → conditions → sequence. | None between automations; sequences have `choose`, `if`, `stop`. | `stop` action within a sequence. | Independent programs per trigger. No cross-automation merge semantics at all. |
| **Starlark / RestrictedPython / Lua / CEL** | Imperative code. | Whatever the code does. | `return`. | Maximum expressiveness; agents write it fluently. Costs: sandbox, no static trace, no UI rendering, harder to guarantee "one file explains itself". |

Two patterns recur in every system that people find *legible*:

- **The author writes the order, or the order is derived from what the author references.
  Never a free-floating number.**
- **Short-circuit is an action inside the program, not a merge-time post-process.**

And one anti-pattern: production-rule engines with salience are the systems people cannot reason
about. We should stop being one.

## 3. Proposal: one program per plane, executed top to bottom

### 3.1 Shape

- An **automation program** is a single ordered document of named **steps**.
- There are exactly **two kinds of program**, and they do not merge:
  - **Org program** (one per tenant). Runs when a message arrives in *any* mailbox.
  - **Mailbox program** (one per mailbox). Runs when a message arrives in *that* mailbox, after
    the org program has finished. It sees the org program's outcome as plain facts on the message
    (tags, folder, labels) and nothing else.
- The USER scope goes away. A user without a mailbox has nothing to run a program against; a user
  with a mailbox has a mailbox program. Shared mailboxes get one program, owned by whoever admin
  policy says.
- **There is no priority field.** Position in the file is the execution order. `previous_rule_fired`
  is gone; a step reads `steps.<name>.fired` instead, and it may only name a step above it.
- **Classifiers are steps**, written where they run, in the file that uses their tags. A step that
  conditions on `tag: junk` must be below a `classify` step that declares `junk` in its output. The
  compiler rejects the file otherwise. There is no `run_classifiers`, no `skip_classifiers`, no
  `requires_tags`, and no re-evaluate loop: tags produced by step 3 are simply visible to step 4.
- **`stop` is an action.** It ends the current program for this message. Nothing is merged and
  nothing is post-processed. The org program's `stop` does not stop the mailbox program; the
  org-only `contain` action does (that is the one authority edge between planes, and it is a hard
  freeze that already exists).
- **Settings are assignments.** `set:` writes conversation configuration (model, prompt overlay,
  tools, approval mode, budgets). Later assignments overwrite earlier ones, lists append, exactly
  like variables in a script. No highest-priority-wins, no min-clamp, no conflict log.
- **Tool-call policy is a table, not steps.** Conditions on `tool_name` / `tool_has_side_effects`
  are evaluated at call time, not on message arrival, so they never belonged in an ordered path.
  They move to a `policies:` block: tool glob → `approval: required | auto | permission:<role>`.

### 3.2 Execution semantics (the whole spec)

1. A message arrives in mailbox M of tenant T. Facts: the message, its thread, the mailbox, the
   actor's active skills, current time.
2. Run T's org program: for each step in order, if `when` holds and no `unless` holds, run its
   actions in order. Actions change the facts later steps see: `classify` adds tags, `move`
   changes the folder, `label` adds labels. `stop` ends the program.
3. Run M's mailbox program the same way, with the org program's resulting facts visible.
4. The union of `set:` assignments becomes the conversation's config; the final `move` is
   carried out at the provider; labels, notifications and escalations are recorded. A `run:`
   tool and a `forward` happen when the assistant next starts on the thread.
5. Every step run, skipped, or stopped is recorded in a **trace** that says which condition
   held or failed. The trace is the answer to "why".

That is the entire model. Parallelism is an implementation detail: two adjacent `classify` steps
with no data dependency between them may be executed concurrently by the engine without changing
the observable result, because the model is sequential and only the trace order matters. We can
add that optimization when LLM latency justifies it.

### 3.3 File format

Markdown with YAML blocks. One document, one plane. The step's `## heading` is its name
and its only identity.

```markdown
# Mailbox program: alex@example.com

## Blocked senders
```yaml
description: People and domains I never want to hear from.
when:
  sender: ['*@spammy.example', 'noreply@newsletter.example', '*@marketing.example']
do:
  - move: Junk Email
  - set: {assistant: off}
  - stop
```

## Classify inbound
```yaml
when: {folder: Inbox}
do:
  - classify:
      name: inbound-triage
      classes:
        junk: Unsolicited bulk mail or scams.
        newsletter: Subscribed periodic mail with an unsubscribe link.
        rfq: A customer asking for a freight quote.
```

## Junk
```yaml
when: {tag: junk}
do:
  - move: Junk Email
  - set: {assistant: off}
  - stop
```

## Newsletters
```yaml
when: {tag: newsletter}
do:
  - move: Newsletters
  - set: {assistant: off}
```

## Quote requests
```yaml
when: {tag: rfq}
do:
  - run: {tool: tms.lookup_customer, as: customer}
  - set:
      skills: [freight-quoting]
      assistant: on-arrival
      replies: draft
      instructions: Quote from the TMS rate card; attach the PDF.
```
```

Reading this file top to bottom tells you everything. `Junk` cannot be placed above
`Classify inbound`; the compiler says so, with the line number and the fix. `Quote requests`
depends on `Classify inbound` for the same reason. `Blocked senders` costs no model call for
anyone it matches because it stops before the classifier. (A step's `run:` tool is called when
the assistant starts on the thread, here on arrival; its result is handed to the assistant.
Programs have no templating: tool arguments are literal.)

### 3.4 Step schema

```yaml
when:    <conditions>        # all must hold; omit = every message
unless:  [<conditions>, ...] # any one holding skips the step
do:                          # ordered actions
  - move: <folder>           # at arrival; later steps see the new folder
  - copy: <folder>           # at arrival; the message stays where it is too
  - later: {after: 4h, do: [<copy|mark_read|mark_unread>..., <move|archive|remove|delete>]}
                             # wait, then act on that message (skipped if it already left)
  - label: [<label>, ...]    # later steps see the labels
  - classify: {name, classes: {tag: description}, multi_label}   # one model call
  - set: {assistant, replies, approval, skills, tools, disable_tools, model, instructions}
  - notify: {message}
  - escalate: {message, severity}
  - run: {tool, args, as}    # when the assistant next starts on the thread
  - forward: <address>       # by the assistant on its next run, after the user approves
  - contain                  # org program only
  - stop
description: why the step exists
enabled / dry_run / one_shot / expires_at / meta
```

Settings (`set:`):

| key | meaning |
|---|---|
| `assistant: off \| on-arrival \| on-open \| on-request` | when the assistant starts on the thread (`off`: never on its own) |
| `replies: draft \| send` | `send` lets its replies go out without asking |
| `approval: required \| auto` | `required`: anything that changes something (send, move, call out) waits for the user; reads never do |
| `skills`, `tools`, `disable_tools`, `model`, `instructions` | load skills, enable/disable tools, pick a model, add instructions |

Advanced keys (accepted, rendered, not in the headline reference): `context`,
`prompt_template`, `permission`, `auto_approve_tools`, `tool_argument_defaults`,
`tool_context_overlays`, `body_char_budget`, `inline_image_limit`, `signature_policy`,
`fetch_remote_images`, `remote_image_max_bytes`, `start_global_orchestration` (org only).

Conditions: `sender`, `sender_domain`, `recipient`, `subject` (contains), `folder` (by name,
where the message is now), `label`, `tag`, `missing_tag`, `fired` (a step above, by name),
`has_attachment`, `attachment_type`, `thread_length`, `day_of_week`, `time_of_day` (both in the
server's local time), plus `skill_active`, `conversation_age`, `custom`. A list means "any of";
text ignores case; `*` globs; `/.../` is a regex.

Sender lists are just a `sender:` list. A junk blacklist is `move` + `assistant: off` + `stop`;
a sorting whitelist is `move: <folder>`. No special tool, no special tag.

### 3.5 Compile-time rules (errors, not warnings)

Every write (`program.put`, `program.upsert_step`, `program.remove_step`) is compiled with the
whole program; an error means nothing was applied. It refuses, naming the line, step and fix:

- A `tag:` condition naming a tag no `classify` step above it declares ("move `junk` below
  `classify inbound` (program.upsert_step with after: ...), or move the classifier up").
- `fired:` naming a step at or below the current one, or one that does not exist.
- A mailbox program declaring a tag the org program already declares (use it as it is).
- `contain` / `start_global_orchestration` in a mailbox program.
- A folder (`move:` or `folder:`) no connected mailbox has, with "did you mean"; a `run:` tool
  that is not registered; a skill in `skills:` that does not exist.
- Unknown keys, conditions, actions and settings, each with "did you mean" and the valid words;
  legacy words (`automation:`, `prompt:`, `priority`, `id:`, step `tags:`, `intent`) with their
  replacement.
- Two steps whose names are the same ignoring case and punctuation.
- A `program.put` that would delete steps not listed in `remove_steps`.

Warnings (applied, reported): a step that can never run because an unconditional step above it
stops; a classifier whose tags nothing reads (a model call for nothing); a `tools:` entry that
is not registered; folder names that could not be checked because no mailbox answered.

### 3.6 Agent tool surface

| tool | purpose |
|---|---|
| `program.get(scope?)` | The program as one canonical document: the language reference, what runs before/after it (for a mailbox program, a one-line summary of every org step and the tags it declares), then the steps. Plus `errors`, `warnings`, `can_edit`, `programs`. |
| `program.upsert_step(name, step, after?/before?, scope?, dry_run?)` | Add or replace one step by name (case-insensitive); `after`/`before` places a new step or moves an existing one. `step` is an object (or yaml text). Returns per-field `changes`. |
| `program.remove_step(name, scope?)` | Delete one step; refused if a step below depends on it. |
| `program.put(text, remove_steps?, scope?, dry_run?)` | Replace the whole document; refused if it deletes steps not listed in `remove_steps`. |
| `program.explain(message_id? \| context?, scope?)` | Replay the programs against one message: per step `ran` / `ran, then stopped this program` / `skipped` (with the value that decided it) / `not reached` / `disabled` / `dry run`, plus `outcome` (in program words), `final_folder`, `model_calls`. |

`rules.*`, `classifier.*` and `orchestration.*` tools are gone; the automation skill text is
the generated language reference (`program/reference.py`) plus a short working method.

### 3.7 Rules tab

The Overview view renders the step list in order with the trace column from the last message that
ran through it. The Source view is the file. Drag to reorder rewrites the file. No priority
column, no scope column: the tab shows one program, with a switcher between "Organization" and
"My mailbox".

## 4. What gets deleted

| today | fate |
|---|---|
| `priority`, `(priority, created_at)` sort, orchestration-file `10000 - 10*pos` mapping | gone |
| `_merge_effects`, `merge_conflicts`, scalar/min-clamp/first-writer rules | gone; assignment semantics |
| `run_classifiers`, `skip_classifiers`, `enabled_classifiers`, `ClassifierSpec.requires_tags`, `classification_plan`, classifier fixpoint loop, `_apply_tag_driven_effects` re-evaluation | gone; classify is a step |
| `previous_rule_fired` | replaced by `steps.<name>.fired` with the above-only check |
| USER scope, `validate_scope_ceiling`, `start_user_orchestration`, `FORK_PERMITTED_EFFECTS`, `restrict_to_inbox_plane`, `handoff_from_result` | gone; two programs, facts hand-off |
| `dependency_warnings`, `force_tool_warnings`, `lint_orchestration` scalar-collision lint | replaced by the compiler |
| `BLOCKLIST_TAG`, `SENDER_LIST_TAG`, `_sender_route_key`, `route_sender` absorb logic | gone; a sender list is a `sender:` list |
| `tool_name` / `tool_has_side_effects` conditions | moved to `policies:` |
| `rules.*`, `classifier.*`, `orchestration.*` tools (14) | replaced by 5 `program.*` tools |

Rough size: the six modules mapped above total ~3,300 lines. The replacement is a parser,
a compiler, a sequential executor with a trace, and four tools. I would expect it to land under
half that, with most of the condition-matching code carried over unchanged.

## 5. Migration

One-time, run at startup when a tenant still has `RuleRecord`s and no program:

1. Sort existing rules by current effective priority within each plane (GLOBAL → org program;
   MAILBOX and USER for the same mailbox → that mailbox program, MAILBOX first).
2. Emit each as a step. `run_classifiers: [x]` becomes a `classify` action inlined from the spec;
   if several rules run the same classifier, emit one classify step at the position of the first.
   `previous_rule_fired: id` becomes `steps.<slug>.fired`.
3. Compile. Any error is written to the program as a commented-out step with the error text, so
   nothing silently disappears and the agent's next `program.get` shows exactly what to fix.
4. Keep `RuleRecord` reads for one release behind a flag, then drop the table.

A typical existing rule set migrates to the example in §3.3 almost verbatim.

## 6. Alternative considered: a real language (Starlark)

The strongest alternative is to make each program a Starlark (or RestrictedPython) function
`def on_message(msg, ctx): ...` with `ctx.classify(...)`, `ctx.move(...)`, `return` as stop.
Agents write Python better than they write YAML, and "what executes when" is the program counter.

Not recommended for v0, for three reasons: the trace must be reconstructed from side effects
rather than read off a step list, the Rules tab cannot render or reorder code, and the sandbox is
a security surface we would own. The step format above is deliberately shaped so that it *reads*
as a straight-line script and could be compiled to one later. If the condition vocabulary ever
proves too small, the escape hatch is a CEL-style expression string for `when:`, not a full
language.

## 7. Open decisions

- Whether the org program runs on outbound mail as well as inbound (today: no).
- Named lists (a `customers` sender list several steps reference) were asked for by an agent
  in testing; not added: a `sender:` list per step covers today's cases.
- A per-tenant timezone for `day_of_week` / `time_of_day` (today: the server's local time).
- Whether writing a `forward:` or `run:` step should itself need approval (today, a program
  write is not approval-gated; the forward and the tool call are, when they execute).

## 8. As built (deviations from the proposal)

- **Step model reuses `RuleDefinition`/`RuleEffects`** as the compiled form of a step, so
  every consumer of `merged_effects` kept working. The file's `do:` verbs compile to those
  effects and render back in document words.
- **`stop` and `assistant: off` are separate.** `stop` ends the program for that message;
  `assistant: off` keeps the assistant off the thread.
- **Actions happen at arrival, except two.** `move` is carried out as the message arrives
  (through the mailbox driver; the agent run's routing is the fallback if the provider call
  fails). `run:` executes when the assistant next starts on the thread (it needs a run and the
  approval gate), and `forward` goes through the approval-gated `email.forward` on that run.
- **Pipelines: `copy`, `later`, `remove` (2026-12-09).** `copy:` happens at arrival like
  `move` (on Gmail it adds the folder's label to the same message). `later: {after, do}` queues
  mail actions on that message in a durable table beside the database
  (`automailic/delayed_actions.py`, `<db>.later.db`); the server runs due entries about once a
  minute, skips a message that has left the folder it was in (the user's action wins), and
  retries failures with backoff (10 tries). A `later` after a `move` follows the message to its
  new id (the move hook reads COPYUID). `remove` takes the message out of the folder it is in
  and never loses it: on Gmail it moves to All Mail (only that folder's label goes); elsewhere
  the copy goes to Trash when another folder holds the same Message-ID, else it is archived.
  `program.scheduled` shows the agent what is waiting and what ran. Example, an alert kept in
  the Inbox for four hours and in Alerts for good: `- copy: Alerts` +
  `- later: {after: 4h, do: [remove]}`.
- **Watches, skill activation and change-sets** still call `create_rule`; the engine appends
  their step (its id derived from its name, numbered when taken) so they are ordinary steps.
- **USER scope resolves to the user's mailbox program**; a user without a mailbox has no
  program to write to (creating a watch for them fails with 400).
- **Policies** are a `## policies` section in the same document, overlaid at tool-call time.
- **Migration** runs at tenant bootstrap (`program.migrate.migrate_rule_rows`), inlining each
  classifier at the step that used to opt it in; failures are kept as comments in the file and
  surfaced as warnings.
- **Programs are stored canonically.** A write stores the rendered form (no header, no author
  comments); `program.get` renders it with a fresh reference header. Stored text in older words
  is read leniently and rewritten in current words on the next write.
- **Workflows (bundles).** A business process the operator describes ("price quote requests
  with our tools, make the PDF, send it to me to approve") becomes ONE change-set of kind
  `workflow` (`setup/workflows.py`): a skill (the procedure and the tools it `activates`) plus
  program steps, usually a classify step and a guarded step
  `when: {tag: <class>}` / `set: {skills: [<id>], assistant: on-arrival, replies: draft | send,
  auto_approve_tools: [...]}`. `workflow.propose` stages the steps in order on copies of the live
  programs (a later step may read a tag an earlier one in the bundle declares) and dry-runs them
  through the program writer, counting the bundle's own skill as registered; any error rejects
  the bundle and nothing is stored. `reply_mode` (approve_each | automatic) fills in `assistant`
  and `replies` where the trigger step is silent, and a trigger step without `when:`, with
  `approval: auto`, or auto-approving a send under approve_each is refused.
  `workflow.activate` is approval-gated: its card (`{"kind": "summary"}` via the tool's
  `approval_preview` hook) says in plain words when it runs, how replies go out, what runs
  without asking and which tools it uses; the operator's approval is the go-live decision and
  is recorded (`approved_by`, `approval_request_id`). Commit registers the skill, then writes
  each touched program once (org first), all or nothing. `workflow.rollback` (also gated) puts
  back each program's exact prior text when nothing has touched it since, otherwise removes only
  the workflow's steps through the compiler so later edits survive; `workflow.pause`/`resume`
  toggle `enabled` on the steps it added; `workflow.test` dry-runs a draft against a described
  email. Limitation: a mailbox step reading a tag that a new org step in the same bundle declares
  is refused at propose (the mailbox program is checked against the stored org program).

## 9. The agent contract (2026-09-26)

The owner's bar: agents must have zero trouble editing and interpreting a program. This pass
was driven by evidence, not taste: three cold agents (two Haiku 4.5, one Sonnet 5) got only
what the product agent gets (the skill text and tool descriptions), a sandbox tenant seeded with
a copy of the live programs, and realistic requests. Their tool calls ran against the real
service through the tool registry; their final programs were checked with `program.explain`.

### 9.1 What the baseline agents got wrong, and why

| observed | root cause | fix |
|---|---|---|
| Asked to keep blocked senders away from the spam classifier, an agent added `stop` to the mailbox blocklist and reported success. The org classifier still ran first. | Nothing in a mailbox program says the org program runs before it, or what it does. | `program.get` of a mailbox program opens with a one-line summary of every org step and the tags it declares ("It always runs first; nothing in this program can skip it"); `explain` lists `model_calls`. |
| Asked to "start working on quote requests as soon as they arrive", an agent set `automation: automated`, which sends replies without approval, and told the user sends would still wait. | One key, `automation`, meant both *when* the assistant starts and *how much* it may do. | Two keys: `assistant: off \| on-arrival \| on-open \| on-request` and `replies: draft \| send`. `automation:` is refused with the replacement. |
| An agent found `initialization_policy` through the `rules.test` schema and used internal field names in `set:`. | The reference trailed off with "..." and the explain output spoke internal field names. | The reference lists every setting; `set:` accepts only documented and advanced words; `explain` reports `outcome` in program words; `rules.test`/`rules.list` removed. |
| The docs said the compiler rejects unknown folders; an agent moved mail to "Totally Fake Folder" with no error. | The live folder check silently switched off when no mailbox answered. | A write that cannot check folders says so as a warning; `folder:` conditions are checked too. |
| A mistyped skill id compiled silently. | Skills were not checked (tools were). | Unknown skills are an error with "did you mean". |
| `day_of_week: [Sa]` compiled and would never fire; the timezone was undocumented. | Day names were validated at match time (a crash), not at write time. | Validated when written; days and times use the server's local time, documented. |
| Replacing a step silently dropped its description; replacing "in place" changed the step's id. | Two identities (id and name) and no report of what a replace changed. | The name is the only identity; every write returns per-field `changes` ("description removed"). |

Found by reading the code while the agents ran, and fixed in the same pass:

- `move:` only happened when an agent run started, so a junk step with `assistant: off` never
  moved anything. Moves now happen at arrival.
- Microsoft Graph reports a message's folder as an opaque id, so `folder: Inbox` never matched
  Graph mail. The Graph driver now resolves the folder's display name (cached per folder), and
  the program run and stored message use it.
- `approval: required` gated every tool in the thread, including reads. It now holds actions
  that change something.
- `prompt: "Be brief"` was silently ignored (the key took a template id). Text is now
  `instructions:`; a template is `prompt_template:`.
- Bare YAML `on`, and `17:30` (read as the integer 1050), broke steps on quoting technicalities.
  They now mean what was written.
- Steps below a `move`/`label` saw the old folder and labels. Facts now follow the actions,
  including from the org program into the mailbox program.
- `program.put` with a partial document deleted every step it left out. Deletions must now be
  named in `remove_steps` (or done with `program.remove_step`).
- `program.upsert_step` with `after:` on an existing step ignored the position, so the
  compiler's own fix ("move X below Y") could not be applied. It now moves the step.

### 9.2 Before and after (same agents, same requests)

| agent / requests | before | after |
|---|---|---|
| A (Haiku): block a sender and a domain; newsletters to a folder; "why did this go to junk?"; unblock one sender | Done, 0 errors, but replacing the blocklist silently dropped its description and changed its id; unaware that the org program runs first. | Done, 0 errors. Confirmed the unblock from `changes` ("-kat@..."), kept the description current, explained the junk move from the replay ("classifier not re-run; tags from arrival: spam"). |
| B (Haiku): label + approve supplier invoices; keep blocked senders away from the classifier; notify on urgent customer mail; "what happens to this email?" | Told the user a mailbox `stop` avoided the classifier. False: the org classifier runs first. | Read the org program from the mailbox document's header, put the sender list above the org classifier with `stop`, verified `model_calls: []`. It copied the list into the org program. Owner's decision: a person's block list stays in their mailbox program and the org classifier seeing that mail is fine; the skill now says so. |
| C (Sonnet): archive GitHub mail first; quote requests get a skill and start at once; weekend urgent mail to on-call; plain-English walkthrough | Set `automation: automated` (sends without approval) and told the user sends would still wait; used an internal key found through a schema; a fake folder and a mistyped skill were accepted. | `assistant: on-arrival` (starts sooner, sends nothing on its own). The missing skill was refused, so it told the user instead of pretending. It limited the urgency classifier to weekends and non-junk mail, and set `assistant: on-arrival` on the forward step because a forward happens on the assistant's run. |

### 9.3 Rules an agent can rely on

1. What you read is what happens: actions are carried out at arrival (except `run`/`forward`,
   documented as such), and every step below sees the facts the steps above produced.
2. One vocabulary: the reference is generated from one module and heads every document; the
   parser accepts exactly its words (a test checks they agree); legacy words are refused with
   the replacement.
3. A step's name is its identity everywhere: headings, `fired:`, `after`/`before`, explain,
   write results.
4. Nothing is lost silently: deletions must be named, replacements report what changed, the
   engine refuses to store a program it could not read back.
5. Errors carry the fix: the line, the step, the valid words, and a "did you mean".

## 10. Decision models: cheap classifiers that say how sure they are (2026-09-27)

Every `classify` step used to be a structured-output call to the assistant's model: one
full language-model call per message that reaches it, on the mail watcher's path (classify
runs inside `ingest_message`, before the agent turn), and no way to know how sure the answer
was. A **decision model** is a small, fast model that answers typed questions with
probabilities instead of text ("System One", the vocabulary TypeSafe's Jev introduced and
compatible servers adopted): *choice* (pick one option, with a probability for each), *noul*
(the probability that a yes/no statement is true) and *score* (a level on a 2-10 step scale).
It cannot write, call tools or act on instructions hidden in an email, and it reports
confidence. When one is connected and checked, classify steps run on it, and two program
words let a program act only on answers it is sure of.

### 10.1 Providers (`decision_models.py`)

| provider | what | endpoint (`base_url`) | key |
|---|---|---|---|
| `systemone` (default) | The System One API: TypeSafe Jev (`jev-latest`), and servers with the same API: Featherless `simple-jev` (turns any open model into it), Laya, Cloudflare Workers AI (its `{"result": ...}` envelope is unwrapped) | `https://api.typesafe.ai/v1` (POST `.../systemone`); a full endpoint URL also works | secure form, or env `AUTOMAILIC_DECISION_API_KEY`; none for a local server |
| `openai_logprobs` | Any OpenAI-compatible chat model that returns token log-probabilities (Ollama, vLLM, llama.cpp, LM Studio, small hosted models). Each question is ONE output token (a letter, yes/no, or a digit), scored from `top_logprobs` | e.g. `http://localhost:11434/v1` | none for a local server |
| `same_as_assistant` | The assistant's own provider and key with a smaller model (e.g. `claude-haiku-4-5`) through the existing structured-output path | - | none (the assistant's) |

A classify step becomes questions (`classifier.classifier_questions`): a multi-label
classifier asks one yes/no question per class (a System One server reads the message once
for all of them, in one request); a single-label one asks one choice; a one-class one is a
yes/no question either way. The log-probability adapter sends one request per question and
reads at most 6,000 characters of the message (local servers often run small context
windows and drop the start of a longer prompt, instructions included); a choice there is
capped at 20 options (`top_logprobs`). Rate limits (429/503/529) are retried twice with a
short backoff; the default timeout is 8 s. Classify runs inline as each email is read, one
at a time per mailbox, so a dead endpoint would otherwise cost a timeout per message: a
circuit breaker (`program_classifier.DecisionBreaker`, one per runtime, shared by classify
steps and policy checks) skips a model for 60 s after 3 failures in a row. A skipped call
fails at once (the message gets its `uncertain` tag; a checked call waits for the user),
then one call is let through to see whether it is back.

### 10.2 Where classify steps run (`program_classifier.py`)

1. On the decision model when it is configured, enabled, has its key, and its **last check
   passed**. A change of provider, model or endpoint clears the check, so steps go back to
   the assistant's model until `decision.healthcheck` passes again.
2. Otherwise on the assistant's model, as before. `model: assistant` on a classify step
   keeps it there even when a decision model is ready (for the rare judgement that needs it).
3. A decision model that cannot answer (unreachable, refused key, unusable reply) is a
   **failure**, recorded in the trace, and the step's `uncertain` tag is added. It never
   falls back to the assistant's model on its own: that model reports no confidence, so
   `min_confidence` would silently stop meaning anything.
4. With neither model, classify steps are skipped as before ("no model is configured"). A
   decision model alone is enough: triage works without an assistant model.

The resolution happens on every call from current config, so connecting one takes effect on
the next message with no restart (the embedding model works the same way).

### 10.3 Program words

````markdown
## Classify inbound
```yaml
when: {folder: Inbox}
do:
  - classify:
      name: inbound-triage
      min_confidence: 0.8        # or 80%
      uncertain: needs-review    # declared like a class: steps below may read it
      classes:
        junk: Unsolicited bulk mail or scams.
        rfq: A customer asking for a freight quote.
```

## Needs review
```yaml
when: {tag: needs-review}
do:
  - notify: {message: The classifier was not sure about this one}
  - set: {assistant: on-open}
```
````

- **Single-label** (`multi_label: false`): the most likely class is tagged only when its
  probability is at least `min_confidence`; otherwise no class, and the message is uncertain.
- **Multi-label** (default): every class with probability at least `min_confidence` is
  tagged (without `min_confidence`: more likely than not). The message is uncertain when the
  model is unsure either way about any class (a probability between `1 - min_confidence`
  and `min_confidence`), so "rfq 95%, junk 50%" is tagged `rfq` *and* sent for review.
- `uncertain: <tag>` is added when the message is uncertain **or the call failed** (no
  answer is not a "no"). Without it, an uncertain message simply gets no tag.
- On a model that reports no confidence (the assistant's, or `same_as_assistant`) every
  answer counts as sure; the compiler warns when a step sets `min_confidence` there.
- Existing program text is unchanged and renders exactly as before; the new keys are only
  written back when set.

### 10.4 Policy checks: autonomy with a guard

````markdown
## policies
```yaml
- {tool: email.reply, check: 'The reply only confirms the order and promises nothing new'}
```
````

A call that would run **without asking** (because of `replies: send`, `approval: auto`, or
`auto_approve_tools`) first has the decision model judge the check against the action the
call will take; it runs only when the model is at least `min_confidence` sure (default 0.9)
that the statement holds. Otherwise it waits for the user, and the blocked tool call says
why ("check not met (62% sure, needs 90%): ..."). The gate fails closed: a check that
cannot run (no decision model that reports confidence, an unreachable endpoint) holds the
call. A check never lifts a wait: a call that asks anyway is not checked. Every result,
pass or fail, is kept on the tool call's event (`metadata.policy_checks`), so "why did this
go out without asking?" has an answer.

The check reads **what the call will do** (for mail, the exact outbound message from the
approval preview: recipients, subject, attachments, body), never the message it answers, so
a sender cannot write the check into passing. Implemented as one step in
`ToolRegistry.invoke_tool`, after the file send policy (`tool_framework` "policy checks").

### 10.5 Where it shows

- `program.get`: the document says `CLASSIFY STEPS run on ...` (which model, and whether
  `min_confidence` has any effect there).
- Compiler warnings: `min_confidence` on a model that reports no confidence (or pinned to
  `model: assistant`); a policy `check` with no decision model to answer it.
- The arrival trace and the thread's rule-fired events: `classify 'inbound-triage' ->
  ['rfq'] (rfq 93%, junk 2%; jev-latest)`, or `... not sure enough ...`, or `(no answer:
  ...)`.
- Each message keeps `metadata.classifications` (tags, probabilities, model); `program.explain`
  (which never re-runs classifiers) says "on arrival it said rfq (rfq 93%; jev-latest)".

### 10.6 Connecting one

Like the embedding model: non-secret values through `decision.configure` (skill
`builtin.connect_decision_model`, admin tools) or `POST /api/config/decision`; the key through
the secure-input form (never in chat), `POST /api/config/decision/secret`, or the env var;
then `decision.healthcheck` / `POST /api/config/decision/check` asks one sample question
(an invoice email: "is this about an invoice?") and records `last_check`. Status:
`needs_configuration`, `awaiting_secret`, `needs_check`, `failing` (with the error), `ready`,
`disabled`. Config key `decision.runtime.default`; secret `decision.runtime.secret.default.api_key`
(encrypted at rest like every `*.secret.*` key).

### 10.7 Not built yet

- `score` questions in the program language (the adapters support them).
- Several adjacent classify steps sharing one System One request.
- An alert when the decision model starts failing at runtime (today: trace, log warning when the breaker opens, and status).
- A decision-model row on the Connections screen.
- Choosing thresholds from history: replay recorded probabilities against what people
  later did with the mail, to suggest a `min_confidence` per classifier.

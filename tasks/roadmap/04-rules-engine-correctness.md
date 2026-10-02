# Domain 04 — Rules Engine Correctness

**Status:** Draft · **Priority:** P1 (config integrity) · **Parallel-safe with:** 01, 02, 06

The rules engine is the most mature pillar — rich conditions, broad effects, well tested. But
several declared features silently do nothing, which means the engine **lies to the operator**:
a rule can be authored, stored, and merged, yet have no effect. This domain closes those gaps so
that everything the schema allows actually happens (or fails loudly).

---

## Aggregated findings

| Severity | Finding | Evidence |
|----------|---------|----------|
| High | `notify`, `escalate`, `set_priority`, `set_response_policy` effects are **dead-letter** — defined in `RuleEffects`, merged, but **no downstream handler consumes them**. | `rules.py` (no consumer anywhere) |
| High | `custom` condition **always returns False** ("custom conditions are not implemented yet") — any rule using it silently never fires, no error surfaced. | `rules.py:647-649` |
| High | `dry_run` rule flag is stored and surfaced but **never enforced** — a `dry_run=True` rule fires effects like a live rule. | `rules.py:236` |
| significant | `body_char_budget`/`inline_image_limit` merge uses highest-priority-wins, not **min-clamp** — a low-priority permissive budget can override a tight high-priority (security-conscious) one. | `rules.py:494` |
| significant | `signature_policy` strip/compress is a **no-op** — `_apply_signature_policy` returns the full body regardless. | `unique_content.py:301-314` |
| significant | `fire_count` never increments — always reads `0`. | `rules.py:235` |
| low | `tool_argument_defaults`/`tool_context_overlays` merge is first-writer-wins per key with no conflict visibility. | `rules.py:513` |
| low | `previous_rule_fired` is intra-evaluation only (doesn't track across turns/persist prior-run matches) — confirm this matches the documented intent. | `rules.py:630` |
| doc | `rules.generate`/`rules.explain`/`rules.bulk_create` tools are documented but don't exist; ~8 implemented effects + several conditions are missing from `rules-engine.md`. | `docs/rules-engine.md` (fix in Domain 08) |

---

## Current state & maturity

**Maturity: Solid with truth gaps.** Conditions (text/glob/regex, numeric ranges, temporal,
state, exceptions) and most effects are implemented and applied at the right layer
(conversation_manager / tool_framework / agent_runtime / prompt_assembly). The work here is to
make the **remaining declared surface real or explicitly rejected**, and fix two merge bugs.

---

## Key files

- `src/automailic/rules.py` — conditions, effects, evaluation, merge
- `src/automailic/unique_content.py` — signature policy application
- `src/automailic/conversation_manager.py` — where most effects are consumed
- `src/automailic/agent_runtime.py` — `force_tool`, `route`, `assign_model`
- `src/automailic/events.py` — events for notify/escalate
- `src/automailic/persistence/` — `fire_count` write-back

---

## Tasks

### T04.1 — Implement (or explicitly reject) dead-letter effects
**Spec:** Give `notify`, `escalate`, `set_priority`, `set_response_policy` real downstream handlers:
- `notify`/`escalate` → emit dedicated events (and a delivery hook the UI/operator can consume).
- `set_priority` → persist a priority on the conversation that influences ordering/surfacing.
- `set_response_policy` → wire into prompt/runtime behavior (or, if out of scope now, **reject at
  rule-create time** with a clear "not yet supported" error rather than silently accepting).
**Motivation:** Operators author these expecting them to work; today they vanish.
**Key files:** `rules.py`, `conversation_manager.py`, `agent_runtime.py`, `events.py`.
**Success criteria:** Each effect either produces an observable result (event/state/behavior) or is
rejected at authoring time; no effect is silently accepted-and-ignored.
**Test plan:** `tests/test_rules_engine.py` — one test per effect asserting the observable outcome.
**Size:** M.

### T04.2 — `custom` condition: implement a safe predicate or reject loudly
**Spec:** Replace the always-False stub with either (a) a constrained, sandboxed predicate
evaluator (a small safe expression language over the rule context — no arbitrary Python), or (b) if
deferred, reject `custom` at rule-create/validate time with a clear error so it can never be
silently authored as a no-op.
**Motivation:** Silent never-match is the worst failure mode — looks configured, does nothing.
**Key files:** `rules.py:647-649`, rule validation in `setup_tools.py`/`rules.py`.
**Success criteria:** A `custom` rule either evaluates correctly against context or is rejected with
a descriptive error at authoring time. No silent False.
**Test plan:** `tests/test_rules_engine.py` — eval cases (if implemented) or rejection assertion.
**Size:** M (impl) / S (reject-only).

### T04.3 — Enforce `dry_run`
**Spec:** When a matched rule is `dry_run=True`, evaluate and **log/emit what it would do** but do
not apply its effects. Surface dry-run outcomes as events for operator inspection.
**Motivation:** `dry_run` is the safety mechanism for authoring new rules; it currently does nothing.
**Key files:** `rules.py`, `conversation_manager.py`, `agent_runtime.py`, `events.py`.
**Success criteria:** A `dry_run` rule produces a "would-apply" event but changes no state/behavior;
flipping it live applies the effects.
**Test plan:** `tests/test_rules_engine.py` — assert no effect application + presence of dry-run event.
**Size:** M.

### T04.4 — Min-clamp merge for budgets
**Spec:** Merge `body_char_budget` and `inline_image_limit` by **tightest-wins** (lowest value)
across all matched rules, independent of priority, per the TODO at `rules.py:494`.
**Motivation:** Security/cost-conscious tight limits must not be overridden by a permissive
lower-priority rule.
**Key files:** `rules.py:494` (`_merge_effects`).
**Success criteria:** Given matched rules with budgets {2000, 500}, the effective budget is 500
regardless of which rule has higher priority.
**Test plan:** `tests/test_rules_engine.py` — merge assertion.
**Size:** S.

### T04.5 — Implement signature policy strip/compress
**Spec:** Implement `_apply_signature_policy` for `strip` and `compress` (talon-style signature
detection), honoring the `signature_policy` effect when rendering body for the model.
**Motivation:** Declared effect is a no-op; matters for context-window budgeting on long threads.
**Key files:** `unique_content.py:301-314`.
**Success criteria:** `strip` removes detected signature blocks; `compress` collapses them; `keep`
is unchanged; covered by fixtures with real-world signatures.
**Test plan:** `tests/test_unique_content.py` — signature fixtures for strip/compress/keep.
**Size:** M.

### T04.6 — Increment & persist `fire_count`
**Spec:** Increment `RuleDefinition.fire_count` on each match and persist the write-back.
**Motivation:** Operator visibility into which rules actually fire; always-0 today.
**Key files:** `rules.py:235`, `conversation_manager.py`, `persistence/`.
**Success criteria:** `fire_count` reflects the number of times a rule matched across runs and survives restart.
**Test plan:** `tests/test_rules_engine.py` + persistence assertion.
**Size:** S.

### T04.7 — Surface merge conflicts for arg defaults/overlays
**Spec:** Keep first-writer-wins semantics for `tool_argument_defaults`/`tool_context_overlays` but
emit a debug/audit event when two matched rules set conflicting keys, so silent drops are visible.
**Motivation:** Conflicting rules currently drop keys invisibly.
**Key files:** `rules.py:513`.
**Success criteria:** Conflicting keys across matched rules produce an audit signal; behavior unchanged.
**Test plan:** `tests/test_rules_engine.py`.
**Size:** S.

---

## Cross-domain coordination

- **Domain 02 (Runtime):** `notify`/`escalate`/`dry_run` emit new event types; coordinate event
  schema additions so Domain 02's SSE stream and Domain 08's schema doc stay consistent.
- **Domain 06 (Attachments/rendering):** `signature_policy` (T04.5) operates on rendered body —
  align with `email_rendering.py` ownership in Domain 06 to avoid double-editing `unique_content.py`.
- **Domain 08 (Docs):** `rules-engine.md` is behind the implementation; update the effects/conditions
  tables and remove the non-existent `rules.generate`/`explain`/`bulk_create` tools after this lands.
- **Domain 10 (User Mgmt & Multi-Tenancy):** Domain 10 turns `RuleRecord.scope` (today a free-form
  dict) into real **plane + scope** semantics — *orchestration* vs *inbox* rules with capability
  ceilings (inbox rules can't do LLM work or alter the run; personal rules can't drive the org
  response), and the rules engine doubles as the per-message **router** (T10.7). Effects added here
  (notify/escalate/set_priority/set_response_policy, dry_run) must stay compatible with that scoping,
  and any new effect should declare which plane it belongs to so Domain 10 can gate it. Coordinate
  before changing `_merge_effects` or the effect schema.

---

## Swarm fan-out plan

Run as **one chat, two agents** (`rules.py` is the shared hot file — coordinate or sequence):
- **Agent A (effects & enforcement):** T04.1, T04.3, T04.6 — effect handlers + dry-run + fire_count.
- **Agent B (conditions & merge):** T04.2, T04.4, T04.7, and T04.5 (signature, in `unique_content.py`).

Both touch `rules.py`; prefer **worktree isolation**, integrate A then B (or run sequentially).
T04.5 is isolated in `unique_content.py` and can run fully independently/first.

**Verification:** `PYTHONPATH=src python -m pytest tests/test_rules_engine.py tests/test_unique_content.py`.

---

## Checklist

- [x] T04.1 Dead-letter effects (implement or reject) — notify/escalate emit `RULE_NOTIFY`/`RULE_ESCALATE` events; set_priority/set_response_policy persisted to conversation metadata.
- [x] T04.2 `custom` condition (implement or reject loudly) — safe declarative predicate evaluator (field/op/value + all/any/not), validated at authoring time; no silent-False path.
- [x] T04.3 Enforce `dry_run` — dry_run rules partitioned into `RuleEvaluationResult.dry_run_rules`, effects skipped, emit `RULE_DRY_RUN` event.
- [x] T04.4 Min-clamp budget merge — `body_char_budget`/`inline_image_limit` now tightest-wins regardless of priority.
- [x] T04.5 Signature strip/compress — talon-style heuristic detection in `unique_content.py`.
- [x] T04.6 `fire_count` increment + persist — `RulesEngine.increment_fire_count`, survives reload.
- [x] T04.7 Surface merge conflicts — `RuleEvaluationResult.merge_conflicts` records dropped arg-default/overlay keys; first-writer-wins unchanged.

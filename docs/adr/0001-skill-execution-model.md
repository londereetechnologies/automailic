# ADR 0001 — Skill execution model: skills stay prompt-only

**Status:** Accepted · **Date:** 2026-06-21 · **Task:** T03.K4 (Domain 03)
· **Supersedes:** the open `steps`-as-code question left by the skill importer
(`skill_import.py`, "no code execution" note)

## Context

A `SkillDefinition` (`setup_tools.py:171`) carries `instructions` (a markdown
prompt body), `triggers` (rule-style activation criteria), `activates` (tool-name
globs / MCP-server ids enabled while the skill is active), and an unused
`steps: list[dict] = []` field. Every skill imported today sets `steps=[]`
(`skill_import.py:299`), and `to_skill_definition_dict` documents this as
"not used in v1 per D2; no code execution." The product question this ADR closes:

> Should skills gain a first-class **execution** mechanism (a skill *is* runnable
> code / a bundled tool / an MCP server), or stay **prompt-only** (instructions +
> declarative tool activation)?

This matters because `steps` is a latent surface that implies executable skills,
and a "skill that runs code" collides with two load-bearing constraints:

1. **The scope boundary** (`scope-boundary-domain-tools` memory; `docs/registering-functionality.md`):
   automailic builds *email + automation-via-chat only*. Domain logic is
   **integrated, not reimplemented** — via MCP servers, imported tool manifests,
   the user's custom tools, or lightweight **generated** glue tools (US-QAF-13 /
   `custom_tools.py`). Skill-embedded code would be a third, parallel way to ship
   domain logic that lives *inside our store* rather than behind the tool gateway.
2. **The single tool gateway** (`docs/tooling-skills-mcp-architecture.md` §4.3–4.4,
   §6): every executable action flows through `ToolRegistry.invoke_tool`, which
   enforces approval, events, audit, and artifact capture. Code that ran from a
   skill's `steps` would bypass that gateway unless we rebuilt the entire gate
   around it — duplicating the sandboxing surface we are *hardening* in T03.S1–S3.

## Decision

**Skills stay prompt-only. We do not add a code-execution mechanism to skills.**
Concretely:

- A skill is **instructions + declarative activation**. Its behavioral payload is
  (a) the `instructions` prompt layer injected on activation (via the existing
  `assign_skill` → `SKILL_ACTIVATED` → `prompt_assembly` overlay path), and
  (b) the `activates` globs that unlock tools/MCP servers for subsequent turns.
- **`steps` is deprecated, not implemented.** It remains on the model only for
  backward-compatible deserialization of any persisted records; it is always `[]`
  on write, is ignored by the runtime, and should be removed in a future
  schema-cleanup once no stored skill carries a non-empty value.
- **Execution belongs to tools, never to skills.** When a skill needs to *do*
  something, it activates a tool that already lives behind the gateway:
  - a **built-in** tool (email read/act, artifact, search, …),
  - an **MCP server** tool (`source=MCP_SERVER`, sandboxed per T03.S1/S2),
  - a **generated custom tool** (`custom_tools.py`, declarative `template`/`constant`
    kinds only — the sanctioned "small glue" escape hatch).
- **Bundled `refs/` are context, not code.** A skill directory's resources become
  attachable context (`metadata["resources"]`), never an execution target.

So the answer to "do skills get an execution mechanism?" is: **they already have
one — tool activation — and that is the only one they get.** A skill orchestrates;
tools execute.

## Why this over the alternatives

| Option | Verdict | Reason |
|--------|---------|--------|
| **Prompt-only skills (chosen)** | ✅ | Keeps one audited execution path; honors the integrate-don't-reimplement boundary; zero new sandbox surface; already shipped and tested. |
| Skills *are* MCP servers | ❌ | An MCP server is already the unit of integration. Collapsing "skill" into "MCP server" loses the prompt-overlay + activation semantics that make skills cheap (one catalog line until loaded) and conflates orchestration with execution. A skill may *reference* an MCP server in `activates`; it should not *be* one. |
| `steps` as an executed DSL / code | ❌ | Re-introduces arbitrary code execution — the exact risk T03.S1–S3 are closing — and routes domain logic around the approval/audit gateway. Any capability expressible as `steps` is better expressed as a generated custom tool or an MCP server, which inherit the gate for free. |
| Skills bundle & run Python (à la Claude Code skills) | ❌ | Out of scope: that is a *coding-agent* capability; automailic is an email/automation product. The sandboxing, dependency, and supply-chain cost is disproportionate to the gap, which generated tools + MCP already cover. |

## Consequences

- **No implementation work ships from this ADR** beyond the decision itself (the
  spike's deliverable is the decision). `steps` stays `[]`; the importer and model
  are already aligned.
- **Follow-ups (tracked, not required by T03.K4):**
  - *Schema cleanup:* once no persisted skill carries a non-empty `steps`, drop the
    field from `SkillDefinition` and the importer mapping.
  - *Docs:* fold this decision into `docs/tooling-skills-mcp-architecture.md` §4.3
    (D2) as the resolved stance, and into `docs/registering-functionality.md` as
    "skills orchestrate; tools execute."
- **Guidance for spec authors:** if a proposed skill needs to *run* logic, the spec
  must name the tool that runs it (built-in, MCP, or generated). A skill spec that
  embeds behavior in prose-as-pseudocode is a smell — promote it to a tool.

## References

- `src/automailic/skill_import.py` (importer; `steps=[]`, "no code execution")
- `src/automailic/setup_tools.py:171` (`SkillDefinition`, the `steps` field)
- `src/automailic/custom_tools.py` (generated-tool escape hatch, US-QAF-13)
- `docs/tooling-skills-mcp-architecture.md` §4.3 (D1/D2/D3), §4.4 (MCP), §6 (security)
- `docs/registering-functionality.md` (integrate-don't-reimplement)
- ADR-adjacent hardening: T03.S1/S2/S3 (`mcp_sandbox.py`, `mcp_schema_guard.py`)

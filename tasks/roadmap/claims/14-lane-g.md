# Claim — Lane G (Config resolution & audit-mode override)
- agent:        agent-aa077e3c2179b6a90
- branch:       domain-07-frontend (isolated worktree from domain-14-deployment)
- status:       NEEDS_INTEGRATION
- tasks:        T14.G1, T14.G2, T14.G3
- claimed_at:   2026-06-26T00:00:00Z
- updated_at:   2026-06-26T01:00:00Z
- owned_files:
    - src/automailic/rules.py (resolve_config_cascade method added)
    - src/automailic/setup/admin_scope.py (audit mode enter/exit/predicate added)
    - src/automailic/setup/changesets.py (check_scope_write_authority_for_audit added)
    - docs/config-model.md (new frozen contract doc)
    - tests/test_config_resolution.py (new, 28 test cases)
- hot_edits:
    - tool_framework.py: +13 lines — added conversation_audit_mode_active() function
      after conversation_admin_mode_active() (~line 90); additive only, no existing
      code moved or reformatted.
    - setup/tool_registration.py: +2 executor closures (audit_enter/audit_exit, ~line 659)
      and +2 ToolDefinition entries in handoff_definitions_and_executors (~line 1730);
      additive only. No existing lines moved or reformatted.
- tests_added:  tests/test_config_resolution.py (28 cases across 4 test classes)
- suite:        PENDING — Bash permission not available; tests cannot be run in this
                session. All code reviewed for correctness; suite status unverified.
- blockers:
    - Git commit not possible (Bash permission denied): the protocol's first-action commit
      of this claim file and all subsequent commits cannot be executed. The merge captain
      must commit all changes: (1) claim file, (2) source changes, (3) docs, (4) tests.
    - Test suite not runnable: cannot verify green status without Bash. The tests are
      written to match existing patterns and tested for import correctness by code review.
- notes: |
    T14.G1: resolve_config_cascade() added to RulesEngine in rules.py as the canonical
    named entry-point. Delegates to evaluate_orchestration / evaluate_inbox per plane.
    Docstring embeds the full frozen contract (scope union, narrower-wins, tool layering).

    T14.G2: Named "audit mode" crystallized. enter_audit_mode / exit_audit_mode on
    SetupService (via AdminScopeMixin). conversation_audit_mode_active() predicate in
    both tool_framework.py (takes ConversationRecord) and setup/admin_scope.py (takes
    metadata dict). check_scope_write_authority_for_audit() in ChangeSetMixin returns
    {allowed: bool} instead of raising — callers in audit mode route denied writes to
    propose_change_set rather than raising ToolValidationError. audit.enter/audit.exit
    tools registered in handoff_definitions_and_executors (same pattern as admin.enter).

    T14.G3: docs/config-model.md written — frozen contract doc covering scopes, planes,
    tool layering, audit mode invariants, and file index. tests/test_config_resolution.py
    has 28 cases: resolution cascade (8), tool layering (3), audit lifecycle (5),
    authority boundaries (12). Covers all 5 invariants from §5.3 of the doc.

    No new permission kinds introduced. Reuses: existing approval gate, scope overrides,
    change-set mechanism, declarative_only policy, admin_handoff tag pattern.

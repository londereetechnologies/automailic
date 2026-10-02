"""One-time migration from priority-cascade rule rows to programs
(src/automailic/program/migrate.py): ``build_programs`` on plain row dicts and
``migrate_rule_rows`` against a SQLite persistence.
"""

from __future__ import annotations

import asyncio
from datetime import timedelta

from automailic.domain import Mailbox, RuleRecord, RuleScope, Tenant, User
from automailic.events import utc_now
from automailic.persistence import SQLitePersistenceDriver, ensure_async_persistence
from automailic.program import compile_program, parse_program
from automailic.program.migrate import (
    MIGRATION_FLAG_KEY,
    build_programs,
    migrate_rule_rows,
    translate_rule_row,
)
from automailic.rules import PROGRAM_ORG_KEY, RoutingAction, ToolPolicy

TENANT = "tenant_a"
MAILBOX_KEY = "program.mailbox.mb_1"

# The persisted shape of an old ClassifierSpec (config key ``classifier.spec.<id>``).
TRIAGE_SPEC = {
    "tool_id": "classifier_triage",
    "name": "triage",
    "classes": [
        {"tag": "junk", "description": "Unsolicited bulk mail."},
        {"tag": "rfq", "description": "A customer asking for a quote."},
    ],
    "multi_label": True,
}


def _row(rule_id: str, *, priority: int, scope: dict | None = None, **overrides) -> dict:
    row = {
        "id": rule_id,
        "tenant_id": TENANT,
        "name": rule_id.replace("_", " "),
        "priority": priority,
        "scope": scope or {"kind": "global", "ref": None},
        "conditions": {},
        "effects": {},
        "created_at": utc_now(),
    }
    row.update(overrides)
    return row


def _old_rows() -> list[dict]:
    """A representative priority cascade: org rules, a tool rule, and per-mailbox rules."""
    return [
        # Written in a deliberately scrambled order: the migration must sort by priority.
        _row(
            "quotes",
            priority=700,
            conditions={"tag": "rfq", "previous_rule_fired": "classify_inbound"},
            effects={"assign_skill": ["freight-quoting"], "require_approval": True},
        ),
        _row(
            "classify_inbound",
            priority=900,
            conditions={"folder": "Inbox"},
            effects={"run_classifiers": ["triage"]},
        ),
        _row(
            "ops_approval",
            priority=500,
            conditions={"tool_name": "email.send"},
            effects={"require_approval": True, "required_permission": "ops"},
        ),
        _row(
            "junk",
            priority=800,
            conditions={"tag": "junk"},
            effects={"route": {"action": "move_to_folder", "folder": "Junk"}, "stop": True},
        ),
        _row(
            "personal_fork",
            priority=100,
            effects={"start_user_orchestration": True, "set_label": ["forked"]},
        ),
        # A USER row outranks the MAILBOX row by priority, but MAILBOX rows come first.
        _row(
            "acme_watch",
            priority=950,
            scope={"kind": "user", "ref": "u1"},
            conditions={"sender_domain": "acme.com"},
            effects={"notify": [{"message": "Acme replied"}]},
        ),
        _row(
            "spammy",
            priority=50,
            scope={"kind": "mailbox", "ref": "mb_1"},
            conditions={"sender": "*@spammy.example"},
            effects={"route": {"action": "move_to_folder", "folder": "Junk"}, "stop": True},
        ),
        # A user without a mailbox has no program to migrate into.
        _row(
            "orphan",
            priority=10,
            scope={"kind": "user", "ref": "nobody"},
            effects={"set_label": ["orphan"]},
        ),
    ]


def _build() -> dict[str, str]:
    return build_programs(
        TENANT,
        _old_rows(),
        classifier_specs=[TRIAGE_SPEC],
        mailbox_of_user={"u1": "mb_1"},
        mailbox_labels={"mb_1": "u1@example.com"},
    )


# ---------------------------------------------------------------------------
# translate_rule_row
# ---------------------------------------------------------------------------


def test_tool_call_rule_becomes_a_policy_not_a_step() -> None:
    row = _row("ops_approval", priority=1, conditions={"tool_name": "email.send"},
               effects={"require_approval": True, "required_permission": "ops"})
    step, policy, notes = translate_rule_row(row, scope=RuleScope.global_(), classifier_specs=[])
    assert step is None
    assert policy == ToolPolicy(tool="email.send", approval="required", permission="ops")
    assert any("became a policy for 'email.send'" in note for note in notes)


def test_auto_approve_tool_rule_becomes_an_auto_policy() -> None:
    row = _row("trusted", priority=1, conditions={"tool_name": "crm.*"}, effects={"auto_approve_tools": ["crm.*"]})
    _, policy, _ = translate_rule_row(row, scope=RuleScope.global_(), classifier_specs=[])
    assert policy is not None
    assert policy.approval == "auto"
    assert policy.permission is None


def test_run_classifiers_is_inlined_from_the_persisted_spec() -> None:
    row = _row("classify_inbound", priority=1, effects={"run_classifiers": ["tri*"]})  # glob selects 'triage'
    step, policy, notes = translate_rule_row(row, scope=RuleScope.global_(), classifier_specs=[TRIAGE_SPEC])
    assert policy is None
    assert step is not None
    assert notes == []
    (spec,) = step.effects.classify
    assert spec.name == "triage"
    assert spec.classes == {"junk": "Unsolicited bulk mail.", "rfq": "A customer asking for a quote."}
    assert spec.multi_label is True


def test_previous_rule_fired_becomes_fired_and_dropped_keys_are_noted() -> None:
    row = _row(
        "quotes",
        priority=1,
        conditions={"tag": "rfq", "previous_rule_fired": "classify_inbound", "automation_mode": "automated"},
        effects={"assign_skill": ["quoting"], "skip_classifiers": ["x"], "start_user_orchestration": True},
    )
    step, _, notes = translate_rule_row(row, scope=RuleScope.global_(), classifier_specs=[])
    assert step is not None
    assert step.match.fired == "classify_inbound"
    assert step.match.tag == "rfq"
    assert step.effects.assign_skill == ["quoting"]
    assert "dropped condition 'automation_mode' (no longer supported)" in notes
    assert "dropped effect 'skip_classifiers' (no longer supported)" in notes
    assert "dropped effect 'start_user_orchestration' (no longer supported)" in notes


def test_untranslatable_row_yields_a_note_instead_of_raising() -> None:
    # No effects at all: a step needs at least one action.
    row = _row("empty", priority=1, conditions={"subject": "x"})
    step, policy, notes = translate_rule_row(row, scope=RuleScope.global_(), classifier_specs=[])
    assert step is None and policy is None
    assert any(note.startswith("could not translate 'empty'") for note in notes)


def test_run_classifiers_with_no_matching_spec_is_noted() -> None:
    row = _row("classify", priority=1, effects={"run_classifiers": ["missing"], "set_label": ["x"]})
    step, _, notes = translate_rule_row(row, scope=RuleScope.global_(), classifier_specs=[TRIAGE_SPEC])
    assert step is not None  # the label keeps the step alive
    assert step.effects.classify == []
    assert any("matched no persisted classifier" in note for note in notes)


# ---------------------------------------------------------------------------
# build_programs
# ---------------------------------------------------------------------------


def test_build_programs_emits_one_text_per_plane() -> None:
    texts = _build()
    assert set(texts) == {PROGRAM_ORG_KEY, MAILBOX_KEY}


def test_org_steps_follow_priority_descending_and_tool_rule_is_a_policy() -> None:
    org = parse_program(_build()[PROGRAM_ORG_KEY], tenant_id=TENANT, scope=RuleScope.global_())
    assert org.errors == []
    assert [step.name for step in org.program.steps] == ["classify inbound", "junk", "quotes", "personal fork"]
    assert org.program.policies == [ToolPolicy(tool="email.send", approval="required", permission="ops")]


def test_org_program_inlines_the_classifier_and_translates_fired() -> None:
    org = parse_program(_build()[PROGRAM_ORG_KEY], tenant_id=TENANT, scope=RuleScope.global_()).program
    classify = org.step("classify inbound")
    assert classify is not None
    assert classify.match.folder == "Inbox"
    assert [spec.name for spec in classify.effects.classify] == ["triage"]
    assert classify.effects.tags_declared() == ["junk", "rfq"]

    quotes = org.step("quotes")
    assert quotes is not None
    # The old rule id becomes the name its rule migrated under: names are step identity.
    assert quotes.match.fired == "classify inbound"
    assert quotes.effects.assign_skill == ["freight-quoting"]
    assert quotes.effects.require_approval is True

    junk = org.step("junk")
    assert junk is not None
    assert junk.effects.route is not None
    assert junk.effects.route.action is RoutingAction.MOVE_TO_FOLDER
    assert junk.effects.route.folder == "Junk"
    assert junk.effects.stop is True

    fork = org.step("personal fork")
    assert fork is not None
    assert fork.effects.set_label == ["forked"]  # the dropped effect did not kill the step


def test_mailbox_rows_precede_user_rows_regardless_of_priority() -> None:
    mailbox = parse_program(_build()[MAILBOX_KEY], tenant_id=TENANT, scope=RuleScope.mailbox("mb_1"))
    assert mailbox.errors == []
    assert [step.name for step in mailbox.program.steps] == ["spammy", "acme watch"]
    assert mailbox.program.title == "Mailbox program: u1@example.com"
    assert all(step.scope == RuleScope.mailbox("mb_1") for step in mailbox.program.steps)


def test_migrated_texts_parse_and_compile_clean() -> None:
    texts = _build()
    org = parse_program(texts[PROGRAM_ORG_KEY], tenant_id=TENANT, scope=RuleScope.global_())
    assert org.errors == []
    org_compiled = compile_program(org.program)
    assert org_compiled.errors == []

    org_tags = {tag: step.name for step in org.program.steps for tag in step.effects.tags_declared()}
    mailbox = parse_program(texts[MAILBOX_KEY], tenant_id=TENANT, scope=RuleScope.mailbox("mb_1"))
    assert mailbox.errors == []
    assert compile_program(mailbox.program, org_tags=org_tags).errors == []


def test_orphaned_user_rows_are_dropped() -> None:
    combined = "\n".join(_build().values())
    assert "orphan" not in combined


def test_untranslatable_rows_are_kept_as_comments_and_still_parse() -> None:
    rows = [
        _row("keep", priority=2, effects={"set_label": ["kept"]}),
        _row("broken", priority=1, conditions={"subject": "x"}),  # no effects
    ]
    texts = build_programs(TENANT, rows, classifier_specs=[], mailbox_of_user={})
    text = texts[PROGRAM_ORG_KEY]
    assert "<!-- step 'broken' was not migrated: could not translate 'broken'" in text
    parsed = parse_program(text, tenant_id=TENANT, scope=RuleScope.global_())
    assert parsed.errors == []
    assert [step.name for step in parsed.program.steps] == ["keep"]


def test_rows_with_equal_priority_keep_creation_order() -> None:
    first = utc_now()
    rows = [
        _row("later", priority=100, effects={"set_label": ["b"]}, created_at=first + timedelta(minutes=1)),
        _row("earlier", priority=100, effects={"set_label": ["a"]}, created_at=first),
    ]
    text = build_programs(TENANT, rows, classifier_specs=[], mailbox_of_user={})[PROGRAM_ORG_KEY]
    parsed = parse_program(text, tenant_id=TENANT, scope=RuleScope.global_())
    assert [step.name for step in parsed.program.steps] == ["earlier", "later"]


# ---------------------------------------------------------------------------
# migrate_rule_rows against SQLite
# ---------------------------------------------------------------------------


def _persistence(tmp_path, *, with_rules: bool = True):
    driver = SQLitePersistenceDriver(tmp_path / "migrate.db")
    driver.upsert_tenant(Tenant(id=TENANT, name="Tenant A"))
    driver.upsert_user(User(id="u1", tenant_id=TENANT, email="u1@example.com"))
    driver.upsert_user(User(id="__system__", tenant_id=TENANT, email="system@local"))
    driver.upsert_mailbox(Mailbox(id="mb_1", tenant_id=TENANT, user_id="u1", provider="imap", address="u1@example.com"))
    # The hidden system mailbox must never receive a program.
    driver.upsert_mailbox(
        Mailbox(id="__system__", tenant_id=TENANT, user_id="__system__", provider="system", address="system@local")
    )
    driver.set_config(TENANT, "classifier.spec.triage", TRIAGE_SPEC)
    if with_rules:
        driver.upsert_rule(
            RuleRecord(
                id="classify_inbound", tenant_id=TENANT, name="classify inbound", priority=900,
                conditions={"folder": "Inbox"}, effects={"run_classifiers": ["triage"]},
            )
        )
        driver.upsert_rule(
            RuleRecord(
                id="junk", tenant_id=TENANT, name="junk", priority=800,
                conditions={"tag": "junk"},
                effects={"route": {"action": "move_to_folder", "folder": "Junk"}, "stop": True},
            )
        )
        driver.upsert_rule(
            RuleRecord(
                id="acme_watch", tenant_id=TENANT, name="acme watch", priority=10,
                scope=RuleScope.user("u1"),
                conditions={"sender_domain": "acme.com"}, effects={"notify": [{"message": "Acme replied"}]},
            )
        )
    return ensure_async_persistence(driver)


def test_migrate_rule_rows_writes_programs_and_sets_the_flag(tmp_path) -> None:
    persistence = _persistence(tmp_path)
    written = asyncio.run(migrate_rule_rows(persistence, TENANT))
    assert set(written) == {PROGRAM_ORG_KEY, MAILBOX_KEY}

    org_text = asyncio.run(persistence.get_config(TENANT, PROGRAM_ORG_KEY))
    assert org_text == written[PROGRAM_ORG_KEY]
    org = parse_program(org_text, tenant_id=TENANT, scope=RuleScope.global_())
    assert [step.name for step in org.program.steps] == ["classify inbound", "junk"]
    assert org.program.step("classify inbound").effects.tags_declared() == ["junk", "rfq"]

    mailbox_text = asyncio.run(persistence.get_config(TENANT, MAILBOX_KEY))
    mailbox = parse_program(mailbox_text, tenant_id=TENANT, scope=RuleScope.mailbox("mb_1"))
    assert [step.name for step in mailbox.program.steps] == ["acme watch"]
    assert mailbox.program.title == "Mailbox program: u1@example.com"

    assert asyncio.run(persistence.get_config(TENANT, "program.mailbox.__system__")) is None
    flag = asyncio.run(persistence.get_config(TENANT, MIGRATION_FLAG_KEY))
    assert flag == {"rules": 3, "programs": sorted([PROGRAM_ORG_KEY, MAILBOX_KEY])}


def test_migrate_rule_rows_is_idempotent(tmp_path) -> None:
    persistence = _persistence(tmp_path)
    first = asyncio.run(migrate_rule_rows(persistence, TENANT))
    assert first
    # A second run is a no-op even if the programs were edited in between.
    asyncio.run(persistence.set_config(TENANT, PROGRAM_ORG_KEY, "# edited by hand\n"))
    second = asyncio.run(migrate_rule_rows(persistence, TENANT))
    assert second == {}
    assert asyncio.run(persistence.get_config(TENANT, PROGRAM_ORG_KEY)) == "# edited by hand\n"


def test_migrate_rule_rows_never_overwrites_an_existing_program(tmp_path) -> None:
    persistence = _persistence(tmp_path)
    asyncio.run(persistence.set_config(TENANT, PROGRAM_ORG_KEY, "# already here\n"))
    written = asyncio.run(migrate_rule_rows(persistence, TENANT))
    # The org program is left alone; the mailbox program (which did not exist) is written.
    assert set(written) == {MAILBOX_KEY}
    assert asyncio.run(persistence.get_config(TENANT, PROGRAM_ORG_KEY)) == "# already here\n"
    flag = asyncio.run(persistence.get_config(TENANT, MIGRATION_FLAG_KEY))
    assert flag["programs"] == [MAILBOX_KEY]


def test_migrate_rule_rows_with_no_rules_only_sets_the_flag(tmp_path) -> None:
    persistence = _persistence(tmp_path, with_rules=False)
    assert asyncio.run(migrate_rule_rows(persistence, TENANT)) == {}
    assert asyncio.run(persistence.get_config(TENANT, PROGRAM_ORG_KEY)) is None
    assert asyncio.run(persistence.get_config(TENANT, MIGRATION_FLAG_KEY)) == {"rules": 0, "programs": []}

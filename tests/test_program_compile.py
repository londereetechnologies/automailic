"""The program compiler (src/automailic/program/compile.py).

``compile_program`` refuses a program whose references cannot be reached (a tag read above
the classify step that declares it, ``fired`` naming a step below, org-only actions in a
mailbox program, shadowed org tags, unknown folders/tools) and warns about steps that can
never run or classifiers nobody reads.
"""

from __future__ import annotations

from automailic.domain import RuleScope
from automailic.program import compile_program, parse_program

TENANT = "tenant_a"
ORG = RuleScope.global_()
MAILBOX = RuleScope.mailbox("mailbox_a")


def _program(text: str, scope: RuleScope = ORG):
    parsed = parse_program(text, tenant_id=TENANT, scope=scope)
    assert parsed.errors == [], parsed.errors
    return parsed.program


CLASSIFY_STEP = """## classify inbound
```yaml
do:
  - classify:
      name: triage
      classes:
        junk: "Bulk mail."
        newsletter: "Subscribed periodic mail."
```
"""

CORRECT_PROGRAM = (
    """## blocked senders
```yaml
when: { sender: ["*@spammy.example"] }
do: [move: Junk, stop]
```

"""
    + CLASSIFY_STEP
    + """
## junk
```yaml
when: { tag: junk }
do: [move: Junk, stop]
```

## newsletters
```yaml
when: { tag: newsletter }
unless: [{ missing_tag: junk, sender_domain: acme.com }]
do:
  - move: Newsletters
  - run: { tool: email.label, args: { add: [newsletter] } }
```

## after newsletter
```yaml
when: { fired: newsletters }
do:
  - notify: { message: "A newsletter was filed" }
```
"""
)


# ---------------------------------------------------------------------------
# Errors
# ---------------------------------------------------------------------------


def test_tag_read_above_its_classifier_names_both_steps_and_the_line() -> None:
    text = (
        """## junk
```yaml
when: { tag: junk }
do: [move: Junk]
```

"""
        + CLASSIFY_STEP
    )
    program = _program(text)
    result = compile_program(program)
    assert not result.ok
    assert len(result.errors) == 1
    error = result.errors[0]
    assert error.startswith("line 1: ")
    assert "'junk' reads tag 'junk' before any step declares it" in error
    assert "'classify inbound' (line 7) declares 'junk'" in error
    assert "move 'junk' below it" in error


def test_undeclared_tag_gets_a_did_you_mean_hint_when_close() -> None:
    text = (
        CLASSIFY_STEP
        + """
## typo
```yaml
when: { tag: newsleter }
do: [move: Newsletters]
```
"""
    )
    result = compile_program(_program(text))
    assert len(result.errors) == 1
    assert "'typo' reads tag 'newsleter', which no classify step above it declares." in result.errors[0]
    assert "Did you mean 'newsletter'?" in result.errors[0]


def test_undeclared_tag_without_a_close_match_has_no_hint() -> None:
    text = """## lonely
```yaml
when: { tag: invoice }
do: [move: Invoices]
```
"""
    result = compile_program(_program(text))
    assert len(result.errors) == 1
    assert "reads tag 'invoice', which no classify step above it declares." in result.errors[0]
    assert "Did you mean" not in result.errors[0]


def test_tag_read_in_unless_is_checked_too() -> None:
    text = """## guarded
```yaml
unless: [{ tag: junk }]
do: [notify: { message: "hi" }]
```
"""
    result = compile_program(_program(text))
    assert len(result.errors) == 1
    assert "'guarded' reads tag 'junk'" in result.errors[0]


def test_glob_and_regex_tags_are_not_checked() -> None:
    text = """## wildcard
```yaml
when: { tag: "org/*" }
do: [notify: { message: "hi" }]
```
"""
    assert compile_program(_program(text)).ok


def test_fired_naming_a_step_below_is_an_error() -> None:
    text = """## first
```yaml
when: { fired: second }
do: [notify: { message: "x" }]
```

## second
```yaml
do: [notify: { message: "y" }]
```
"""
    result = compile_program(_program(text))
    assert len(result.errors) == 1
    assert result.errors[0].startswith("line 1: ")
    assert "'first' requires 'second' to have run, but 'second' is at or below it" in result.errors[0]


def test_fired_naming_itself_is_an_error() -> None:
    text = """## loop
```yaml
when: { fired: loop }
do: [notify: { message: "x" }]
```
"""
    result = compile_program(_program(text))
    assert len(result.errors) == 1
    assert "is at or below it" in result.errors[0]


def test_fired_naming_a_missing_step_is_an_error() -> None:
    text = """## orphan
```yaml
when: { fired: ghost }
do: [notify: { message: "x" }]
```
"""
    result = compile_program(_program(text))
    assert len(result.errors) == 1
    assert "'orphan' requires step 'ghost' to have run, which does not exist." in result.errors[0]


def test_fired_may_name_a_step_above_by_id_or_name() -> None:
    text = """## Sender check
```yaml
when: { sender_domain: acme.com }
do: [label: acme]
```

## by name
```yaml
when: { fired: "Sender check" }
do: [notify: { message: "x" }]
```

## by id
```yaml
when: { fired: sender-check }
do: [notify: { message: "y" }]
```
"""
    assert compile_program(_program(text)).ok


def test_mailbox_program_may_not_contain() -> None:
    text = """## freeze
```yaml
when: { sender: "evil@example.com" }
do: [contain]
```
"""
    result = compile_program(_program(text, MAILBOX))
    assert len(result.errors) == 1
    assert "'freeze' uses 'contain', which only the organization program may use." in result.errors[0]
    # The same program is fine at org scope.
    assert compile_program(_program(text, ORG)).ok


def test_mailbox_program_may_not_start_global_orchestration() -> None:
    text = """## promote
```yaml
do: [set: { start_global_orchestration: true }]
```
"""
    result = compile_program(_program(text, MAILBOX))
    assert any("'start_global_orchestration', which only the organization program" in e for e in result.errors)


def test_mailbox_program_may_not_redeclare_an_org_tag() -> None:
    result = compile_program(_program(CLASSIFY_STEP, MAILBOX), org_tags={"junk": "org triage"})
    assert len(result.errors) == 1
    assert (
        "'classify inbound' declares tag 'junk', which the organization program already declares (in 'org triage')"
        in result.errors[0]
    )
    # Without org_tags the same mailbox program compiles (with an unused-classifier warning).
    assert compile_program(_program(CLASSIFY_STEP, MAILBOX)).ok


def test_org_tags_are_readable_by_a_mailbox_program() -> None:
    text = """## junk
```yaml
when: { tag: junk }
do: [move: Junk, stop]
```

## depends on org step
```yaml
when: { fired: org-classify }
do: [label: seen]
```
"""
    program = _program(text, MAILBOX)
    assert not compile_program(program).ok  # undeclared without the org facts
    result = compile_program(program, org_tags={"junk": "org triage"}, org_step_refs={"org-classify", "org classify"})
    assert result.ok, result.errors
    assert result.warnings == []


def test_unknown_folder_is_an_error_when_known_folders_given() -> None:
    text = """## file it
```yaml
do: [move: Newsleters]
```
"""
    program = _program(text)
    assert compile_program(program).ok  # no folder list => no check
    result = compile_program(program, known_folders=["INBOX", "Newsletters", "Archive"])
    assert len(result.errors) == 1
    assert "'file it' moves to folder 'Newsleters', which no connected mailbox has" in result.errors[0]
    assert "Did you mean 'Newsletters'?" in result.errors[0]
    # Folder matching is case-insensitive.
    assert compile_program(program, known_folders=["newsleters"]).ok


def test_a_nested_folder_named_by_its_own_name_points_at_its_path() -> None:
    """Folders inside the Inbox are listed by path; `move: IP` must say which path it means
    (seen live: the agent told the user the Inbox's subfolders didn't exist)."""
    text = """## file it
```yaml
do: [move: IP]
```
"""
    program = _program(text)
    result = compile_program(program, known_folders=["Inbox", "Inbox/IP", "Inbox/Grants", "Archive"])
    assert len(result.errors) == 1
    assert "Did you mean 'Inbox/IP'?" in result.errors[0]
    assert compile_program(_program(text.replace("move: IP", "move: Inbox/IP")), known_folders=["Inbox/IP"]).ok
    ambiguous = compile_program(program, known_folders=["Inbox/IP", "Archive/IP"])
    assert "Name it by its path: 'Inbox/IP' or 'Archive/IP'." in ambiguous.errors[0]


def test_unregistered_tool_is_an_error_when_known_tools_given() -> None:
    text = """## look up
```yaml
do: [run: { tool: crm.lookp }]
```
"""
    program = _program(text)
    assert compile_program(program).ok  # no tool list => no check
    result = compile_program(program, known_tools={"crm.lookup": object(), "email.send": object()})
    assert len(result.errors) == 1
    assert "'look up' runs tool 'crm.lookp', which is not registered." in result.errors[0]
    assert "Did you mean 'crm.lookup'?" in result.errors[0]
    assert compile_program(program, known_tools={"crm.lookp": object()}).ok


def test_every_error_is_reported_not_just_the_first() -> None:
    text = """## a
```yaml
when: { tag: junk, fired: z }
do: [contain]
```
"""
    result = compile_program(_program(text, MAILBOX))
    kinds = ["reads tag 'junk'", "requires step 'z'", "uses 'contain'"]
    assert all(any(kind in error for error in result.errors) for kind in kinds), result.errors


# ---------------------------------------------------------------------------
# Warnings
# ---------------------------------------------------------------------------


def test_step_after_an_unconditional_stop_warns() -> None:
    text = """## halt everything
```yaml
do: [stop]
```

## never
```yaml
when: { sender_domain: acme.com }
do: [label: acme]
```

## also never
```yaml
do: [label: x]
```
"""
    result = compile_program(_program(text))
    assert result.ok
    assert len(result.warnings) == 2
    assert result.warnings[0].startswith("line 6: ")
    assert "'never' can never run: 'halt everything' above it matches every message and stops." in result.warnings[0]
    assert "'also never' can never run" in result.warnings[1]


def test_conditional_or_dry_run_stop_does_not_shadow_later_steps() -> None:
    conditional = """## halt some
```yaml
when: { sender_domain: acme.com }
do: [stop]
```

## later
```yaml
do: [label: x]
```
"""
    assert compile_program(_program(conditional)).warnings == []
    dry = """## halt (dry)
```yaml
dry_run: true
do: [stop]
```

## later
```yaml
do: [label: x]
```
"""
    assert compile_program(_program(dry)).warnings == []


def test_classifier_whose_tags_nothing_reads_warns() -> None:
    result = compile_program(_program(CLASSIFY_STEP))
    assert result.ok
    assert len(result.warnings) == 1
    assert "'classify inbound' classifies into junk, newsletter, but no step reads any of those tags" in (
        result.warnings[0]
    )


def test_classifier_with_one_tag_read_does_not_warn() -> None:
    text = (
        CLASSIFY_STEP
        + """
## junk
```yaml
when: { tag: junk }
do: [move: Junk]
```
"""
    )
    result = compile_program(_program(text))
    assert result.ok
    assert result.warnings == []


def test_redeclaring_a_tag_within_one_program_warns() -> None:
    text = (
        CLASSIFY_STEP
        + """
## classify again
```yaml
do:
  - classify: { name: second, classes: { junk: "again" } }
```

## junk
```yaml
when: { tag: junk }
do: [move: Junk]
```
"""
    )
    result = compile_program(_program(text))
    assert result.ok
    assert any("'classify again' declares tag 'junk' again (first declared by 'classify inbound')" in w for w in result.warnings)


# ---------------------------------------------------------------------------
# A correct program
# ---------------------------------------------------------------------------


def test_correct_program_compiles_clean() -> None:
    program = _program(CORRECT_PROGRAM)
    result = compile_program(
        program,
        known_folders=["INBOX", "Junk", "Newsletters"],
        known_tools={"email.label": object()},
    )
    assert result.ok, result.errors
    assert result.warnings == []


def test_correct_program_compiles_clean_at_mailbox_scope_too() -> None:
    assert compile_program(_program(CORRECT_PROGRAM, MAILBOX)).ok

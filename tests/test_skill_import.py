"""Tests for automailic.skill_import — SKILL.md parser/normalizer."""

from __future__ import annotations

import re
import textwrap

import pytest

from automailic.skill_import import (
    ParsedSkill,
    SkillImportError,
    import_skill_dir,
    parse_skill_md,
    synthesize_triggers_as_rules,
    to_skill_definition_dict,
)


# ---------------------------------------------------------------------------
# Helpers / fixtures
# ---------------------------------------------------------------------------

MINIMAL_SKILL_MD = textwrap.dedent(
    """\
    ---
    name: Invoice Handler
    description: Handles inbound invoice emails.
    ---
    When an invoice arrives, acknowledge receipt and extract the total.
    """
)

FULL_SKILL_MD = textwrap.dedent(
    """\
    ---
    name: Invoice Handler
    description: Handles inbound invoice emails.
    activates:
      - email.read
      - email.reply
      - mcp:quickbooks
    triggers:
      - subject ~ invoice
      - subject: payment
        thread_length: 1
    ---
    When an invoice arrives, acknowledge receipt and extract the total amount.
    Forward to the finance team if the amount exceeds $10,000.
    """
)


# ---------------------------------------------------------------------------
# parse_skill_md — happy path
# ---------------------------------------------------------------------------


class TestParseSkillMdHappyPath:
    def test_minimal_returns_parsed_skill(self) -> None:
        parsed = parse_skill_md(MINIMAL_SKILL_MD)
        assert isinstance(parsed, ParsedSkill)
        assert parsed.name == "Invoice Handler"
        assert parsed.description == "Handles inbound invoice emails."
        assert "acknowledge receipt" in parsed.instructions
        assert parsed.activates == []
        assert parsed.triggers == []
        assert parsed.resources == []
        assert parsed.source_path is None

    def test_full_parses_activates_and_triggers(self) -> None:
        parsed = parse_skill_md(FULL_SKILL_MD)
        assert parsed.activates == ["email.read", "email.reply", "mcp:quickbooks"]
        assert parsed.triggers == [
            "subject ~ invoice",
            {"subject": "payment", "thread_length": 1},
        ]

    def test_source_path_stored(self) -> None:
        parsed = parse_skill_md(MINIMAL_SKILL_MD, source_path="/some/dir/SKILL.md")
        assert parsed.source_path == "/some/dir/SKILL.md"

    def test_body_with_leading_trailing_whitespace_stripped(self) -> None:
        text = "---\nname: Foo\ndescription: Bar.\n---\n\n  Do something.\n\n"
        parsed = parse_skill_md(text)
        assert parsed.instructions == "Do something."

    def test_instructions_multiline(self) -> None:
        text = "---\nname: X\ndescription: Y.\n---\nLine one.\nLine two.\nLine three.\n"
        parsed = parse_skill_md(text)
        assert parsed.instructions == "Line one.\nLine two.\nLine three."

    def test_bare_string_activates_coerced_to_list(self) -> None:
        text = textwrap.dedent(
            """\
            ---
            name: Foo
            description: Bar.
            activates: email.reply
            ---
            Do the thing.
            """
        )
        parsed = parse_skill_md(text)
        assert parsed.activates == ["email.reply"]

    def test_bare_string_triggers_coerced_to_list(self) -> None:
        text = textwrap.dedent(
            """\
            ---
            name: Foo
            description: Bar.
            triggers: "subject ~ invoice"
            ---
            Do the thing.
            """
        )
        parsed = parse_skill_md(text)
        assert parsed.triggers == ["subject ~ invoice"]

    def test_bom_stripped(self) -> None:
        # Some editors write a UTF-8 BOM at the start.
        text = "﻿" + MINIMAL_SKILL_MD
        parsed = parse_skill_md(text)
        assert parsed.name == "Invoice Handler"


# ---------------------------------------------------------------------------
# parse_skill_md — error cases
# ---------------------------------------------------------------------------


class TestParseSkillMdErrors:
    def test_missing_opening_delimiter(self) -> None:
        with pytest.raises(SkillImportError, match="must begin with a YAML frontmatter"):
            parse_skill_md("name: Foo\ndescription: Bar.\n\nInstructions here.")

    def test_unclosed_frontmatter(self) -> None:
        with pytest.raises(SkillImportError, match="not closed"):
            parse_skill_md("---\nname: Foo\ndescription: Bar.\n\nInstructions here.")

    def test_invalid_yaml(self) -> None:
        bad_yaml = "---\nname: [unclosed\ndescription: Bar.\n---\nBody.\n"
        with pytest.raises(SkillImportError, match="invalid YAML"):
            parse_skill_md(bad_yaml)

    def test_frontmatter_not_a_mapping(self) -> None:
        with pytest.raises(SkillImportError, match="must be a YAML mapping"):
            parse_skill_md("---\n- item1\n- item2\n---\nBody.\n")

    def test_missing_name(self) -> None:
        text = "---\ndescription: Bar.\n---\nBody here.\n"
        with pytest.raises(SkillImportError, match="missing required field.*name"):
            parse_skill_md(text)

    def test_missing_description(self) -> None:
        text = "---\nname: Foo\n---\nBody here.\n"
        with pytest.raises(SkillImportError, match="missing required field.*description"):
            parse_skill_md(text)

    def test_empty_body(self) -> None:
        text = "---\nname: Foo\ndescription: Bar.\n---\n"
        with pytest.raises(SkillImportError, match="body.*must not be empty"):
            parse_skill_md(text)

    def test_whitespace_only_body(self) -> None:
        text = "---\nname: Foo\ndescription: Bar.\n---\n   \n   \n"
        with pytest.raises(SkillImportError, match="body.*must not be empty"):
            parse_skill_md(text)

    def test_activates_wrong_type(self) -> None:
        text = textwrap.dedent(
            """\
            ---
            name: Foo
            description: Bar.
            activates:
              - 42
            ---
            Do the thing.
            """
        )
        with pytest.raises(SkillImportError, match="'activates'.*must be a string"):
            parse_skill_md(text)

    def test_activates_non_list_non_string(self) -> None:
        # A mapping is neither a string nor a list.
        text = "---\nname: Foo\ndescription: Bar.\nactivates:\n  key: val\n---\nBody.\n"
        with pytest.raises(SkillImportError, match="'activates'"):
            parse_skill_md(text)

    def test_triggers_wrong_element_type(self) -> None:
        text = textwrap.dedent(
            """\
            ---
            name: Foo
            description: Bar.
            triggers:
              - 99
            ---
            Do the thing.
            """
        )
        with pytest.raises(SkillImportError, match="'triggers'.*string or dict"):
            parse_skill_md(text)

    def test_empty_name_raises(self) -> None:
        text = "---\nname: ''\ndescription: Bar.\n---\nBody.\n"
        with pytest.raises(SkillImportError, match="missing required field.*name"):
            parse_skill_md(text)


# ---------------------------------------------------------------------------
# import_skill_dir
# ---------------------------------------------------------------------------


class TestImportSkillDir:
    def test_reads_skill_md(self, tmp_path) -> None:
        skill_md = tmp_path / "SKILL.md"
        skill_md.write_text(MINIMAL_SKILL_MD, encoding="utf-8")
        parsed = import_skill_dir(tmp_path)
        assert parsed.name == "Invoice Handler"
        assert parsed.source_path == str(skill_md)
        assert parsed.resources == []

    def test_missing_skill_md_raises(self, tmp_path) -> None:
        with pytest.raises(SkillImportError, match="SKILL.md not found"):
            import_skill_dir(tmp_path)

    def test_collects_refs(self, tmp_path) -> None:
        (tmp_path / "SKILL.md").write_text(MINIMAL_SKILL_MD, encoding="utf-8")
        refs = tmp_path / "refs"
        refs.mkdir()
        (refs / "example.md").write_text("# Example", encoding="utf-8")
        (refs / "context.txt").write_text("Some context.", encoding="utf-8")
        parsed = import_skill_dir(tmp_path)
        assert sorted(parsed.resources) == ["refs/context.txt", "refs/example.md"]

    def test_refs_nested(self, tmp_path) -> None:
        (tmp_path / "SKILL.md").write_text(MINIMAL_SKILL_MD, encoding="utf-8")
        refs = tmp_path / "refs"
        (refs / "sub").mkdir(parents=True)
        (refs / "top.md").write_text("Top.", encoding="utf-8")
        (refs / "sub" / "deep.md").write_text("Deep.", encoding="utf-8")
        parsed = import_skill_dir(tmp_path)
        assert "refs/top.md" in parsed.resources
        assert "refs/sub/deep.md" in parsed.resources

    def test_no_refs_dir(self, tmp_path) -> None:
        (tmp_path / "SKILL.md").write_text(MINIMAL_SKILL_MD, encoding="utf-8")
        parsed = import_skill_dir(tmp_path)
        assert parsed.resources == []

    def test_accepts_string_path(self, tmp_path) -> None:
        (tmp_path / "SKILL.md").write_text(MINIMAL_SKILL_MD, encoding="utf-8")
        parsed = import_skill_dir(str(tmp_path))
        assert parsed.name == "Invoice Handler"

    def test_propagates_parse_error(self, tmp_path) -> None:
        (tmp_path / "SKILL.md").write_text("not frontmatter", encoding="utf-8")
        with pytest.raises(SkillImportError):
            import_skill_dir(tmp_path)


# ---------------------------------------------------------------------------
# to_skill_definition_dict
# ---------------------------------------------------------------------------


class TestToSkillDefinitionDict:
    def _minimal_parsed(self) -> ParsedSkill:
        return parse_skill_md(MINIMAL_SKILL_MD)

    def test_required_keys_present(self) -> None:
        d = to_skill_definition_dict(self._minimal_parsed(), tenant_id="t1")
        for key in ("id", "tenant_id", "name", "description", "instructions", "triggers", "steps", "enabled", "metadata"):
            assert key in d, f"missing key: {key}"

    def test_tenant_id_set(self) -> None:
        d = to_skill_definition_dict(self._minimal_parsed(), tenant_id="acme")
        assert d["tenant_id"] == "acme"

    def test_id_slugified_from_name(self) -> None:
        d = to_skill_definition_dict(self._minimal_parsed(), tenant_id="t1")
        assert d["id"] == "invoice_handler"

    def test_explicit_skill_id(self) -> None:
        d = to_skill_definition_dict(self._minimal_parsed(), tenant_id="t1", skill_id="my_custom_id")
        assert d["id"] == "my_custom_id"

    def test_enabled_true_by_default(self) -> None:
        d = to_skill_definition_dict(self._minimal_parsed(), tenant_id="t1")
        assert d["enabled"] is True

    def test_steps_empty(self) -> None:
        d = to_skill_definition_dict(self._minimal_parsed(), tenant_id="t1")
        assert d["steps"] == []

    def test_instructions_preserved(self) -> None:
        d = to_skill_definition_dict(self._minimal_parsed(), tenant_id="t1")
        assert "acknowledge receipt" in d["instructions"]

    def test_activates_in_metadata(self) -> None:
        parsed = parse_skill_md(FULL_SKILL_MD)
        d = to_skill_definition_dict(parsed, tenant_id="t1")
        assert d["metadata"]["activates"] == ["email.read", "email.reply", "mcp:quickbooks"]

    def test_activates_absent_when_empty(self) -> None:
        d = to_skill_definition_dict(self._minimal_parsed(), tenant_id="t1")
        assert "activates" not in d["metadata"]

    def test_source_provenance_in_metadata(self) -> None:
        parsed = parse_skill_md(MINIMAL_SKILL_MD, source_path="/skills/invoice/SKILL.md")
        d = to_skill_definition_dict(parsed, tenant_id="t1")
        assert d["metadata"]["imported_from"] == "/skills/invoice/SKILL.md"

    def test_resources_in_metadata_when_present(self, tmp_path) -> None:
        (tmp_path / "SKILL.md").write_text(MINIMAL_SKILL_MD, encoding="utf-8")
        refs = tmp_path / "refs"
        refs.mkdir()
        (refs / "ctx.md").write_text("Context.", encoding="utf-8")
        parsed = import_skill_dir(tmp_path)
        d = to_skill_definition_dict(parsed, tenant_id="t1")
        assert d["metadata"]["resources"] == ["refs/ctx.md"]

    def test_triggers_mapped(self) -> None:
        parsed = parse_skill_md(FULL_SKILL_MD)
        d = to_skill_definition_dict(parsed, tenant_id="t1")
        assert "subject ~ invoice" in d["triggers"]

    def test_result_is_valid_skill_definition_input(self) -> None:
        """Dict produced must pass SkillDefinition.model_validate without errors."""
        from datetime import datetime, timezone

        from automailic.setup_tools import SkillDefinition

        parsed = parse_skill_md(FULL_SKILL_MD)
        d = to_skill_definition_dict(parsed, tenant_id="t1")
        # SkillDefinition requires created_at / updated_at (defaulted by the model).
        skill = SkillDefinition.model_validate(d)
        assert skill.name == "Invoice Handler"
        assert skill.tenant_id == "t1"
        assert skill.instructions != ""

    def test_slug_special_chars(self) -> None:
        text = "---\nname: 'Handle: Invoices & Payments!'\ndescription: Desc.\n---\nBody.\n"
        parsed = parse_skill_md(text)
        d = to_skill_definition_dict(parsed, tenant_id="t1")
        # Should produce a clean slug (no colons, ampersands, or exclamation marks).
        assert re.match(r"^[a-z0-9_]+$", d["id"]), f"Bad slug: {d['id']!r}"


# ---------------------------------------------------------------------------
# T03.K1 — synthesize_triggers_as_rules
# ---------------------------------------------------------------------------


class TestSynthesizeTriggersAsRules:
    def test_no_triggers_yields_no_rules(self) -> None:
        parsed = parse_skill_md(MINIMAL_SKILL_MD)
        assert synthesize_triggers_as_rules(parsed, tenant_id="t1") == []

    def test_full_skill_produces_one_rule_per_trigger(self) -> None:
        parsed = parse_skill_md(FULL_SKILL_MD)
        rules = synthesize_triggers_as_rules(parsed, tenant_id="t1")
        assert len(rules) == len(parsed.triggers) == 2
        # Every rule activates the skill and is owned by the tenant.
        skill_id = rules[0]["effects"]["assign_skill"][0]
        for rule in rules:
            assert rule["tenant_id"] == "t1"
            assert rule["effects"] == {"assign_skill": [skill_id]}
            assert skill_id in rule["tags"]
        # Multiple triggers get distinct, suffixed ids.
        assert len({r["id"] for r in rules}) == 2

    def test_field_tilde_trigger_becomes_match_field(self) -> None:
        parsed = parse_skill_md(FULL_SKILL_MD)
        rules = synthesize_triggers_as_rules(parsed, tenant_id="t1")
        # "subject ~ invoice" → {"subject": "invoice"}
        assert rules[0]["match"] == {"subject": "invoice"}
        # The dict trigger is passed through verbatim.
        assert rules[1]["match"] == {"subject": "payment", "thread_length": 1}

    def test_bare_string_trigger_is_subject_match(self) -> None:
        parsed = ParsedSkill(name="Greeter", description="d", instructions="i", triggers=["welcome"])
        rules = synthesize_triggers_as_rules(parsed, tenant_id="t1")
        assert len(rules) == 1
        assert rules[0]["match"] == {"subject": "welcome"}

    def test_explicit_skill_id_is_used(self) -> None:
        parsed = ParsedSkill(name="Greeter", description="d", instructions="i", triggers=["hi"])
        rules = synthesize_triggers_as_rules(parsed, tenant_id="t1", skill_id="custom_id")
        assert rules[0]["effects"]["assign_skill"] == ["custom_id"]
        assert rules[0]["id"].startswith("custom_id")

    def test_unknown_dict_key_rejected(self) -> None:
        parsed = ParsedSkill(
            name="X", description="d", instructions="i", triggers=[{"not_a_field": "v"}]
        )
        with pytest.raises(SkillImportError, match="unknown match condition key"):
            synthesize_triggers_as_rules(parsed, tenant_id="t1")

    def test_unknown_tilde_field_rejected(self) -> None:
        parsed = ParsedSkill(
            name="X", description="d", instructions="i", triggers=["bogus ~ value"]
        )
        with pytest.raises(SkillImportError, match="unknown match field"):
            synthesize_triggers_as_rules(parsed, tenant_id="t1")

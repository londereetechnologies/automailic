"""Automation programs — the ordered, compiled replacement for the priority cascade.

One program per plane (org / mailbox). Position is execution order; classifiers are
steps; ``stop`` is an action; settings are assignments; the compiler refuses a file
whose references cannot be reached. See docs/automation-program.md.
"""

from automailic.program.compile import CompileResult, compile_program
from automailic.program.model import (
    ACTION_KEYS,
    SET_KEYS,
    Program,
    actions_to_effects,
    effects_to_actions,
    parse_scope_ref,
    scope_to_ref,
    slugify,
)
from automailic.program.parse import ParseResult, parse_program, parse_step_yaml
from automailic.program.reference import LANGUAGE_REFERENCE
from automailic.program.render import render_program, render_step
from automailic.program.summary import summarize_step

__all__ = [
    "ACTION_KEYS",
    "CompileResult",
    "ParseResult",
    "Program",
    "SET_KEYS",
    "LANGUAGE_REFERENCE",
    "summarize_step",
    "actions_to_effects",
    "compile_program",
    "effects_to_actions",
    "parse_program",
    "parse_scope_ref",
    "parse_step_yaml",
    "render_program",
    "render_step",
    "scope_to_ref",
    "slugify",
]

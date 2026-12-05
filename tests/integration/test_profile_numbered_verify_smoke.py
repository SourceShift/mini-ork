"""End-to-end smoke for VF-K8: the real ``gen_profile`` →
``normalize_kickoff_complete`` pipe, no model and no network.

A kickoff whose ``## Verification commands`` section is a numbered list must
reach a ready profile carrying those commands. A section that is pure prose
yields no command and must stay ``needs_answers`` with a question naming the
formatting problem — never normalized to ready on the strength of the heading
alone.
"""
from __future__ import annotations

import json

from mini_ork.cli.main import gen_profile
from mini_ork.gates.profile_gate import normalize_kickoff_complete

GENERIC = "What command should prove this run succeeded?"
SPECIFIC = (
    "The kickoff's verification section yields no runnable command — write each "
    "command as a '-' bullet or inside a fenced block under "
    "'## Verification commands'."
)


def _run_pipeline(tmp_path, kickoff_text):
    """Write the kickoff, run the real ``gen_profile``, then the gate."""
    kickoff = tmp_path / "kickoff.md"
    kickoff.write_text(kickoff_text, encoding="utf-8")
    profile_path = tmp_path / "run_profile.json"
    gen_profile(
        kickoff_path=kickoff,
        root=tmp_path,
        recipe="code-fix",
        task_class="framework_edit",
        profile_path=profile_path,
        agents_path=tmp_path / "agents.yaml",
        recipe_base=tmp_path,
    )
    result = normalize_kickoff_complete(str(profile_path))
    return result, json.loads(profile_path.read_text(encoding="utf-8"))


def test_numbered_items_reach_a_ready_profile(tmp_path):
    """Numbered commands are extracted and the gate readies the profile."""
    result, profile = _run_pipeline(
        tmp_path,
        "# Numbered verification\n\n"
        "## Done when\n\n"
        "1. The gate runs every command.\n\n"
        "## Verification commands\n\n"
        "1. `python3 -m pytest -q tests/unit/test_profile_verification_commands.py`\n"
        "2) `python3 -m ruff check mini_ork/`\n",
    )

    assert profile["verification_command"] == [
        "python3 -m pytest -q tests/unit/test_profile_verification_commands.py",
        "python3 -m ruff check mini_ork/",
    ]
    assert result == "ready"
    assert profile["profile_status"] == "ready"


def test_prose_only_section_stays_blocked_with_the_formatting_question(tmp_path):
    """A declared section with no runnable command never readies the profile."""
    result, profile = _run_pipeline(
        tmp_path,
        "# Prose only\n\n"
        "## Done when\n\n"
        "1. The suite is green.\n\n"
        "## In scope\n\n"
        "- mini_ork/cli/main.py\n\n"
        "## Verification commands\n\n"
        "The suite must pass locally before the run is called done; see the CI\n"
        "workflow for the canonical invocation.\n",
    )

    assert profile["verification_command"] == []
    assert result == "needs_answers"
    assert profile["profile_status"] == "needs_answers"
    assert SPECIFIC in profile["human_questions"]
    assert GENERIC not in profile["human_questions"]

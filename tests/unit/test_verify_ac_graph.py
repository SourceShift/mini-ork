"""Unit tests for :mod:`mini_ork.verify.ac_graph` (VF-K13).

Covers kickoff AC parsing (all three prerequisite spellings, id normalisation,
section scoping, priorities), the structural linter (unknown / self / cycle /
duplicate), effective-status propagation through the dependency graph, plan<->AC
coverage, the priority gate, and the CLI's exit codes.
"""

from __future__ import annotations

import json

import pytest

from mini_ork.verify.ac_graph import (
    AC,
    PROVEN,
    REFUTED,
    UNVERIFIED,
    main,
    effective_status,
    lint_graph,
    parse_acs,
    plan_coverage,
    priority_decision,
)

KICKOFF = """# Fixture kickoff

## Goal

AC9: this criterion sits outside the acceptance section.

## Acceptance criteria

{body}

## Files in scope

- mini_ork/verify/ac_graph.py
"""


def _kickoff(body: str) -> str:
    return KICKOFF.format(body=body)


def _row(ac_id: str, verdict: str) -> dict:
    return {
        "ts": "2026-12-05T00:00:00Z",
        "row_id": "row-" + ac_id,
        "ac_id": ac_id,
        "probe": "unit/probe",
        "verdict": verdict,
        "tree": "unit-tree",
        "log": "logs/" + ac_id + ".log",
    }


def _plan(decomposition, checks) -> dict:
    return {
        "decomposition": [{"id": sid, "description": d} for sid, d in decomposition],
        "verifier_contract": {
            "checks": [{"id": cid, "description": d} for cid, d in checks]
        },
    }


def _write(path, text: str):
    path.write_text(text, encoding="utf-8")
    return path


# ---------------------------------------------------------------- parse_acs


@pytest.mark.parametrize(
    "line,expected",
    [
        ("- AC2: second (after AC1, AC3)", ("AC1", "AC3")),
        ("- AC2: second (depends on AC1)", ("AC1",)),
        ("- AC2: second [after: AC1]", ("AC1",)),
    ],
)
def test_parse_acs_reads_each_prerequisite_spelling(line, expected):
    acs = parse_acs(_kickoff("- AC1: first\n- AC3: third\n" + line + "\n"))
    ac2 = [a for a in acs if a.id == "AC2"]
    assert len(ac2) == 1
    assert sorted(ac2[0].after) == sorted(expected)


def test_parse_acs_normalises_ids():
    acs = parse_acs(_kickoff("- AC-2: second\n- ac 3: third\n- AC1: first\n"))
    assert [a.id for a in acs] == ["AC2", "AC3", "AC1"]


def test_parse_acs_accepts_plain_lines_and_list_items():
    acs = parse_acs(_kickoff("AC1: first\n- AC2: second\n* AC3: third\n"))
    assert [a.id for a in acs] == ["AC1", "AC2", "AC3"]


def test_parse_acs_ignores_acs_outside_the_acceptance_section():
    acs = parse_acs(_kickoff("- AC1: first\n"))
    assert [a.id for a in acs] == ["AC1"]


def test_parse_acs_reads_a_done_when_section():
    text = "# Fixture\n\n## Done when\n\n- AC1: first\n- AC2: second\n"
    assert [a.id for a in parse_acs(text)] == ["AC1", "AC2"]


def test_parse_acs_reads_priority_markers_and_defaults_to_p1():
    acs = parse_acs(
        _kickoff("- AC1 [P0]: first\n- AC2 [P1]: second\n- AC3 [P2]: third\n- AC4: d\n")
    )
    assert {a.id: a.priority for a in acs} == {
        "AC1": "P0",
        "AC2": "P1",
        "AC3": "P2",
        "AC4": "P1",
    }


def test_parse_acs_skips_a_line_not_starting_with_an_ac_id():
    acs = parse_acs(_kickoff("the AC9 case is handled elsewhere\nAC1: first\n"))
    assert [a.id for a in acs] == ["AC1"]


def test_parse_acs_keeps_the_first_duplicate():
    acs = parse_acs(
        _kickoff("- AC1: first description\n- AC2: second\n- AC1: later duplicate\n")
    )
    assert acs[0].id == "AC1"
    assert "first description" in acs[0].text


def test_parse_acs_does_not_read_afterwards_as_a_prerequisite():
    acs = parse_acs(_kickoff("- AC1: first (afterwards AC5 is irrelevant)\n"))
    assert acs[0].after == ()


# --------------------------------------------------------------- lint_graph


def test_lint_graph_is_clean_for_a_well_formed_graph():
    acs = parse_acs(_kickoff("AC1: first\nAC2: second (after AC1)\n"))
    assert lint_graph(acs) == []


def test_lint_graph_reports_unknown_prerequisite():
    acs = parse_acs(_kickoff("AC1: first\nAC2: second (after AC7)\n"))
    findings = lint_graph(acs)
    assert any(f["rule"] == "unknown-prerequisite" for f in findings)
    unknown = [f for f in findings if f["rule"] == "unknown-prerequisite"]
    assert unknown[0]["ac"] == "AC2"
    assert "AC7" in unknown[0]["detail"]


def test_lint_graph_reports_self_dependency():
    acs = parse_acs(_kickoff("AC1: first (after AC1)\n"))
    assert any(f["rule"] == "self-dependency" for f in lint_graph(acs))


def test_lint_graph_reports_a_three_node_cycle_in_order():
    acs = parse_acs(
        _kickoff(
            "AC1: first (after AC3)\n"
            "AC2: second (after AC1)\n"
            "AC3: third (after AC2)\n"
        )
    )
    cycles = [f for f in lint_graph(acs) if f["rule"] == "cycle"]
    assert len(cycles) == 1
    named = cycles[0]["detail"].replace("->", " ").split()
    assert [t for t in named if t.upper().startswith("AC")] in (
        ["AC1", "AC2", "AC3", "AC1"],
        ["AC1", "AC3", "AC2", "AC1"],
    )


def test_lint_graph_reports_duplicate_id():
    acs = [
        AC(id="AC1", text="first", after=()),
        AC(id="AC2", text="second", after=()),
        AC(id="AC1", text="again", after=()),
    ]
    assert any(f["rule"] == "duplicate-id" for f in lint_graph(acs))


def test_lint_graph_reports_a_cycle_through_a_second_branch():
    acs = parse_acs(
        _kickoff(
            "AC1: first (after AC2, AC3)\n"
            "AC2: second (after AC1)\n"
            "AC3: third (after AC2)\n"
        )
    )
    cycles = [f for f in lint_graph(acs) if f["rule"] == "cycle"]
    details = " | ".join(f["detail"] for f in cycles)
    assert "AC1 -> AC3 -> AC2 -> AC1" in details
    status = effective_status(
        acs, [_row(ac_id, "pass") for ac_id in ("AC1", "AC2", "AC3")]
    )
    for ac_id in ("AC1", "AC2", "AC3"):
        assert status[ac_id]["reason"] == "cycle", status[ac_id]


# --------------------------------------------------------- effective_status


def test_effective_status_blocks_a_dependant_of_a_refuted_ac():
    acs = parse_acs(_kickoff("AC1: first\nAC2: second (after AC1)\n"))
    status = effective_status(acs, [_row("AC1", "fail"), _row("AC2", "pass")])
    assert status["AC1"]["effective"] == REFUTED
    assert status["AC2"]["own"] == PROVEN
    assert status["AC2"]["effective"] == UNVERIFIED
    assert status["AC2"]["blocked_by"] == ["AC1"]


def test_effective_status_keeps_an_own_refutation_refuted():
    acs = parse_acs(_kickoff("AC1: first\nAC2: second (after AC1)\n"))
    status = effective_status(acs, [_row("AC1", "pass"), _row("AC2", "fail")])
    assert status["AC2"]["own"] == REFUTED
    assert status["AC2"]["effective"] == REFUTED
    assert status["AC2"]["blocked_by"] == []


def test_effective_status_propagates_along_a_chain_of_three():
    acs = parse_acs(
        _kickoff("AC1: first\nAC2: second (after AC1)\nAC3: third (after AC2)\n")
    )
    rows = [_row("AC1", "pass"), _row("AC2", "pass"), _row("AC3", "pass")]
    status = effective_status(acs, rows)
    assert [status[i]["effective"] for i in ("AC1", "AC2", "AC3")] == [
        PROVEN,
        PROVEN,
        PROVEN,
    ]


def test_effective_status_blocks_each_link_below_a_missing_row():
    acs = parse_acs(
        _kickoff("AC1: first\nAC2: second (after AC1)\nAC3: third (after AC2)\n")
    )
    status = effective_status(acs, [_row("AC2", "pass"), _row("AC3", "pass")])
    assert status["AC1"]["effective"] == UNVERIFIED
    assert status["AC2"]["effective"] == UNVERIFIED
    assert status["AC2"]["blocked_by"] == ["AC1"]
    assert status["AC3"]["effective"] == UNVERIFIED
    assert status["AC3"]["blocked_by"] == ["AC2"]


def test_effective_status_is_unverified_without_rows():
    acs = parse_acs(_kickoff("AC1: first\n"))
    assert effective_status(acs, [])["AC1"] == {
        "own": UNVERIFIED,
        "effective": UNVERIFIED,
        "blocked_by": [],
        "rows": 0,
    }


def test_effective_status_marks_a_cycle_unverified_with_reason():
    acs = parse_acs(
        _kickoff(
            "AC1: first (after AC3)\n"
            "AC2: second (after AC1)\n"
            "AC3: third (after AC2)\n"
        )
    )
    rows = [_row("AC1", "pass"), _row("AC2", "pass"), _row("AC3", "pass")]
    status = effective_status(acs, rows)
    for ac_id in ("AC1", "AC2", "AC3"):
        assert status[ac_id]["own"] == PROVEN
        assert status[ac_id]["effective"] == UNVERIFIED
        assert status[ac_id]["reason"] == "cycle"


def test_effective_status_normalises_row_ids_and_verdict_case():
    acs = parse_acs(_kickoff("AC1: first\nAC2: second\n"))
    status = effective_status(acs, [_row("ac-1", "FAIL"), _row("ac 2", "Passed")])
    assert status["AC1"]["own"] == REFUTED
    assert status["AC2"]["own"] == PROVEN
    assert status["AC1"]["rows"] == 1
    assert status["AC2"]["rows"] == 1


def test_effective_status_ignores_non_ac_ledger_rows():
    acs = parse_acs(_kickoff("AC1: first\nAC2: second\n"))
    rows = [
        {"ac_id": "verifier:tier1-compile-typecheck", "verdict": "pass"},
        {"ac_id": "tier2", "verdict": "fail"},
    ]
    status = effective_status(acs, rows)
    assert status["AC1"]["own"] == UNVERIFIED
    assert status["AC1"]["rows"] == 0
    assert status["AC2"]["own"] == UNVERIFIED
    assert status["AC2"]["rows"] == 0


# ------------------------------------------------------------- plan_coverage


def test_plan_coverage_reports_gaps_and_unanchored_steps():
    acs = parse_acs(_kickoff("AC1: first\nAC2: second\nAC3: third\n"))
    plan = _plan(
        [("step-a", "implement AC1 and AC2"), ("step-b", "do the wiring")],
        [("check-a", "AC1 passes"), ("check-b", "AC2 and AC3 pass")],
    )
    coverage = plan_coverage(acs, plan)
    assert coverage["uncovered_acs"] == ["AC3"]
    assert coverage["unchecked_acs"] == []
    assert coverage["unanchored_steps"] == ["step-b"]
    assert coverage["covered"] is False


def test_plan_coverage_is_true_when_every_ac_is_named_twice():
    acs = parse_acs(_kickoff("AC1: first\nAC2: second\n"))
    plan = _plan(
        [("step-a", "implement AC1"), ("step-b", "implement AC2")],
        [("check-a", "AC1 proven"), ("check-b", "AC2 proven")],
    )
    coverage = plan_coverage(acs, plan)
    assert coverage["covered"] is True
    assert coverage["unanchored_steps"] == []


def test_plan_coverage_without_acs_is_null_never_true():
    plan = _plan([("step-a", "implement something")], [("check-a", "it works")])
    coverage = plan_coverage([], plan)
    assert coverage["covered"] is None
    assert coverage["reason"] == "no ACs declared"


def test_plan_coverage_reads_the_code_fix_step_shape():
    acs = parse_acs(_kickoff("AC1: first\n"))
    plan = {
        "decomposition": [
            {"step": 1, "node_type": "implementer", "action": "implement AC1"}
        ],
        "verifier_contract": {
            "checks": [{"id": "check-a", "description": "AC1 passes"}]
        },
    }
    coverage = plan_coverage(acs, plan)
    assert coverage["uncovered_acs"] == []
    assert coverage["unanchored_steps"] == []
    assert coverage["covered"] is True


def test_plan_coverage_reports_a_code_fix_step_id_as_a_string():
    acs = parse_acs(_kickoff("AC1: first\n"))
    plan = {
        "decomposition": [
            {"step": 1, "node_type": "implementer", "action": "refactor internals"}
        ],
        "verifier_contract": {
            "checks": [{"id": "check-a", "description": "AC1 passes"}]
        },
    }
    coverage = plan_coverage(acs, plan)
    assert coverage["unanchored_steps"] == ["1"]
    assert "" not in coverage["unanchored_steps"]


def test_plan_coverage_synthesizes_ids_for_idless_steps():
    acs = parse_acs(_kickoff("AC1: first\n"))
    plan = {
        "decomposition": [
            {"description": "no criterion named"},
            {"action": "still no criterion named"},
        ],
        "verifier_contract": {
            "checks": [{"id": "check-a", "description": "AC1 passes"}]
        },
    }
    coverage = plan_coverage(acs, plan)
    assert coverage["unanchored_steps"] == ["step-1", "step-2"]
    assert "" not in coverage["unanchored_steps"]


def test_plan_coverage_counts_an_ac_named_in_a_title():
    acs = parse_acs(_kickoff("AC1: first\n"))
    plan = {
        "decomposition": [{"id": "step-a", "title": "make AC1 hold"}],
        "verifier_contract": {
            "checks": [{"id": "check-a", "description": "AC1 passes"}]
        },
    }
    coverage = plan_coverage(acs, plan)
    assert coverage["uncovered_acs"] == []
    assert coverage["covered"] is True


def test_plan_coverage_skips_non_dict_steps():
    acs = parse_acs(_kickoff("AC1: first\n"))
    plan = {
        "decomposition": [42, {"id": "step-a", "description": "covers AC1"}],
        "verifier_contract": {
            "checks": ["not a dict", {"id": "check-a", "description": "AC1 passes"}]
        },
    }
    coverage = plan_coverage(acs, plan)
    assert coverage["uncovered_acs"] == []
    assert coverage["unchecked_acs"] == []
    assert coverage["unanchored_steps"] == []
    assert coverage["covered"] is True


# --------------------------------------------------------- priority_decision


def test_priority_decision_fails_on_a_refuted_ac():
    acs = parse_acs(_kickoff("AC1: first\nAC2: second\n"))
    status = effective_status(acs, [_row("AC1", "fail"), _row("AC2", "pass")])
    decision = priority_decision(acs, status)
    assert decision["decision"] == "fail"
    assert decision["failing"] == ["AC1"]


def test_priority_decision_is_unverified_for_an_unproven_p0_or_p1():
    acs = parse_acs(_kickoff("AC1 [P0]: first\nAC2: second\n"))
    status = effective_status(acs, [_row("AC1", "pass")])
    assert priority_decision(acs, status)["decision"] == "unverified"


def test_priority_decision_lists_an_unproven_p2_as_debt():
    acs = parse_acs(_kickoff("AC1: first\nAC2 [P2]: second\n"))
    status = effective_status(acs, [_row("AC1", "pass")])
    decision = priority_decision(acs, status)
    assert decision["decision"] == "debt"
    assert decision["debt"] == ["AC2"]


def test_priority_decision_passes_when_every_ac_is_proven():
    acs = parse_acs(_kickoff("AC1: first\nAC2 [P2]: second\n"))
    status = effective_status(acs, [_row("AC1", "pass"), _row("AC2", "pass")])
    decision = priority_decision(acs, status)
    assert decision == {"decision": "pass", "debt": [], "failing": []}


# ------------------------------------------------------------------- the CLI


def _cli_inputs(tmp_path, body, rows, plan):
    kickoff = _write(tmp_path / "kickoff.md", _kickoff(body))
    ledger = _write(
        tmp_path / "evidence-ledger.jsonl",
        "".join(json.dumps(r, sort_keys=True) + "\n" for r in rows),
    )
    plan_path = _write(tmp_path / "plan.json", json.dumps(plan, sort_keys=True))
    return kickoff, ledger, plan_path


def _args(kickoff, ledger=None, plan=None, json_flag=True):
    args = ["--kickoff", str(kickoff)]
    if ledger is not None:
        args += ["--ledger", str(ledger)]
    if plan is not None:
        args += ["--plan", str(plan)]
    if json_flag:
        args.append("--json")
    return args


def test_cli_exits_zero_when_proven_and_covered(tmp_path, capsys):
    kickoff, ledger, plan = _cli_inputs(
        tmp_path,
        "AC1: first\nAC2: second (after AC1)\n",
        [_row("AC1", "pass"), _row("AC2", "pass")],
        _plan([("s1", "AC1 and AC2")], [("c1", "AC1 and AC2")]),
    )
    assert main(_args(kickoff, ledger, plan)) == 0


def test_cli_exits_one_on_a_lint_finding(tmp_path, capsys):
    kickoff, ledger, plan = _cli_inputs(
        tmp_path,
        "AC1: first (after AC1)\n",
        [_row("AC1", "pass")],
        _plan([("s1", "AC1")], [("c1", "AC1")]),
    )
    assert main(_args(kickoff, ledger, plan)) == 1


def test_cli_exits_one_when_a_prerequisite_is_refuted(tmp_path, capsys):
    kickoff, ledger, plan = _cli_inputs(
        tmp_path,
        "AC1: first\nAC2: second (after AC1)\n",
        [_row("AC1", "fail"), _row("AC2", "pass")],
        _plan([("s1", "AC1 and AC2")], [("c1", "AC1 and AC2")]),
    )
    assert main(_args(kickoff, ledger, plan)) == 1


def test_cli_exits_one_when_the_plan_is_uncovered(tmp_path, capsys):
    kickoff, ledger, plan = _cli_inputs(
        tmp_path,
        "AC1: first\nAC2: second\n",
        [_row("AC1", "pass"), _row("AC2", "pass")],
        _plan([("s1", "AC1")], [("c1", "AC1 and AC2")]),
    )
    assert main(_args(kickoff, ledger, plan)) == 1


def test_cli_exits_three_when_the_only_shortfall_is_unverified(tmp_path, capsys):
    kickoff, ledger, plan = _cli_inputs(
        tmp_path,
        "AC1: first\nAC2: second (after AC1)\n",
        [_row("AC1", "pass")],
        _plan([("s1", "AC1 and AC2")], [("c1", "AC1 and AC2")]),
    )
    assert main(_args(kickoff, ledger, plan)) == 3


def test_cli_exits_zero_on_p2_debt_only(tmp_path, capsys):
    kickoff, ledger, plan = _cli_inputs(
        tmp_path,
        "AC1: first\nAC2 [P2]: second\n",
        [_row("AC1", "pass")],
        _plan([("s1", "AC1 and AC2")], [("c1", "AC1 and AC2")]),
    )
    assert main(_args(kickoff, ledger, plan)) == 0


def test_cli_usage_error_exits_two():
    with pytest.raises(SystemExit) as excinfo:
        main(["--json"])
    assert excinfo.value.code == 2


def test_cli_exits_one_on_a_duplicate_ac_id_in_the_kickoff(tmp_path, capsys):
    kickoff = _write(
        tmp_path / "kickoff.md",
        _kickoff("- AC1: first\n- AC2: second\n- AC1: a different requirement\n"),
    )
    assert main(_args(kickoff)) == 1
    payload = json.loads(capsys.readouterr().out)
    duplicates = [f for f in payload["lint"] if f["rule"] == "duplicate-id"]
    assert duplicates, payload["lint"]
    assert duplicates[0]["ac"] == "AC1"
    assert [ac["id"] for ac in payload["acs"]] == ["AC1", "AC2"]


def test_cli_treats_a_malformed_plan_as_a_usage_error(tmp_path):
    kickoff = _write(tmp_path / "kickoff.md", _kickoff("AC1: first\n"))
    plan = _write(tmp_path / "plan.json", "{not json")
    with pytest.raises(SystemExit) as excinfo:
        main(_args(kickoff, plan=plan))
    assert excinfo.value.code == 2


def test_cli_treats_a_non_object_plan_as_a_usage_error(tmp_path):
    kickoff = _write(tmp_path / "kickoff.md", _kickoff("AC1: first\n"))
    plan = _write(tmp_path / "plan.json", json.dumps(["not", "an", "object"]))
    with pytest.raises(SystemExit) as excinfo:
        main(_args(kickoff, plan=plan))
    assert excinfo.value.code == 2


def test_cli_help_exits_zero(capsys):
    with pytest.raises(SystemExit) as excinfo:
        main(["--help"])
    assert excinfo.value.code == 0
    assert "kickoff" in capsys.readouterr().out.lower()


def test_cli_json_payload_carries_all_sections(tmp_path, capsys):
    kickoff, ledger, plan = _cli_inputs(
        tmp_path,
        "AC1: first\nAC2: second (after AC1)\n",
        [_row("AC1", "fail"), _row("AC2", "pass")],
        _plan([("s1", "AC1")], [("c1", "AC1 and AC2")]),
    )
    assert main(_args(kickoff, ledger, plan)) == 1
    payload = json.loads(capsys.readouterr().out)
    assert {"acs", "lint", "status", "coverage", "priority"} <= set(payload)
    assert [ac["id"] for ac in payload["acs"]] == ["AC1", "AC2"]
    assert payload["status"]["AC1"]["effective"] == REFUTED
    assert payload["status"]["AC2"]["effective"] == UNVERIFIED
    assert payload["coverage"]["uncovered_acs"] == ["AC2"]


def test_cli_json_payload_nulls_unrequested_inputs(tmp_path, capsys):
    kickoff = _write(tmp_path / "kickoff.md", _kickoff("AC1: first\n"))
    assert main(_args(kickoff)) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["status"] is None
    assert payload["coverage"] is None

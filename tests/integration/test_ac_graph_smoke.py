"""Real-file smoke test for :mod:`mini_ork.verify.ac_graph` (VF-K13).

No model in the loop: write a kickoff, an ``evidence-ledger.jsonl`` produced by
the REAL :func:`mini_ork.verify.evidence_ledger.append_row`, and a ``plan.json``
to disk, then run the module's CLI as a subprocess.  A refuted prerequisite must
block its dependants and leave an AC uncovered; repairing the ledger row and the
plan must flip the run to all-PROVEN, fully covered, exit 0.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import mini_ork
from mini_ork.verify.evidence_ledger import append_row

REPO_ROOT = Path(mini_ork.__file__).resolve().parent.parent

KICKOFF = """# Smoke kickoff

## Goal

Make the acceptance-criteria graph work.

## Acceptance criteria

- AC1: the module parses the kickoff
- AC2: the module derives effective status (after AC1)
- AC3: the module checks plan coverage (depends on AC2)
"""


def _write_inputs(tmp_path: Path):
    """Write the kickoff, a real-ledger run dir, and a plan under ``tmp_path``."""
    kickoff = tmp_path / "kickoff.md"
    kickoff.write_text(KICKOFF, encoding="utf-8")

    run_dir = tmp_path / "run"
    run_dir.mkdir()
    for ac_id, verdict in (("AC1", "fail"), ("AC2", "pass"), ("AC3", "pass")):
        row = append_row(
            str(run_dir),
            ac_id=ac_id,
            probe="smoke/probe",
            verdict=verdict,
            log="logs/" + ac_id + ".log",
            tree="smoke-tree",
        )
        assert row is not None
    ledger = run_dir / "evidence-ledger.jsonl"

    plan = tmp_path / "plan.json"
    plan.write_text(
        json.dumps(
            {
                "decomposition": [
                    {"id": "step-a", "description": "implement AC1 and AC2"},
                ],
                "verifier_contract": {
                    "checks": [
                        {"id": "check-a", "description": "AC1, AC2 and AC3 hold"},
                    ]
                },
            },
            indent=2,
            sort_keys=True,
        ),
        encoding="utf-8",
    )
    return kickoff, ledger, plan


def _run_cli(*args):
    """Run the CLI as a subprocess against the tree under test."""
    env = dict(os.environ)
    existing = env.get("PYTHONPATH")
    env["PYTHONPATH"] = str(REPO_ROOT) + (os.pathsep + existing if existing else "")
    return subprocess.run(
        [sys.executable, "-m", "mini_ork.verify.ac_graph", *args],
        cwd=str(REPO_ROOT),
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        universal_newlines=True,
    )


def _payload(text: str) -> dict:
    start = text.find("{")
    assert start != -1, "no JSON object in output: %r" % (text,)
    obj, _ = json.JSONDecoder().raw_decode(text[start:])
    return obj


def _rewrite_ac1_as_pass(ledger: Path) -> None:
    """Rewrite the AC1 row in place (append_row is append-only)."""
    rows = [
        json.loads(line)
        for line in ledger.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
    for row in rows:
        if row["ac_id"] == "AC1":
            row["verdict"] = "pass"
    ledger.write_text(
        "".join(json.dumps(row, sort_keys=True) + "\n" for row in rows),
        encoding="utf-8",
    )


def test_smoke_ledger_comes_from_the_real_append_row(tmp_path):
    _, ledger, _ = _write_inputs(tmp_path)
    rows = [
        json.loads(line)
        for line in ledger.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
    assert {row["ac_id"]: row["verdict"] for row in rows} == {
        "AC1": "fail",
        "AC2": "pass",
        "AC3": "pass",
    }
    assert all("tree" in row for row in rows)


def test_smoke_refuted_prerequisite_blocks_dependants_and_fails(tmp_path):
    kickoff, ledger, plan = _write_inputs(tmp_path)
    proc = _run_cli(
        "--kickoff", str(kickoff), "--ledger", str(ledger), "--plan", str(plan), "--json"
    )
    assert proc.returncode == 1, proc.stdout + proc.stderr
    data = _payload(proc.stdout)
    status = data["status"]
    assert status["AC1"]["effective"] == "REFUTED"
    assert status["AC2"]["effective"] == "UNVERIFIED"
    assert status["AC2"]["blocked_by"] == ["AC1"]
    assert status["AC3"]["effective"] == "UNVERIFIED"
    assert status["AC3"]["blocked_by"] == ["AC2"]
    assert data["coverage"]["uncovered_acs"] == ["AC3"]


def test_smoke_code_fix_step_shape_covers_acs_and_reports_ids(tmp_path):
    """The CLI reads a code-fix plan whose steps use ``step`` / ``action``."""
    kickoff = tmp_path / "kickoff.md"
    kickoff.write_text(
        "# Smoke kickoff\n\n## Acceptance criteria\n\n"
        "- AC1: the first criterion\n"
        "- AC2: the second criterion\n",
        encoding="utf-8",
    )
    plan = tmp_path / "plan.json"
    plan.write_text(
        json.dumps(
            {
                "decomposition": [
                    {
                        "step": 1,
                        "node_type": "implementer",
                        "action": "implement AC1 and AC2",
                    },
                    {
                        "step": 2,
                        "node_type": "verifier",
                        "action": "tidy up, no criterion named",
                    },
                ],
                "verifier_contract": {
                    "checks": [
                        {"id": "check-1", "description": "AC1 holds"},
                        {"id": "check-2", "description": "AC2 holds"},
                    ]
                },
            },
            indent=2,
            sort_keys=True,
        ),
        encoding="utf-8",
    )

    proc = _run_cli("--kickoff", str(kickoff), "--plan", str(plan), "--json")
    assert proc.returncode == 0, proc.stdout + proc.stderr
    coverage = _payload(proc.stdout)["coverage"]
    assert coverage["uncovered_acs"] == []
    assert coverage["unchecked_acs"] == []
    assert "" not in coverage["unanchored_steps"]
    assert coverage["unanchored_steps"] == ["2"]
    assert coverage["covered"] is True


def test_smoke_repaired_ledger_and_plan_pass_every_ac(tmp_path):
    kickoff, ledger, plan = _write_inputs(tmp_path)

    _rewrite_ac1_as_pass(ledger)
    plan_doc = json.loads(plan.read_text(encoding="utf-8"))
    plan_doc["decomposition"].append({"id": "step-b", "description": "implement AC3"})
    plan.write_text(json.dumps(plan_doc, indent=2, sort_keys=True), encoding="utf-8")

    proc = _run_cli(
        "--kickoff", str(kickoff), "--ledger", str(ledger), "--plan", str(plan), "--json"
    )
    assert proc.returncode == 0, proc.stdout + proc.stderr
    data = _payload(proc.stdout)
    for ac_id in ("AC1", "AC2", "AC3"):
        assert data["status"][ac_id]["effective"] == "PROVEN", data["status"][ac_id]
    assert data["coverage"]["covered"] is True
    assert data["priority"]["decision"] == "pass"

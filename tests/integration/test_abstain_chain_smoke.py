"""End-to-end smoke: an abstaining script verifier ends the run abstained.

The real executor entry is driven on a tiny ``tmp_path`` workflow whose only
running node is a real script verifier followed by a reviewer and a publisher.
The verifier prints the kickoff's unverified envelope and exits 0; the run must
end rc 0 with the edit kept — no ``unresolved workflow parents`` fallback and
no rollback.

With the fixpoint fix in ``mini_ork/cli/execute.py`` the reviewer and publisher
are classified ``abstained`` from their parents in successive passes of the
same loop turn. Without it, ``publisher`` fell into the defensive ``if not
ready:`` branch and the run ended failed.
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO))

from mini_ork.cli import execute as ex  # noqa: E402

#: The kickoff's abstaining verifier: unverified envelope, exits 0.
ABSTAIN_VERIFIER_SCRIPT = (
    "import json, sys\n"
    'print(json.dumps({"pass": False, "status": "unverified",\n'
    '                  "failure_kind": "toolchain"}))\n'
    "sys.exit(0)\n"
)

SMOKE_WORKFLOW = """\
nodes:
  - name: verifier
    type: verifier
    verifier_ref: {vref}
  - name: reviewer
    type: reviewer
  - name: publisher
    type: publisher
  - name: rollback
    type: rollback
edges:
  - from: verifier
    to: reviewer
  - from: reviewer
    to: publisher
  - from: publisher
    to: rollback
    edge_type: escalates_to
"""


#: One branch abstains, its sibling parks for human review, both feed one
#: publisher. The fixpoint must stop the moment a pause is recorded, so the
#: publisher is drained as paused rather than blocked by the mixed parents.
DIAMOND_WORKFLOW = """\
dispatch_mode: parallel
nodes:
  - name: implementer
    type: implementer
    description: implement the change
  - name: verifier
    type: verifier
    verifier_ref: {vref}
  - name: parked_reviewer
    type: reviewer
  - name: reviewer1
    type: reviewer
  - name: reviewer2
    type: reviewer
  - name: publisher
    type: publisher
  - name: rollback
    type: rollback
edges:
  - from: implementer
    to: verifier
  - from: implementer
    to: parked_reviewer
  - from: verifier
    to: reviewer1
  - from: parked_reviewer
    to: reviewer2
  - from: reviewer1
    to: publisher
  - from: reviewer2
    to: publisher
  - from: publisher
    to: rollback
    edge_type: escalates_to
"""


def _write(path: Path, text: str) -> str:
    path.write_text(text, encoding="utf-8")
    return str(path)


def _combined(capsys) -> str:
    captured = capsys.readouterr()
    return captured.out + "\n" + captured.err


@pytest.fixture
def smoke_run(tmp_path, monkeypatch):
    """Drive ``execute.main`` on a hermetic workflow whose verifier is a real
    script subprocess and whose LLM seam is stubbed."""
    run_dir = tmp_path / "run"
    target_dir = tmp_path / "target"
    home_dir = tmp_path / "home"
    for directory in (run_dir, target_dir, home_dir):
        directory.mkdir()
    plan_path = _write(
        run_dir / "plan.json",
        json.dumps({"objective": "abstain chain smoke", "decomposition": []}),
    )

    for var in (
        "MINI_ORK_RUN_ID",
        "MINI_ORK_PLAN_PATH",
        "MINI_ORK_DRY_RUN",
        "MINI_ORK_RECOVERY_CLOSURE",
        "MINI_ORK_RECOVERY_FROM",
        "MO_INTERACTIVE",
    ):
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setenv("MINI_ORK_RECIPE", "specstub")
    monkeypatch.setenv("MINI_ORK_HOME", str(home_dir))
    monkeypatch.setenv("MO_TARGET_CWD", str(target_dir))
    monkeypatch.setenv("MO_RUN_ORCHESTRATOR", "0")
    monkeypatch.setenv("MO_NODE_GIT_CKPT", "0")

    dispatched: list[str] = []

    def dispatch_fn(task_class, node_type, prompt):
        dispatched.append(node_type)
        return 0, "stub dispatch: no output"

    def install_verifier() -> str:
        return _write(tmp_path / "abstain_verifier.py", ABSTAIN_VERIFIER_SCRIPT)

    def run_workflow(workflow_text: str) -> int:
        workflow_file = _write(run_dir / "workflow.yaml", workflow_text)
        monkeypatch.setenv("MINI_ORK_WORKFLOW", workflow_file)
        dispatched.clear()
        return ex.main([str(plan_path)], root=str(tmp_path), dispatch_fn=dispatch_fn)

    return {
        "run_workflow": run_workflow,
        "install_verifier": install_verifier,
        "dispatched": dispatched,
    }


def test_smoke_abstaining_script_verifier_ends_run_rc0(smoke_run, capsys):
    """The run ends abstained: rc 0, no unresolved-parents fallback, no
    rollback."""
    rc = smoke_run["run_workflow"](
        SMOKE_WORKFLOW.format(vref=smoke_run["install_verifier"]()))
    combined = _combined(capsys)

    assert rc == 0, f"expected rc 0 (run abstained), got {rc}; output:\n{combined}"
    assert "has unresolved workflow parents" not in combined, combined
    # No rollback execution line; the rollback node was explicitly skipped.
    assert "rollback complete" not in combined, combined
    assert "nothing to revert" not in combined, combined
    assert "[skip] rollback" in combined, combined


def test_smoke_contract_honored_and_descendants_skipped(smoke_run, capsys):
    """The printed envelope is honored as abstention, and the reviewer and
    publisher are skipped as unverified — never dispatched."""
    rc = smoke_run["run_workflow"](
        SMOKE_WORKFLOW.format(vref=smoke_run["install_verifier"]()))
    combined = _combined(capsys)

    assert rc == 0, f"expected rc 0 (run abstained), got {rc}; output:\n{combined}"
    assert "[abstain] verifier node verifier" in combined, combined
    assert "[ABSTAIN] execute: 3 node(s) unverified" in combined, combined
    assert ("node_id=reviewer unverified: parent(s) abstained: verifier"
            in combined), combined
    assert ("node_id=publisher unverified: parent(s) abstained: reviewer"
            in combined), combined
    assert smoke_run["dispatched"] == [], smoke_run["dispatched"]


def test_smoke_abstain_plus_pause_diamond_is_not_a_failure(
        smoke_run, monkeypatch, capsys):
    """An abstained branch beside a parked branch must not roll the edit back:
    the run pauses (rc 9), ``publisher`` is drained as paused, and no node is
    counted as failed."""
    from mini_ork.cli import execute_handlers as exh  # noqa: PLC0415

    def fake_decision(_root, node_id, _node_type, _lane, _node_desc):
        if node_id == "parked_reviewer":
            return ("park", {"awaiting": ["implementer"], "inbox_ids": [1]})
        return ("proceed", {})

    monkeypatch.setattr(ex, "_intervention_decision", fake_decision)
    monkeypatch.setattr(exh, "_intervention_decision", fake_decision)
    monkeypatch.setenv("MO_REVIEW_AFTER_NODES", "implementer")

    rc = smoke_run["run_workflow"](
        DIAMOND_WORKFLOW.format(vref=smoke_run["install_verifier"]()))
    combined = _combined(capsys)

    assert rc == 9, f"expected rc 9 (paused), got {rc}; output:\n{combined}"
    assert ("node_id=publisher not dispatched: run paused for human review"
            in combined), combined
    assert "blocked by failed parent(s)" not in combined, combined
    assert "node(s) failed" not in combined, combined
    assert "rollback complete" not in combined, combined

"""Abstained/failed parent states propagate to a fixpoint in the executor.

The ``while pending:`` scheduling loop in ``mini_ork/cli/execute.py`` computes
``blocked`` from each node's parents once per pass. A single pass only reaches
the children of nodes that were *already* terminal: a grandchild whose parent
is classified ``abstained`` in that same pass still sees a non-``success``
parent, fails the readiness test, and used to fall into the defensive
``if not ready:`` branch — counted as a failure (``unresolved workflow
parents``) even though every real blocker abstained. That made an abstaining
verifier end the run ``failed`` and roll back an edit no verifier had checked.

The fix repeats the existing compute-``blocked`` → classify step until a pass
classifies nothing new. These tests pin the outcome through the real executor
entry, using script verifiers so the abstain contract is exercised exactly as
production sees it.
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

#: A real (refuting) verifier failure: pass=false, non-zero exit.
REAL_FAIL_VERIFIER_SCRIPT = (
    "import json, sys\n"
    'print(json.dumps({"pass": False, "failure_kind": "assertion"}))\n'
    "sys.exit(1)\n"
)

# implementer -> verifier -> reviewer -> publisher, rollback via escalates_to.
CHAIN = """\
nodes:
  - name: implementer
    type: implementer
    description: implement the change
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
  - from: implementer
    to: verifier
  - from: verifier
    to: reviewer
  - from: reviewer
    to: publisher
  - from: publisher
    to: rollback
    edge_type: escalates_to
"""

# One level deeper: verifier -> reviewer -> reviewer2 -> publisher.
DEEP_CHAIN = """\
nodes:
  - name: implementer
    type: implementer
    description: implement the change
  - name: verifier
    type: verifier
    verifier_ref: {vref}
  - name: reviewer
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
  - from: verifier
    to: reviewer
  - from: reviewer
    to: reviewer2
  - from: reviewer2
    to: publisher
  - from: publisher
    to: rollback
    edge_type: escalates_to
"""

# reviewer has two parents: one abstains, one really fails. Workflow-level
# parallel dispatch puts both parents in one wave so both are terminal before
# reviewer is scanned — the simultaneous mixed-blocker case.
MIXED_CHAIN = """\
dispatch_mode: parallel
nodes:
  - name: implementer
    type: implementer
    description: implement the change
  - name: stub_verifier
    type: verifier
    verifier_ref: {vref_abstain}
  - name: flaky_gate
    type: verifier
    verifier_ref: {vref_fail}
  - name: reviewer
    type: reviewer
  - name: publisher
    type: publisher
edges:
  - from: implementer
    to: stub_verifier
  - from: implementer
    to: flaky_gate
  - from: stub_verifier
    to: reviewer
  - from: flaky_gate
    to: reviewer
  - from: reviewer
    to: publisher
"""


# The abstain+pause diamond: one branch abstains, its sibling parks for human
# review, and a single publisher joins both. A fixpoint that keeps classifying
# after a pass recorded a pause re-labels the paused branch's descendant as
# ``blocked by failed parent(s)`` (fail_count++), which rolls the edit back
# while a human review is still pending — the exact harm this kickoff removes.
DIAMOND_CHAIN = """\
dispatch_mode: parallel
nodes:
  - name: implementer
    type: implementer
    description: implement the change
  - name: stub_verifier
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
    to: stub_verifier
  - from: implementer
    to: parked_reviewer
  - from: stub_verifier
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
def executor(tmp_path, monkeypatch):
    """Run a workflow through the real ``execute.main`` on a hermetic run dir.

    The LLM dispatch seam is stubbed (which also keeps lane-health preflight
    off); verifier nodes are real script subprocesses. Every path the executor
    writes lives under ``tmp_path``.
    """
    run_dir = tmp_path / "run"
    target_dir = tmp_path / "target"
    home_dir = tmp_path / "home"
    for directory in (run_dir, target_dir, home_dir):
        directory.mkdir()
    plan_path = _write(
        run_dir / "plan.json",
        json.dumps({"objective": "abstain propagation unit", "decomposition": []}),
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
    # A non-empty recipe name keeps recipe_dir truthy so an absolute
    # verifier_ref resolves to the per-test script; the recipe itself does not
    # exist, so recipe bootstrap and prompt lookups are no-ops.
    monkeypatch.setenv("MINI_ORK_RECIPE", "specstub")
    monkeypatch.setenv("MINI_ORK_HOME", str(home_dir))
    monkeypatch.setenv("MO_TARGET_CWD", str(target_dir))
    monkeypatch.setenv("MO_RUN_ORCHESTRATOR", "0")
    monkeypatch.setenv("MO_NODE_GIT_CKPT", "0")

    dispatched: list[str] = []

    def dispatch_fn(task_class, node_type, prompt):
        dispatched.append(node_type)
        return 0, "stub dispatch: no output"

    def install_verifier(kind: str) -> str:
        script = {
            "abstain": ABSTAIN_VERIFIER_SCRIPT,
            "fail": REAL_FAIL_VERIFIER_SCRIPT,
        }[kind]
        return _write(tmp_path / f"{kind}_verifier.py", script)

    def run_workflow(workflow_text: str) -> int:
        workflow_file = _write(run_dir / "workflow.yaml", workflow_text)
        monkeypatch.setenv("MINI_ORK_WORKFLOW", workflow_file)
        dispatched.clear()
        return ex.main([str(plan_path)], root=str(tmp_path), dispatch_fn=dispatch_fn)

    return {
        "run_workflow": run_workflow,
        "install_verifier": install_verifier,
        "dispatched": dispatched,
        "run_dir": run_dir,
    }


def test_abstaining_verifier_ends_run_abstained_not_failed(executor, capsys):
    """An abstaining verifier propagates through both descendants: the run is
    abstained (rc 0, edit kept), never failed and never rolled back."""
    rc = executor["run_workflow"](
        CHAIN.format(vref=executor["install_verifier"]("abstain")))
    combined = _combined(capsys)

    assert rc == 0, f"expected rc 0 (run abstained), got {rc}; output:\n{combined}"
    # The abstaining verifier plus both propagated descendants.
    assert "[ABSTAIN] execute: 3 node(s) unverified" in combined, combined
    assert "node(s) failed" not in combined, combined
    # Both skipped descendants carry the byte-stable abstained-parent message.
    assert ("node_id=reviewer unverified: parent(s) abstained: verifier"
            in combined), combined
    assert ("node_id=publisher unverified: parent(s) abstained: reviewer"
            in combined), combined
    # The defensive fallback must not fire for this consistent graph.
    assert "has unresolved workflow parents" not in combined, combined
    # Rollback is skipped: the escalated branch never ran.
    assert "[skip] rollback" in combined, combined
    assert "escalates_to edge not triggered" in combined, combined
    assert "rollback complete" not in combined, combined
    assert "nothing to revert" not in combined, combined


def test_four_deep_chain_propagates_abstention_the_same_way(executor, capsys):
    """A 4-deep chain reaches the same fixpoint, one pass deeper."""
    rc = executor["run_workflow"](
        DEEP_CHAIN.format(vref=executor["install_verifier"]("abstain")))
    combined = _combined(capsys)

    assert rc == 0, f"expected rc 0 (run abstained), got {rc}; output:\n{combined}"
    assert "[ABSTAIN] execute: 4 node(s) unverified" in combined, combined
    assert ("node_id=reviewer2 unverified: parent(s) abstained: reviewer"
            in combined), combined
    assert ("node_id=publisher unverified: parent(s) abstained: reviewer2"
            in combined), combined
    assert "has unresolved workflow parents" not in combined, combined
    assert "node(s) failed" not in combined, combined
    assert "[skip] rollback" in combined, combined


def test_real_verifier_failure_still_blocks_the_chain(executor, capsys):
    """A real verifier failure still blocks the chain and rolls back."""
    rc = executor["run_workflow"](
        CHAIN.format(vref=executor["install_verifier"]("fail")))
    combined = _combined(capsys)

    assert rc == 1, f"expected rc 1 (real failure), got {rc}; output:\n{combined}"
    assert "node(s) failed" in combined, combined
    # The direct child is blocked by the failed parent, never unverified.
    assert ("node_id=reviewer blocked by failed parent(s): verifier"
            in combined), combined
    assert "unverified: parent(s) abstained" not in combined, combined
    # fail_count >= 1 means rollback did run: no skip marker.
    assert "[skip] rollback" not in combined, combined


def test_failed_parent_state_also_reaches_deep_descendants(executor, capsys):
    """A ``blocked`` parent state propagates to its grandchild within the same
    loop turn instead of landing in the defensive fallback."""
    rc = executor["run_workflow"](
        CHAIN.format(vref=executor["install_verifier"]("fail")))
    combined = _combined(capsys)

    assert rc == 1, f"expected rc 1, got {rc}; output:\n{combined}"
    assert ("node_id=publisher blocked by failed parent(s): reviewer"
            in combined), combined
    assert "has unresolved workflow parents" not in combined, combined


def test_abstain_and_pause_diamond_stays_paused(executor, monkeypatch, capsys):
    """One abstained parent and one parent parked for human review must not
    combine into a failure: once a pause is recorded the pause drain owns the
    rest, so the joining publisher is drained as paused (rc 9) and the edit is
    never rolled back while review is pending.
    """
    from mini_ork.cli import execute_handlers as exh  # noqa: PLC0415

    def fake_decision(_root, node_id, _node_type, _lane, _node_desc):
        if node_id == "parked_reviewer":
            return ("park", {"awaiting": ["implementer"], "inbox_ids": [1]})
        return ("proceed", {})

    # Both sides of the trampoline, matching test_execute_review_park.
    monkeypatch.setattr(ex, "_intervention_decision", fake_decision)
    monkeypatch.setattr(exh, "_intervention_decision", fake_decision)
    monkeypatch.setenv("MO_REVIEW_AFTER_NODES", "implementer")

    rc = executor["run_workflow"](
        DIAMOND_CHAIN.format(vref=executor["install_verifier"]("abstain")))
    combined = _combined(capsys)

    assert rc == 9, (
        f"expected rc 9 (paused for review), got {rc}; output:\n{combined}"
    )
    # The publisher behind both branches is drained by the pause drain, not
    # classified blocked by the abstained/paused pair.
    assert ("node_id=publisher not dispatched: run paused for human review"
            in combined), combined
    assert "blocked by failed parent(s)" not in combined, combined
    assert "node(s) failed" not in combined, combined
    # No failure was counted, so rollback must not run and nothing is reverted.
    assert "[ok] rollback" not in combined, combined
    assert "rollback complete" not in combined, combined


def test_mixed_abstained_and_failed_parents_stay_fail_closed(executor, capsys):
    """One abstained parent and one failed parent: the failure outranks the
    abstention (fail-closed), and nothing behind it is propagated as
    unverified."""
    rc = executor["run_workflow"](
        MIXED_CHAIN.format(
            vref_abstain=executor["install_verifier"]("abstain"),
            vref_fail=executor["install_verifier"]("fail"),
        )
    )
    combined = _combined(capsys)

    assert rc == 1, f"expected rc 1 (fail-closed), got {rc}; output:\n{combined}"
    assert "node(s) failed" in combined, combined
    assert ("node_id=reviewer blocked by failed parent(s): "
            "flaky_gate, stub_verifier" in combined), combined
    assert "unverified: parent(s) abstained" not in combined, combined

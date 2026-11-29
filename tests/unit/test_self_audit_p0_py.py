"""Two P0 silent-green holes from the 2026-11-29 self-audit.

AUD-001: an empty recovery closure used to finalize the run as ``pass`` with
zero nodes dispatched (``--from-node`` typo, stale ``MINI_ORK_RECOVERY_CLOSURE``,
or a closure computed against a changed workflow).

AUD-002: a publisher refusal returns rc 0 by contract (no rollback may destroy
the withheld edit), so the dispatcher counted no failure and stamped ``pass`` on
a run that shipped nothing, while the run row said ``failed``.
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO))

from mini_ork.cli import execute as ex  # noqa: E402


# ── AUD-001: empty recovery closure ────────────────────────────────────────


@pytest.fixture
def clean_recovery_env(monkeypatch):
    for key in ("MINI_ORK_RECOVERY_CLOSURE", "MINI_ORK_RECOVERY_FROM",
                "MINI_ORK_RECOVERY_ACTIVE", "MO_REPAIR_BUDGET_USD"):
        monkeypatch.delenv(key, raising=False)
    yield monkeypatch


def test_a_closure_that_matches_no_node_refuses_instead_of_greening(
        clean_recovery_env):
    """The typo case: closure names exist, plan nodes do not match them."""
    clean_recovery_env.setenv("MINI_ORK_RECOVERY_CLOSURE", "implementr verifer")
    node_ids = ["planner", "implementer", "verifier"]
    out, rc = ex._apply_recovery_filter(
        list(node_ids), from_node="", recovery_active=True,
        repair_budget="", workflow="")
    assert out == []
    assert rc == 2, "an empty dispatch set must not fall through to a green run"


def test_the_refusal_names_the_closure_and_the_plan_size(clean_recovery_env, capsys):
    clean_recovery_env.setenv("MINI_ORK_RECOVERY_CLOSURE", "nope")
    ex._apply_recovery_filter(["a", "b"], from_node="", recovery_active=True,
                              repair_budget="", workflow="")
    err = capsys.readouterr().err
    assert "matched none of this plan's 2 node(s)" in err
    assert "--from-node" in err


def test_a_matching_closure_still_dispatches_only_its_nodes(clean_recovery_env):
    clean_recovery_env.setenv("MINI_ORK_RECOVERY_CLOSURE", "verifier")
    out, rc = ex._apply_recovery_filter(
        ["planner", "implementer", "verifier"], from_node="",
        recovery_active=True, repair_budget="", workflow="")
    assert rc == 0
    assert out == ["verifier"]


def test_no_filter_active_keeps_the_whole_plan(clean_recovery_env):
    out, rc = ex._apply_recovery_filter(
        ["planner", "implementer"], from_node="", recovery_active=False,
        repair_budget="", workflow="")
    assert (out, rc) == (["planner", "implementer"], 0)


def test_an_unknown_from_node_matches_nothing_and_refuses(clean_recovery_env,
                                                          tmp_path):
    """``descendants(unknown_root)`` returns ``{root}``, so the name filter
    drops every plan node. That must refuse, not publish."""
    wf = tmp_path / "wf.yaml"
    wf.write_text(
        "name: t\nnodes:\n"
        "  - {id: a, type: planner}\n"
        "  - {id: b, type: implementer, depends_on: [a]}\n"
        "edges: []\n"
    )
    out, rc = ex._apply_recovery_filter(
        ["a", "b"], from_node="typo-root", recovery_active=True,
        repair_budget="", workflow=str(wf))
    assert out == []
    assert rc == 2


# ── AUD-002: publish refusal verdict ───────────────────────────────────────


@pytest.fixture
def run_dir(tmp_path, monkeypatch):
    d = tmp_path / "run"
    d.mkdir()
    for key in ("MO_LEVEL_VECTOR", "MINI_ORK_DRY_RUN", "MO_CN_BASE_URL"):
        monkeypatch.delenv(key, raising=False)
    return d


def _verdict(run_dir: Path) -> dict:
    path = run_dir / ("verdict.json" if (run_dir / "verdict.json").exists()
                      else "run-verdict.json")
    return json.loads(path.read_text())


def test_a_publish_refusal_stamps_abstain_not_pass(run_dir):
    (run_dir / "publish-abstain.json").write_text(json.dumps(
        {"reason": "publish_truth: verdict says pass:false", "detail": ""}))
    ex._emit_run_verdict(str(run_dir), 0, 1, task_class="")
    assert _verdict(run_dir)["verdict"] == "abstain"


def test_a_clean_run_without_the_marker_still_stamps_pass(run_dir):
    ex._emit_run_verdict(str(run_dir), 0, 1, task_class="")
    assert _verdict(run_dir)["verdict"] == "pass"


def test_a_real_failure_outranks_a_publish_refusal(run_dir):
    (run_dir / "publish-abstain.json").write_text("{}")
    ex._emit_run_verdict(str(run_dir), 2, 3, task_class="")
    assert _verdict(run_dir)["verdict"] == "fail"


def test_a_successful_publish_clears_the_signal(run_dir):
    """publisher.py removes the marker when a later attempt publishes; the
    verdict then passes again instead of abstaining forever."""
    marker = run_dir / "publish-abstain.json"
    marker.write_text("{}")
    ex._emit_run_verdict(str(run_dir), 0, 1, task_class="")
    assert _verdict(run_dir)["verdict"] == "abstain"
    marker.unlink()  # what a successful publish does
    ex._emit_run_verdict(str(run_dir), 0, 1, task_class="", execution="second")
    assert _verdict(run_dir)["verdict"] == "pass"


def test_the_withheld_flag_is_not_a_failure_kind(run_dir, monkeypatch):
    """``failure_kinds`` names verifier TOOLCHAIN kinds; a withheld publish is
    recorded under its own key instead of masquerading as one."""
    monkeypatch.setenv("MO_LEVEL_VECTOR", "1")
    (run_dir / "publish-abstain.json").write_text("{}")
    ex._emit_run_verdict(str(run_dir), 0, 1, task_class="")
    payload = _verdict(run_dir)
    assert payload["verdict"] == "abstain"
    assert payload["publish_withheld"] is True
    assert "failure_kinds" not in payload


# ── review-495: every publish-withhold path writes the marker, and a withheld
#    publish is not a landed effect ──────────────────────────────────────────


def test_an_abstaining_verifier_writes_the_publish_abstain_marker(tmp_path,
                                                                  monkeypatch):
    """The verifier-abstention gate returned rc 0 without a marker, so the new
    run-verdict check never saw it and stamped ``pass`` on a withheld publish."""
    from mini_ork.cli import publisher as pub

    rd = tmp_path / "run-abstaining"
    rd.mkdir()
    (rd / "verifier_toolchain.json").write_text(json.dumps({
        "pass": False, "verdict": "abstain", "status": "unverified",
        "failure_kind": "toolchain"}))
    monkeypatch.delenv("MO_LEVEL_VECTOR", raising=False)
    monkeypatch.setattr(pub, "set_status", lambda *a, **k: None)
    rc, reason = pub.publisher_node(str(REPO), str(rd), "", "run-abstaining",
                                    "code-fix", "code_fix")
    assert (rc, reason) == (0, "levels_unverified")
    marker = json.loads((rd / "publish-abstain.json").read_text())
    assert marker["reason"] == "verifier_abstained"
    assert "could not run its tool" in marker["detail"]


def test_a_level_vector_abstain_writes_the_publish_abstain_marker(
        tmp_path, monkeypatch):
    from mini_ork.cli import publisher as pub

    rd = tmp_path / "run-levels"
    rd.mkdir()
    monkeypatch.setenv("MO_LEVEL_VECTOR", "1")
    monkeypatch.setattr(pub._levels, "level_report", lambda run_dir, task_class: {
        "levels": {"executes": "unverified"},
        "levels_required": [],
        "levels_decision": "abstain",
    })
    monkeypatch.setattr(pub, "set_status", lambda *a, **k: None)
    rc, reason = pub.publisher_node(str(REPO), str(rd), "", "run-levels",
                                    "code-fix", "code_fix")
    assert (rc, reason) == (0, "levels_unverified")
    marker = json.loads((rd / "publish-abstain.json").read_text())
    assert marker["reason"] == "levels_unverified"
    assert "level vector not proven" in marker["detail"]


def test_a_clean_success_closes_the_effect_record():
    assert ex._is_landed_effect_end("success", "") is True
    assert ex._is_landed_effect_end("success", "done") is True


def test_a_withheld_publish_does_not_close_the_effect_record():
    for fr in ("publish_abstain", "publish_abstained", "levels_unverified"):
        assert ex._is_landed_effect_end("success", fr) is False, fr
    assert ex._is_landed_effect_end("failure", "") is False


# ── review-495(b): a positive verdict wins over an abstention word ──────────


def _verify_mod():
    from mini_ork.cli import verify as v
    return v


def test_a_pass_true_envelope_is_not_unmeasured():
    """code-fix's fallback_guard emits ``{"pass": true, "status":
    "unverified"}`` for a non-gating "not checked" finding. Reading the status
    word as an abstention withheld the publish for every such patch."""
    v = _verify_mod()
    env = json.dumps({"pass": True, "status": "unverified"})
    assert v._declared_unmeasured(env) == ""
    assert v._envelope_outcome({"pass": True, "status": "unverified"}) == "pass"
    assert v._envelope_outcome({"pass": True, "verdict": "abstain"}) == "pass"


def test_a_real_abstention_still_abstains():
    v = _verify_mod()
    env = json.dumps({"pass": False, "verdict": "abstain",
                      "status": "unverified", "failure_kind": "toolchain"})
    assert v._declared_unmeasured(env) != ""
    assert v._envelope_outcome({"pass": False, "status": "unverified",
                                "failure_kind": "toolchain"}) == "abstain"


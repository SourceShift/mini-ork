"""The publisher's level gate honours a valid waiver for an ``abstain`` only.

Drives ``publisher_node`` the way the existing publisher tests do: the level
report is fixed by monkeypatch, status/note writes are recorded, and the waiver
home is a ``tmp_path`` ``MINI_ORK_HOME``. The recipe has no
``artifact_contract.yaml``, so a covered abstain falls through to the
nothing-to-deliver finish — exactly what a ``publish`` decision does.
"""
from __future__ import annotations

import hashlib
import json
import os
from types import SimpleNamespace

import pytest

import mini_ork
import mini_ork.cli.publisher as pub

REPO_ROOT = os.path.abspath(os.path.join(os.path.dirname(mini_ork.__file__), os.pardir))

VECTOR4 = {
    "applies": "PROVEN",
    "executes": "PROVEN",
    "target": "UNVERIFIED",
    "preserve": "PROVEN",
    "contract": "n/a",
}
REQ4 = ["applies", "executes", "target", "preserve"]
NOW = "2026-12-05T00:00:00Z"
PAST_NOW = "2019-12-01T00:00:00Z"


def make_rep(levels, required, decision):
    return {
        "levels": dict(levels),
        "levels_reasons": {k: "" for k in levels},
        "levels_required": list(required),
        "levels_ok": decision == "publish",
        "levels_decision": decision,
    }


@pytest.fixture
def stage(tmp_path, monkeypatch):
    home = tmp_path / "home"
    home.mkdir()
    run_dir = tmp_path / "run-x"
    run_dir.mkdir()
    monkeypatch.setenv("MINI_ORK_HOME", str(home))
    monkeypatch.setenv("MO_LEVEL_VECTOR", "1")
    monkeypatch.setenv("MO_KICKOFF_GUARD", "off")
    monkeypatch.setenv("MO_ORACLE_GATES_AUTO", "0")
    monkeypatch.setenv("MO_EVIDENCE_LEDGER", "0")
    monkeypatch.delenv("MO_PROBE_VALIDITY", raising=False)
    monkeypatch.delenv("MO_ALLOW_UNPROVEN_TARGET", raising=False)
    monkeypatch.delenv("MO_WAIVER_REQUIRE_SIGNATURE", raising=False)
    return SimpleNamespace(home=home, run_dir=run_dir, statuses=[], notes=[])


@pytest.fixture
def drive(stage, monkeypatch):
    state = {"rep": None}

    def fake_level_report(run_dir, task_class):
        return state["rep"]

    monkeypatch.setattr(pub._levels, "level_report", fake_level_report)
    monkeypatch.setattr(pub, "set_status",
                        lambda db, run_id, new_status: stage.statuses.append(new_status))
    monkeypatch.setattr(pub, "_note",
                        lambda db, run_id, note: stage.notes.append(note))

    def go(rep):
        state["rep"] = rep
        return pub.publisher_node(
            root=REPO_ROOT, run_dir=str(stage.run_dir), db="", run_id="run-x",
            recipe="spec-waiver-probe", task_class="framework_edit",
            review_file="", verdict_env="")

    return go


def _add_waiver(home, **overrides):
    from mini_ork.verify import waivers
    params = {
        "scope": {"run_id": "run-x"},
        "level": "target",
        "approver": "op-lead",
        "rationale": "accepted gap for this run",
        "expires_at": "2030-01-01T00:00:00Z",
        "remediation_due": "2027-06-01T00:00:00Z",
        "now": NOW,
    }
    params.update(overrides)
    return waivers.add(home, **params)


def _applied(stage):
    return json.loads((stage.run_dir / "waivers-applied.json").read_text(encoding="utf-8"))


# ── covered abstain ─────────────────────────────────────────────────────────


def test_covered_abstain_records_publish_with_waiver(stage, drive):
    waiver = _add_waiver(stage.home)
    assert drive(make_rep(VECTOR4, REQ4, "abstain")) == (0, "done")
    applied = _applied(stage)
    assert applied["decision"] == "publish_with_waiver"
    assert applied["levels"] == VECTOR4
    assert waiver["id"] in json.dumps(applied)
    assert "failed" not in stage.statuses
    assert any(waiver["id"] in note for note in stage.notes)


def test_covered_abstain_falls_through_like_publish(stage, drive, capsys):
    _add_waiver(stage.home)
    assert drive(make_rep(VECTOR4, REQ4, "abstain")) == (0, "done")
    assert not (stage.run_dir / "publish-abstain.json").exists()
    assert "published with waiver" in capsys.readouterr().out


def test_covered_publish_never_rewrites_level_vector(stage, drive):
    verdict_path = stage.run_dir / "verdict.json"
    verdict_bytes = json.dumps(
        {"pass": True, "levels": VECTOR4, "levels_required": REQ4},
        indent=1).encode("utf-8")
    verdict_path.write_bytes(verdict_bytes)
    rep = make_rep(VECTOR4, REQ4, "abstain")
    _add_waiver(stage.home)
    assert drive(rep) == (0, "done")
    assert verdict_path.read_bytes() == verdict_bytes
    assert rep["levels"] == VECTOR4
    assert _applied(stage)["levels"] == VECTOR4


def test_kickoff_scoped_waiver_matches_run_dir_kickoff(stage, drive):
    (stage.run_dir / "kickoff.md").write_bytes(b"kickoff-bytes-vf-k11")
    sha = hashlib.sha256(b"kickoff-bytes-vf-k11").hexdigest()
    _add_waiver(stage.home, scope={"kickoff_sha256": sha})
    assert drive(make_rep(VECTOR4, REQ4, "abstain")) == (0, "done")
    assert _applied(stage)["decision"] == "publish_with_waiver"


# ── withholding paths ───────────────────────────────────────────────────────


def test_uncovered_abstain_withholds_unchanged(stage, drive):
    assert drive(make_rep(VECTOR4, REQ4, "abstain")) == (0, "levels_unverified")
    marker = json.loads(
        (stage.run_dir / "publish-abstain.json").read_text(encoding="utf-8"))
    assert marker["reason"] == "levels_unverified"
    assert "failed" in stage.statuses
    assert not (stage.run_dir / "waivers-applied.json").exists()


def test_expired_waiver_withholds_and_names_the_rejection(stage, drive):
    waiver = _add_waiver(stage.home, expires_at="2020-01-01T00:00:00Z",
                         now=PAST_NOW)
    assert drive(make_rep(VECTOR4, REQ4, "abstain")) == (0, "levels_unverified")
    assert (stage.run_dir / "publish-abstain.json").exists()
    assert not (stage.run_dir / "waivers-applied.json").exists()
    withhold_notes = [note for note in stage.notes if "withheld" in note]
    assert withhold_notes
    assert any(waiver["id"] in note for note in withhold_notes)
    assert any("expired" in note for note in withhold_notes)


def test_revoked_waiver_withholds_and_names_the_rejection(stage, drive):
    from mini_ork.verify import waivers
    waiver = _add_waiver(stage.home)
    waivers.revoke(stage.home, waiver["id"], now=NOW)
    assert drive(make_rep(VECTOR4, REQ4, "abstain")) == (0, "levels_unverified")
    withhold_notes = [note for note in stage.notes if "withheld" in note]
    assert any(waiver["id"] in note and "revoked" in note for note in withhold_notes)


def test_refuted_level_with_waiver_still_refuted(stage, drive):
    _add_waiver(stage.home, level="target")
    vector = dict(VECTOR4, target="REFUTED")
    assert drive(make_rep(vector, REQ4, "refute")) == (1, "levels_refuted")
    assert not (stage.run_dir / "waivers-applied.json").exists()
    assert "failed" not in stage.statuses


def test_abstain_with_empty_required_still_withholds(stage, drive):
    _add_waiver(stage.home)
    assert drive(make_rep({"applies": "PROVEN", "executes": "PROVEN"}, [],
                          "abstain")) == (0, "levels_unverified")
    assert not (stage.run_dir / "waivers-applied.json").exists()
    assert "failed" in stage.statuses


def test_broken_register_keeps_the_run_withheld(stage, drive):
    stage.home.joinpath("waivers").write_text("not a directory", encoding="utf-8")
    assert drive(make_rep(VECTOR4, REQ4, "abstain")) == (0, "levels_unverified")
    assert not (stage.run_dir / "waivers-applied.json").exists()
    assert "failed" in stage.statuses


def test_secure_tier_unsigned_waiver_withholds(stage, drive, monkeypatch):
    pytest.importorskip("cryptography")
    stage.home.joinpath("config").mkdir()
    stage.home.joinpath("config", "waiver-approvers.yaml").write_text(
        "ada: |\n  -----BEGIN PUBLIC KEY-----\n  nope\n  -----END PUBLIC KEY-----\n",
        encoding="utf-8")
    waiver = _add_waiver(stage.home, approver="ada")
    monkeypatch.setenv("MO_WAIVER_REQUIRE_SIGNATURE", "1")
    assert drive(make_rep(VECTOR4, REQ4, "abstain")) == (0, "levels_unverified")
    withhold_notes = [note for note in stage.notes if "withheld" in note]
    assert any(waiver["id"] in note and "unsigned" in note for note in withhold_notes)

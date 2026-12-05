"""Unit tests for the changed-lines gate in ``verify.levels`` (VF-K9).

``derive_levels`` on a ``tmp_path`` run dir whose ``verifier_test.json`` proves
``target``: only a recorded gate-mode ``would_block`` downgrades ``target`` to
UNVERIFIED. The recorded mode decides (never the environment), a malformed
block leaves today's verdict, and the rule never produces REFUTED.
"""
from __future__ import annotations

import json

import pytest

import mini_ork.verify.levels as levels

# Evidence that proves `target` today: green suite, boolean pass, replay overlap.
BASE_PAYLOAD = {
    "verifier": "test",
    "pass": True,
    "post_rc": 0,
    "replay": {"overlap": ["tests/test_x.py::test_a"]},
}

REASON = "changed-lines: no fail-to-pass test executed a changed statement"


def _run_dir(tmp_path, payload, name="run"):
    run_dir = tmp_path / name
    run_dir.mkdir()
    (run_dir / "verifier_test.json").write_text(json.dumps(payload),
                                                encoding="utf-8")
    return str(run_dir)


def _gate_block(**overrides):
    block = {
        "mode": "gate",
        "status": "MEASURED",
        "statements_changed": 3,
        "executed_changed": 0,
        "coverage_ratio": 0.0,
        "overlap_touching": [],
        "would_block": True,
    }
    block.update(overrides)
    return block


def test_gate_would_block_downgrades_target_to_unverified(tmp_path):
    payload = dict(BASE_PAYLOAD, changed_lines=_gate_block())
    vector, reasons = levels.derive_levels(_run_dir(tmp_path, payload), "code_fix")

    assert vector["target"] == levels.UNVERIFIED
    assert REASON in reasons["target"]


def test_shadow_would_block_leaves_target_proven(tmp_path):
    payload = dict(BASE_PAYLOAD, changed_lines=_gate_block(mode="shadow"))
    vector, _ = levels.derive_levels(_run_dir(tmp_path, payload), "code_fix")
    assert vector["target"] == levels.PROVEN

    control, _ = levels.derive_levels(
        _run_dir(tmp_path, BASE_PAYLOAD, "control"), "code_fix"
    )
    assert control["target"] == levels.PROVEN


def test_gate_not_would_block_leaves_target_proven(tmp_path):
    payload = dict(
        BASE_PAYLOAD,
        changed_lines=_gate_block(
            would_block=False,
            overlap_touching=["tests/test_x.py::test_a"],
        ),
    )
    vector, _ = levels.derive_levels(_run_dir(tmp_path, payload), "code_fix")
    assert vector["target"] == levels.PROVEN


@pytest.mark.parametrize(
    "block",
    [
        ["not", "a", "dict"],
        {"would_block": True},
        {"mode": "gate"},
        {"mode": "gate", "would_block": "true"},
    ],
    ids=["list", "no-mode", "no-would-block", "string-would-block"],
)
def test_malformed_block_leaves_target_proven(tmp_path, block):
    payload = dict(BASE_PAYLOAD, changed_lines=block)
    vector, _ = levels.derive_levels(_run_dir(tmp_path, payload), "code_fix")
    assert vector["target"] == levels.PROVEN


def test_recorded_mode_decides_not_the_environment(tmp_path, monkeypatch):
    monkeypatch.setenv("MO_CHANGED_LINES", "gate")
    shadow_recorded = dict(BASE_PAYLOAD,
                           changed_lines=_gate_block(mode="shadow"))
    vector, _ = levels.derive_levels(
        _run_dir(tmp_path, shadow_recorded), "code_fix"
    )
    assert vector["target"] == levels.PROVEN

    monkeypatch.setenv("MO_CHANGED_LINES", "0")
    gate_recorded = dict(BASE_PAYLOAD, changed_lines=_gate_block())
    vector2, _ = levels.derive_levels(
        _run_dir(tmp_path, gate_recorded, "run2"), "code_fix"
    )
    assert vector2["target"] == levels.UNVERIFIED


def test_gate_rule_scoped_to_target_and_never_refutes(tmp_path):
    gate_block = _gate_block(statements_changed=2)

    # A payload whose target is REFUTED today stays REFUTED: the rule reads
    # only the branch where target was set PROVEN.
    refuted_today = {
        "verifier": "test",
        "pass": False,
        "post_rc": 0,
        "replay": {"overlap": []},
        "changed_lines": gate_block,
    }
    vector, _ = levels.derive_levels(_run_dir(tmp_path, refuted_today), "code_fix")
    assert vector["target"] == levels.REFUTED

    # The downgrade touches ONLY target: the other tree levels keep their
    # verdicts from the same evidence.
    downgraded = dict(BASE_PAYLOAD, changed_lines=gate_block)
    vector2, _ = levels.derive_levels(
        _run_dir(tmp_path, downgraded, "run2"), "code_fix"
    )
    assert vector2["target"] == levels.UNVERIFIED
    assert vector2["executes"] == levels.PROVEN
    assert vector2["preserve"] == levels.PROVEN

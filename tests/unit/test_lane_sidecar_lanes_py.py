"""A markdown-only judge's served lane lives only in its per-node sidecar.

The harness writes `<run_dir>/.lane-<node>.json` (requested, served,
served_models, foreign_models) when a dispatch leaves a lane record, but it
stamps `served_lane` into a judge's *artifact* only sometimes. A judge whose
artifact carries no stamp therefore contributed nothing to the panel verdict,
and the heterogeneity gate silently skipped it.

`served_lanes_from_sidecars` reads those sidecars; `check_panel(...,
sidecar_lanes=...)` fills ONLY aliases the ledger has no row for.
"""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path

from mini_ork.verify import panel_heterogeneity as ph

REPO = Path(__file__).resolve().parents[2]


# ── fixtures ────────────────────────────────────────────────────────────────


def _sidecar(run_dir: Path, node: str, *, served: str, models=(), foreign=()) -> None:
    run_dir.mkdir(parents=True, exist_ok=True)
    (run_dir / f".lane-{node}.json").write_text(
        json.dumps({"requested": "x", "served": served, "fallback": False,
                    "served_models": list(models), "foreign_models": list(foreign),
                    "at": 1}),
        encoding="utf-8")


def _db(tmp_path: Path, rows: list[tuple]) -> str:
    path = tmp_path / "state.db"
    con = sqlite3.connect(path)
    con.execute("CREATE TABLE llm_calls (run_id TEXT, actor TEXT, model_id TEXT, status TEXT)")
    con.executemany("INSERT INTO llm_calls VALUES (?,?,?,?)", rows)
    con.commit()
    con.close()
    return str(path)


# ── R1: the sidecar lane is named where the old code showed nothing ────────


def test_r1_sidecar_lane_fills_a_judge_the_ledger_cannot_speak_for(tmp_path):
    run_dir = tmp_path / "run"
    _sidecar(run_dir, "opus_judge", served="opus")
    db = _db(tmp_path, [("r1", "minimax_lens", "minimax", "success")])

    lanes = ph.served_lanes_from_sidecars(str(run_dir), ["opus_judge", "minimax_judge"])
    assert lanes["opus_judge"]["lane"] == "opus"
    assert "minimax_judge" not in lanes, "a judge with no sidecar must not be invented"

    panel = ph.check_panel(
        "r1", ["opus_lens", "minimax_lens"], db=db,
        sidecar_lanes={"opus_lens": lanes["opus_judge"]},
    )
    assert panel["served"]["opus_lens"] == ["opus"], "the sidecar lane must appear"
    assert not any(p.startswith("no_calls:opus_lens") for p in panel["problems"])
    assert panel["families"]["opus_lens"] == ["anthropic"]


def test_r1_without_the_sidecar_the_judge_is_still_no_calls(tmp_path):
    """The old behaviour, kept: absence is absence, not a silent pass."""
    db = _db(tmp_path, [("r1", "minimax_lens", "minimax", "success")])
    panel = ph.check_panel("r1", ["opus_lens", "minimax_lens"], db=db)
    assert "no_calls:opus_lens" in panel["problems"]
    assert "opus_lens" not in panel["served"]


# ── R2: the ledger wins; a sidecar never overwrites it ─────────────────────


def test_r2_ledger_wins_over_a_disagreeing_sidecar(tmp_path):
    run_dir = tmp_path / "run"
    _sidecar(run_dir, "opus_judge", served="glm")          # sidecar says glm
    db = _db(tmp_path, [("r1", "opus_lens", "opus", "success")])  # ledger says opus

    lanes = ph.served_lanes_from_sidecars(str(run_dir), ["opus_judge"])
    panel = ph.check_panel("r1", ["opus_lens"], db=db,
                           sidecar_lanes={"opus_lens": lanes["opus_judge"]})
    assert panel["served"]["opus_lens"] == ["opus"], "the ledger must not be overwritten"
    assert panel["families"]["opus_lens"] == ["anthropic"]


def test_r2_sidecar_never_merges_into_a_ledger_set(tmp_path):
    run_dir = tmp_path / "run"
    _sidecar(run_dir, "opus_judge", served="glm")
    db = _db(tmp_path, [("r1", "opus_lens", "minimax", "success")])
    lanes = ph.served_lanes_from_sidecars(str(run_dir), ["opus_judge"])
    panel = ph.check_panel("r1", ["opus_lens"], db=db,
                           sidecar_lanes={"opus_lens": lanes["opus_judge"]})
    assert panel["served"]["opus_lens"] == ["minimax"]


# ── R3: no ledger row and no sidecar is unchanged ──────────────────────────


def test_r3_no_ledger_and_no_sidecar_still_skips(tmp_path):
    """Skip-when-absent is preserved exactly: neither source knows the judge."""
    db = _db(tmp_path, [("other-run", "opus_lens", "opus", "success")])
    panel = ph.check_panel("r1", ["opus_lens"], db=db, sidecar_lanes={})
    assert panel["skipped"], panel
    assert panel["served"] == {}


def test_r3_a_sidecar_prevents_the_skip_for_a_markdown_only_run(tmp_path):
    """The case the feature exists for: no llm_calls rows at all, sidecars only."""
    db = _db(tmp_path, [])
    panel = ph.check_panel("r1", ["opus_lens"], db=db,
                           sidecar_lanes={"opus_lens": {"lane": "opus", "family": "anthropic"}})
    assert not panel["skipped"], panel
    assert panel["served"]["opus_lens"] == ["opus"]


# ── R4: the None path is byte-identical to the old signature ───────────────


def test_r4_none_sidecar_is_the_old_behaviour(tmp_path):
    db = _db(tmp_path, [("r1", "opus_lens", "opus", "success"),
                        ("r1", "minimax_lens", "minimax", "success")])
    without = ph.check_panel("r1", ["opus_lens", "minimax_lens"], db=db)
    with_none = ph.check_panel("r1", ["opus_lens", "minimax_lens"], db=db,
                               sidecar_lanes=None)
    assert without == with_none


def test_r4_skipped_path_is_untouched_by_sidecars(tmp_path):
    """An unreadable DB still skips, sidecars or not."""
    missing = str(tmp_path / "nope.db")
    plain = ph.check_panel("r1", ["opus_lens"], db=missing)
    with_side = ph.check_panel("r1", ["opus_lens"], db=missing,
                               sidecar_lanes={"opus_lens": {"lane": "glm", "family": "zai"}})
    assert plain["skipped"] and with_side["skipped"] == plain["skipped"]


# ── R5: same-family through sidecars is still caught ──────────────────────


def test_r5_two_judges_of_one_family_via_sidecars_still_fail(tmp_path):
    run_dir = tmp_path / "run"
    _sidecar(run_dir, "opus_judge", served="opus")
    _sidecar(run_dir, "minimax_judge", served="sonnet")   # both anthropic
    lanes = ph.served_lanes_from_sidecars(str(run_dir), ["opus_judge", "minimax_judge"])
    panel = ph.check_panel(
        "r1", ["opus_lens", "minimax_lens"], db=_db(tmp_path, []),
        sidecar_lanes={"opus_lens": lanes["opus_judge"],
                       "minimax_lens": lanes["minimax_judge"]},
    )
    assert any(p.startswith("same_family:") for p in panel["problems"]), panel["problems"]


def test_r5_foreign_models_decide_the_family(tmp_path):
    """An opus lane answered by a DeepSeek model is not the Anthropic family."""
    run_dir = tmp_path / "run"
    _sidecar(run_dir, "opus_judge", served="opus", models=["deepseek-v4-pro"],
             foreign=["deepseek-v4-pro"])
    lanes = ph.served_lanes_from_sidecars(str(run_dir), ["opus_judge"])
    assert lanes["opus_judge"]["family"] == "deepseek"


def test_sidecars_are_non_recursive_and_never_raise(tmp_path):
    run_dir = tmp_path / "run"
    nested = run_dir / "nested"
    _sidecar(nested, "opus_judge", served="opus")
    (run_dir / ".lane-broken.json").write_text("{not json", encoding="utf-8")
    assert ph.served_lanes_from_sidecars(str(run_dir), ["opus_judge", "broken"]) == {}
    assert ph.served_lanes_from_sidecars(str(tmp_path / "absent"), ["x"]) == {}
    assert ph.served_lanes_from_sidecars("", ["x"]) == {}

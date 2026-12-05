"""Unit tests for the execution-first candidate selection core (VF-K17a).

Pure tests: candidates are hand-built, no run directory is required except in
the ``load_candidate`` group. Each test pins one clause of the kickoff's
mechanism.
"""

from __future__ import annotations

import json
import random

import pytest

from mini_ork.verify.select import (
    SCHEMA,
    Candidate,
    discrimination_votes,
    load_candidate,
    rank,
    read_tolerant_json,
    required_levels,
)


def _cand(cid: str, **overrides) -> Candidate:
    fields = dict(
        id=cid,
        levels={},
        levels_required=(),
        independent=None,
        regressions=None,
        model_score=None,
        patch_lines=None,
    )
    fields.update(overrides)
    return Candidate(**fields)


def _ids(result: dict) -> list[str]:
    return [entry["id"] for entry in result["ranked"]]


def _dropped_ids(result: dict) -> list[str]:
    return [entry["id"] for entry in result["dropped"]]


def _write_json(path, payload) -> None:
    path.write_text(json.dumps(payload), encoding="utf-8")


# ---------------------------------------------------------------------------
# Dropping REFUTED candidates
# ---------------------------------------------------------------------------


def test_refuted_candidate_is_dropped_and_named():
    candidate = _cand("bad", levels={"preserve": "REFUTED"}, levels_required=("preserve",))
    result = rank([candidate])
    assert result["ranked"] == []
    assert _dropped_ids(result) == ["bad"]
    assert "preserve" in result["dropped"][0]["reason"].lower()
    assert result["decision"] == "none"


def test_refuted_level_outside_the_required_set_still_drops():
    candidate = _cand(
        "bad",
        levels={"target": "PROVEN", "contract": "REFUTED"},
        levels_required=("target",),
    )
    result = rank([candidate])
    assert _dropped_ids(result) == ["bad"]
    assert result["winner"] is None


def test_dropped_candidates_are_sorted_by_id():
    result = rank(
        [
            _cand("z", levels={"x": "REFUTED"}),
            _cand("a", levels={"x": "REFUTED"}),
        ]
    )
    assert _dropped_ids(result) == ["a", "z"]


# ---------------------------------------------------------------------------
# One test per ranking key component
# ---------------------------------------------------------------------------


def test_proven_required_level_count_is_the_first_key():
    more = _cand(
        "a",
        levels={"x": "PROVEN", "y": "PROVEN"},
        levels_required=("x", "y"),
        independent="fail",
        regressions=9,
        model_score=0.0,
        patch_lines=999,
    )
    fewer = _cand(
        "b",
        levels={"x": "PROVEN"},
        levels_required=("x",),
        independent="pass",
        regressions=0,
        model_score=1.0,
        patch_lines=1,
    )
    assert _ids(rank([fewer, more])) == ["a", "b"]


def test_independent_check_decides_after_the_level_count_ties():
    passing = _cand("a", levels={"x": "PROVEN"}, levels_required=("x",), independent="pass")
    unknown = _cand("c", levels={"x": "PROVEN"}, levels_required=("x",), independent=None)
    failing = _cand("b", levels={"x": "PROVEN"}, levels_required=("x",), independent="fail")
    assert _ids(rank([failing, unknown, passing])) == ["a", "c", "b"]


def test_unmeasured_and_absent_independent_tie_together():
    unmeasured = _cand("a", levels={"x": "PROVEN"}, levels_required=("x",), independent="unmeasured")
    absent = _cand("b", levels={"x": "PROVEN"}, levels_required=("x",), independent=None)
    # Same tier: the id tie-break decides, not a spurious separation.
    assert _ids(rank([absent, unmeasured])) == ["a", "b"]


def test_fewer_regressions_wins_after_the_earlier_keys_tie():
    clean = _cand("a", levels={"x": "PROVEN"}, levels_required=("x",), regressions=0)
    broken = _cand("b", levels={"x": "PROVEN"}, levels_required=("x",), regressions=3)
    assert _ids(rank([broken, clean])) == ["a", "b"]


def test_discrimination_votes_decide_before_the_model_score():
    winner = _cand("a", levels={"x": "PROVEN"}, levels_required=("x",), model_score=0.1)
    loser = _cand("b", levels={"x": "PROVEN"}, levels_required=("x",), model_score=0.9)
    matrix = {
        "sep": {"a": "passed", "b": "failed"},
        "same": {"a": "passed", "b": "passed"},
    }
    result = rank([loser, winner], matrix=matrix)
    assert _ids(result) == ["a", "b"]
    assert result["discriminating_tests"] == 1
    assert result["distinguishability"] == pytest.approx(0.5)


def test_model_score_decides_after_the_earlier_keys_tie():
    higher = _cand("a", levels={"x": "PROVEN"}, levels_required=("x",), model_score=0.9)
    lower = _cand("b", levels={"x": "PROVEN"}, levels_required=("x",), model_score=0.1)
    assert _ids(rank([lower, higher])) == ["a", "b"]


def test_smaller_patch_decides_after_the_earlier_keys_tie():
    small = _cand("a", levels={"x": "PROVEN"}, levels_required=("x",), patch_lines=1)
    large = _cand("b", levels={"x": "PROVEN"}, levels_required=("x",), patch_lines=90)
    assert _ids(rank([large, small])) == ["a", "b"]


def test_id_breaks_a_full_tie_deterministically():
    first = _cand("a", levels={"x": "PROVEN"}, levels_required=("x",))
    second = _cand("b", levels={"x": "PROVEN"}, levels_required=("x",))
    assert _ids(rank([second, first])) == ["a", "b"]
    assert _ids(rank([first, second])) == ["a", "b"]


# ---------------------------------------------------------------------------
# None ordering for the numeric keys
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("field", "known"),
    [("regressions", 0), ("model_score", 0.5), ("patch_lines", 10)],
)
def test_unknown_numeric_evidence_ranks_after_known_evidence(field, known):
    unknown = _cand("a", levels={"x": "PROVEN"}, levels_required=("x",))
    known_candidate = _cand("b", levels={"x": "PROVEN"}, levels_required=("x",), **{field: known})
    assert _ids(rank([unknown, known_candidate])) == ["b", "a"]


def test_model_score_never_beats_more_proven_required_levels():
    proven = _cand(
        "a",
        levels={"x": "PROVEN", "y": "PROVEN"},
        levels_required=("x", "y"),
        model_score=0.0,
    )
    scored = _cand(
        "b",
        levels={"x": "PROVEN"},
        levels_required=("x",),
        model_score=0.99,
    )
    assert _ids(rank([scored, proven])) == ["a", "b"]


# ---------------------------------------------------------------------------
# The publish bar
# ---------------------------------------------------------------------------


def test_publish_requires_every_required_level_proven():
    winner = _cand(
        "a", levels={"target": "PROVEN", "preserve": "PROVEN"},
        levels_required=("target", "preserve"),
    )
    result = rank([winner])
    assert result["decision"] == "publish"
    assert result["winner"] == "a"


def test_withhold_when_a_required_level_is_not_proven():
    winner = _cand(
        "a", levels={"target": "PROVEN", "preserve": "UNVERIFIED"},
        levels_required=("target", "preserve"),
    )
    assert rank([winner])["decision"] == "withhold"


def test_none_when_every_candidate_is_refuted():
    result = rank(
        [
            _cand("a", levels={"target": "REFUTED"}),
            _cand("b", levels={"target": "REFUTED"}),
        ]
    )
    assert result["decision"] == "none"
    assert result["winner"] is None
    assert result["ranked"] == []


def test_empty_required_set_cannot_publish():
    result = rank([_cand("a", levels={}, levels_required=())])
    assert result["winner"] == "a"
    assert result["decision"] == "withhold"


def test_empty_required_set_falls_back_to_non_na_levels():
    proven = _cand("a", levels={"target": "PROVEN", "optional": "n/a"}, levels_required=())
    assert required_levels(proven) == ("target",)
    assert rank([proven])["decision"] == "publish"

    unproven = _cand("b", levels={"target": "UNVERIFIED"}, levels_required=())
    assert rank([unproven])["decision"] == "withhold"


def test_decision_is_none_for_an_empty_candidate_field():
    result = rank([])
    assert result["decision"] == "none"
    assert result["ranked"] == []
    assert result["dropped"] == []


# ---------------------------------------------------------------------------
# discrimination_votes / distinguishability
# ---------------------------------------------------------------------------


def test_discrimination_votes_count_only_discriminating_tests():
    matrix = {
        "t1": {"a": "passed", "b": "failed"},
        "t2": {"a": "passed", "b": "passed"},
    }
    votes = discrimination_votes(matrix, ["a", "b"])
    assert votes["a"] == 1
    assert votes.get("b", 0) == 0


def test_discrimination_ignores_statuses_other_than_passed_or_failed():
    matrix = {
        "t1": {"a": "passed", "b": "skipped"},
        "t2": {"a": "passed", "b": "failed"},
        "t3": {"a": "skipped", "b": "skipped"},
    }
    votes = discrimination_votes(matrix, ["a", "b"])
    assert votes["a"] == 1
    assert votes["b"] == 0

    mixed = discrimination_votes(
        {"t1": {"a": "passed", "b": "failed", "c": "skipped"}}, ["a", "b", "c"]
    )
    assert mixed == {"a": 1, "b": 0, "c": 0}


def test_distinguishability_is_the_discriminating_fraction():
    matrix = {
        "t1": {"a": "passed", "b": "failed"},
        "t2": {"a": "passed", "b": "passed"},
    }
    result = rank([_cand("a"), _cand("b")], matrix=matrix)
    assert result["discriminating_tests"] == 1
    assert result["distinguishability"] == pytest.approx(0.5)


def test_distinguishability_is_none_without_a_matrix():
    assert rank([_cand("a"), _cand("b")])["distinguishability"] is None


def test_rank_is_deterministic_under_shuffling():
    candidates = [
        _cand("a", levels={"x": "PROVEN"}, levels_required=("x",), independent="pass"),
        _cand(
            "b", levels={"x": "PROVEN"}, levels_required=("x",), independent="pass",
            model_score=0.9, patch_lines=40,
        ),
        _cand("c", levels={"x": "REFUTED"}, levels_required=("x",)),
        _cand("d", levels={"x": "PROVEN"}, levels_required=("x",), regressions=2),
        _cand("e", levels={"x": "PROVEN"}, levels_required=("x",), independent="fail"),
    ]
    matrix = {"t1": {"a": "passed", "b": "failed", "d": "passed", "e": "failed"}}
    baseline = rank(candidates, matrix=matrix)
    shuffler = random.Random(7)
    for _ in range(5):
        shuffled = list(candidates)
        shuffler.shuffle(shuffled)
        result = rank(shuffled, matrix=matrix)
        assert _ids(result) == _ids(baseline)
        assert result["decision"] == baseline["decision"]
        assert result["dropped"] == baseline["dropped"]
        assert result["discriminating_tests"] == baseline["discriminating_tests"]
        assert result["distinguishability"] == baseline["distinguishability"]


# ---------------------------------------------------------------------------
# Result shape
# ---------------------------------------------------------------------------


def test_result_carries_the_declared_keys_and_schema():
    result = rank([_cand("a", levels={"x": "PROVEN"}, levels_required=("x",))])
    assert result["schema"] == SCHEMA
    assert {
        "schema",
        "decision",
        "winner",
        "ranked",
        "dropped",
        "discriminating_tests",
        "distinguishability",
    } <= set(result)
    entry = result["ranked"][0]
    assert set(entry) == {"id", "key", "why"}
    assert isinstance(entry["key"], list)
    assert entry["why"].strip()


def test_why_names_the_id_tie_break_for_identical_candidates():
    result = rank(
        [
            _cand("a", levels={"x": "PROVEN"}, levels_required=("x",)),
            _cand("b", levels={"x": "PROVEN"}, levels_required=("x",)),
        ]
    )
    assert "id" in result["ranked"][0]["why"].lower()
    assert result["ranked"][1]["why"].strip()


def test_why_names_the_first_separating_component():
    result = rank(
        [
            _cand("a", levels={"x": "PROVEN"}, levels_required=("x",), independent="pass"),
            _cand("b", levels={"x": "PROVEN"}, levels_required=("x",), independent="fail"),
        ]
    )
    assert "independent" in result["ranked"][0]["why"].lower()


# ---------------------------------------------------------------------------
# read_tolerant_json
# ---------------------------------------------------------------------------


def test_read_tolerant_json_skips_leading_log_lines(tmp_path):
    path = tmp_path / "verifier_test.json"
    path.write_text(
        "[test] cmd: python3 -m pytest -q tests/unit\n"
        "[test] exit: 0\n"
        '{"status": "passed", "count": 3}\n',
        encoding="utf-8",
    )
    assert read_tolerant_json(str(path)) == {"status": "passed", "count": 3}


def test_read_tolerant_json_takes_the_last_json_object_line(tmp_path):
    path = tmp_path / "verifier_test.json"
    path.write_text(
        '{"status": "running"}\n{"status": "passed"}\n',
        encoding="utf-8",
    )
    assert read_tolerant_json(str(path)) == {"status": "passed"}


def test_read_tolerant_json_reads_a_pretty_printed_document(tmp_path):
    path = tmp_path / "verdict.json"
    path.write_text(json.dumps({"levels": {"target": "PROVEN"}}, indent=2), encoding="utf-8")
    assert read_tolerant_json(str(path)) == {"levels": {"target": "PROVEN"}}


def test_read_tolerant_json_returns_none_for_garbage(tmp_path):
    path = tmp_path / "verifier_test.json"
    path.write_text("not json at all\n{oops\n", encoding="utf-8")
    assert read_tolerant_json(str(path)) is None


def test_read_tolerant_json_returns_none_for_a_missing_file(tmp_path):
    assert read_tolerant_json(str(tmp_path / "absent.json")) is None


# ---------------------------------------------------------------------------
# required_levels
# ---------------------------------------------------------------------------


def test_required_levels_prefers_the_declared_set():
    candidate = _cand(
        "a",
        levels={"target": "PROVEN", "contract": "UNVERIFIED"},
        levels_required=("target",),
    )
    assert required_levels(candidate) == ("target",)


# ---------------------------------------------------------------------------
# load_candidate
# ---------------------------------------------------------------------------


def test_load_candidate_prefers_run_verdict_over_verdict(tmp_path):
    _write_json(
        tmp_path / "run-verdict.json",
        {"levels": {"target": "PROVEN"}, "levels_required": ["target"]},
    )
    _write_json(tmp_path / "verdict.json", {"levels": {"target": "UNVERIFIED"}})
    candidate = load_candidate(str(tmp_path))
    assert candidate.levels == {"target": "PROVEN"}
    assert candidate.levels_required == ("target",)


def test_load_candidate_falls_back_to_verdict_json(tmp_path):
    _write_json(
        tmp_path / "verdict.json",
        {"levels": {"target": "PROVEN"}, "levels_required": []},
    )
    assert load_candidate(str(tmp_path)).levels == {"target": "PROVEN"}


def test_load_candidate_degrades_on_an_unreadable_verdict(tmp_path):
    (tmp_path / "verdict.json").write_text("verdict: not json\n", encoding="utf-8")
    candidate = load_candidate(str(tmp_path))
    assert candidate.levels == {}
    assert candidate.levels_required == ()


def test_load_candidate_maps_the_discrimination_slot(tmp_path):
    cases = [
        ({"verdict": "REFUTED", "reason": "check fails on the patch"}, "fail"),
        (
            {"verdict": None, "reason": "check fails on base and passes on the patch"},
            "pass",
        ),
        ({"state": "disabled", "reason": "not run"}, "unmeasured"),
        ({"reason": "something else"}, None),
    ]
    for slot, expected in cases:
        _write_json(tmp_path / "certify_terms.json", {"discrimination": slot})
        assert load_candidate(str(tmp_path)).independent == expected


def test_load_candidate_ignores_other_certify_slots(tmp_path):
    _write_json(tmp_path / "certify_terms.json", {"other": {"verdict": "REFUTED"}})
    assert load_candidate(str(tmp_path)).independent is None


def test_load_candidate_never_raises_on_non_utf8_artifacts(tmp_path):
    # A diff against a latin-1 source file can carry a non-UTF-8 byte; the
    # verdict beside it must still degrade to empty levels, not abort the
    # ranking with a UnicodeDecodeError.
    (tmp_path / "verdict.json").write_bytes(b'\xff{"levels": {"target": "PROVEN"}}\n')
    (tmp_path / "certify_terms.json").write_bytes(b"\xff\xfe")
    (tmp_path / "framework-edit.diff").write_bytes(
        b"--- a/x\n"
        b"+++ b/x\n"
        b"@@ -1,1 +1,1 @@\n"
        b"-caf\xe9\n"
        b"+caf\xe9!\n"
    )
    candidate = load_candidate(str(tmp_path))
    assert candidate.levels == {}
    assert candidate.levels_required == ()
    assert candidate.independent is None
    assert candidate.patch_lines == 2


def test_load_candidate_reads_regressions_and_model_score(tmp_path):
    _write_json(tmp_path / "regressions.json", {"new_failures": [{"test": 1}, {"test": 2}]})
    _write_json(tmp_path / "model-score.json", {"score": 0.75})
    candidate = load_candidate(str(tmp_path))
    assert candidate.regressions == 2
    assert candidate.model_score == 0.75


def test_load_candidate_numeric_evidence_is_none_when_absent(tmp_path):
    candidate = load_candidate(str(tmp_path))
    assert candidate.regressions is None
    assert candidate.model_score is None


@pytest.mark.parametrize("raw", ["NaN", "Infinity", "-Infinity"])
def test_load_candidate_treats_a_non_finite_model_score_as_unknown(tmp_path, raw):
    # json.loads accepts these tokens; the loader must not smuggle a value
    # that breaks the sort's total order into Candidate.
    (tmp_path / "model-score.json").write_text(f'{{"score": {raw}}}', encoding="utf-8")
    assert load_candidate(str(tmp_path)).model_score is None


def test_load_candidate_treats_a_huge_integer_model_score_as_unknown(tmp_path):
    # json.loads yields an unbounded int; float() on it raises OverflowError,
    # which must not escape load_candidate's never-raise contract.
    (tmp_path / "model-score.json").write_text(
        '{"score": 1' + "0" * 400 + "}", encoding="utf-8"
    )
    assert load_candidate(str(tmp_path)).model_score is None


def test_rank_is_deterministic_with_non_finite_scores():
    candidates = [
        _cand("a", levels={"x": "PROVEN"}, levels_required=("x",), model_score=float("nan")),
        _cand("b", levels={"x": "PROVEN"}, levels_required=("x",), model_score=float("inf")),
        _cand("c", levels={"x": "PROVEN"}, levels_required=("x",), model_score=0.5),
    ]
    baseline = [entry["id"] for entry in rank(candidates)["ranked"]]
    # The finite score wins; the two non-finite ones fall back to the id key.
    assert baseline == ["c", "a", "b"]
    for shuffled in ([candidates[2], candidates[0], candidates[1]], list(reversed(candidates))):
        result = rank(shuffled)
        assert [entry["id"] for entry in result["ranked"]] == baseline
    # Non-finite scores are reported as unknown, so the document stays JSON.
    keys = {entry["id"]: entry["key"][4] for entry in rank(candidates)["ranked"]}
    assert keys["a"] is None and keys["b"] is None
    json.dumps(rank(candidates), allow_nan=False)


def test_load_candidate_counts_patch_lines_without_headers(tmp_path):
    (tmp_path / "framework-edit.diff").write_text(
        "--- a/mini_ork/verify/select.py\n"
        "+++ b/mini_ork/verify/select.py\n"
        "@@ -1,2 +1,3 @@\n"
        "-old line\n"
        "+new line\n"
        "+another line\n"
        " context\n",
        encoding="utf-8",
    )
    assert load_candidate(str(tmp_path)).patch_lines == 3


def test_patch_lines_counts_header_lookalikes_inside_a_hunk(tmp_path):
    # Removed YAML "---" renders as "----", a removed SQL "-- comment" as
    # "--- comment", and an added "++i" as "+++i": all are content, not file
    # headers, and all must count toward the patch size.
    (tmp_path / "framework-edit.diff").write_text(
        "--- a/query.sql\n"
        "+++ b/query.sql\n"
        "@@ -1,4 +1,4 @@\n"
        " a\n"
        "--- comment\n"
        "----\n"
        "+++i\n"
        "+---\n"
        " x\n",
        encoding="utf-8",
    )
    assert load_candidate(str(tmp_path)).patch_lines == 4


def test_load_candidate_uses_the_first_existing_patch_file(tmp_path):
    (tmp_path / "framework-edit.diff").write_text("+one\n+two\n", encoding="utf-8")
    (tmp_path / "candidate.diff").write_text("+only\n", encoding="utf-8")
    assert load_candidate(str(tmp_path)).patch_lines == 2


def test_load_candidate_patch_lines_is_none_without_a_patch(tmp_path):
    assert load_candidate(str(tmp_path)).patch_lines is None


def test_load_candidate_id_defaults_to_the_directory_basename(tmp_path):
    run_dir = tmp_path / "cand-alpha"
    run_dir.mkdir()
    assert load_candidate(str(run_dir)).id == "cand-alpha"
    assert load_candidate(str(run_dir), cid="chosen").id == "chosen"


def test_load_candidate_on_an_empty_directory_yields_the_empty_candidate(tmp_path):
    candidate = load_candidate(str(tmp_path))
    assert candidate.levels == {}
    assert candidate.levels_required == ()
    assert candidate.independent is None
    assert candidate.regressions is None
    assert candidate.model_score is None
    assert candidate.patch_lines is None

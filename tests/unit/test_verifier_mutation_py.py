"""Unit tests for the verifier mutation-discrimination suite.

Covers the nine kickoff scenarios: the six named mutations, kill-rate
scoring (including UNVERIFIED abstentions and an unproven baseline),
admission thresholds, catalog gating, certificate digest stability, and
sidecar persistence.
"""
from __future__ import annotations

import copy
import hashlib
import json
import os
from dataclasses import dataclass
from pathlib import Path

import pytest

from mini_ork.certify import certificate
from mini_ork.gates import verifier_mutation
from mini_ork.verify import catalog

PROVEN = "PROVEN"
REFUTED = "REFUTED"
UNVERIFIED = "UNVERIFIED"

RICH = {
    "surface": "api",
    "target": "http://example.test/api",
    "expect_status": [200],
    "expect_body": {"name": "alpha", "count": 3, "ok": True, "tags": ["a", "b"]},
}


@dataclass
class _Verdict:
    status: str


def _verdict(status: str) -> _Verdict:
    return _Verdict(status)


def _changed_top_level_keys(original: dict, mutant: dict) -> set:
    keys = set(original) | set(mutant)
    return {k for k in keys if original.get(k) != mutant.get(k)}


def _home(monkeypatch, tmp_path):
    """Point MINI_ORK_HOME at a throwaway dir so sidecars stay out of the tree."""
    home = tmp_path / "home"
    monkeypatch.setenv("MINI_ORK_HOME", str(home))
    return home


# --------------------------------------------------------------------------- #
# 1. mutations: exactly one defect, deep copy, ValueError when N/A
# --------------------------------------------------------------------------- #


def test_each_mutation_changes_exactly_one_field_and_deep_copies():
    snapshot = copy.deepcopy(RICH)
    for name in verifier_mutation.MUTATIONS:
        mutant = verifier_mutation.mutate(RICH, name)
        assert isinstance(mutant, dict), name
        assert mutant != RICH, name
        assert mutant is not RICH, name
        changed = _changed_top_level_keys(RICH, mutant)
        assert len(changed) == 1, (name, changed)
        assert changed <= {"expect_body", "expect_status"}, (name, changed)
        # deep copy: the mutated container is a fresh object
        (key,) = changed
        assert mutant[key] is not RICH[key], name
        # nested mutable containers never alias the original
        assert mutant["expect_body"] is not RICH["expect_body"], name
        assert mutant["expect_body"]["tags"] is not RICH["expect_body"]["tags"], name
        assert RICH == snapshot, name


def test_mutation_shapes_match_the_kickoff():
    assert verifier_mutation.mutate(RICH, "value_flip")["expect_body"]["name"] != "alpha"
    assert verifier_mutation.mutate(RICH, "field_drop")["expect_body"] == {
        "count": 3,
        "ok": True,
        "tags": ["a", "b"],
    }
    assert verifier_mutation.mutate(RICH, "type_swap")["expect_body"]["name"] == 0
    assert verifier_mutation.mutate(RICH, "list_reorder")["expect_body"]["tags"] == ["b", "a"]
    assert verifier_mutation.mutate(RICH, "truncate_string")["expect_body"]["name"] == "alph"
    assert verifier_mutation.mutate(RICH, "status_swap")["expect_status"] == [500]


def test_value_flip_flips_bools_numbers_and_falls_back_to_visible():
    assert verifier_mutation.mutate({"expect_body": {"ok": True}}, "value_flip")["expect_body"][
        "ok"
    ] is False
    assert verifier_mutation.mutate({"expect_body": {"n": 3}}, "value_flip")["expect_body"]["n"] == -3
    visible = verifier_mutation.mutate(
        {"expect_body": {}, "expect_visible": ["Save", "Cancel"]}, "value_flip"
    )["expect_visible"]
    assert visible[0] != "Save" and visible[1] == "Cancel"


def test_type_swap_covers_each_declared_case():
    cases = [
        ({"s": "x"}, lambda v: isinstance(v, int) and not isinstance(v, bool)),
        ({"n": 3}, lambda v: isinstance(v, str)),
        ({"b": True}, lambda v: isinstance(v, str) and v.lower() == "false"),
        ({"l": [1, 2]}, lambda v: isinstance(v, dict)),
    ]
    for original, check in cases:
        (key,) = original
        mutant = verifier_mutation.mutate({"expect_body": dict(original)}, "type_swap")
        assert check(mutant["expect_body"][key]), (key, mutant)


def test_field_drop_falls_back_to_required_schema_field():
    mutant = verifier_mutation.mutate(
        {"expect_body": {}, "expect_json_schema": {"required": ["a", "b"]}}, "field_drop"
    )
    assert mutant["expect_json_schema"]["required"] == ["b"]


@pytest.mark.parametrize(
    "observable, mutation",
    [
        ({"expect_body": {"tags": ["a"]}}, "value_flip"),
        ({"expect_body": {}}, "value_flip"),
        ({"expect_body": {}}, "field_drop"),
        ({"expect_body": {}}, "type_swap"),
        ({"expect_body": {"n": 3}}, "list_reorder"),
        ({"expect_body": {"n": 3}}, "truncate_string"),
        ({"expect_body": {"s": ""}}, "truncate_string"),
        ({"expect_body": {"n": 3}}, "status_swap"),
        (RICH, "no_such_mutation"),
    ],
)
def test_inapplicable_mutation_raises_value_error_naming_it(observable, mutation):
    with pytest.raises(ValueError, match=mutation):
        verifier_mutation.mutate(observable, mutation)


# --------------------------------------------------------------------------- #
# 2-3. kill rate: lenient runner 0.0, strict runner 1.0
# --------------------------------------------------------------------------- #


def test_lenient_runner_scores_zero():
    result = verifier_mutation.score(RICH, runner=lambda obs: _verdict(PROVEN))
    assert result["measured"] is True
    assert result["kill_score"] == 0.0
    assert result["killed"] == 0
    assert result["survived"] == 6
    assert result["abstained"] == 0
    assert {entry["name"] for entry in result["mutations"]} == set(verifier_mutation.MUTATIONS)


def test_strict_runner_scores_one():
    def strict_runner(observable):
        return _verdict(PROVEN if observable == RICH else REFUTED)

    result = verifier_mutation.score(RICH, runner=strict_runner)
    assert result["measured"] is True
    assert result["kill_score"] == 1.0
    assert result["killed"] == 6
    assert result["survived"] == 0
    assert result["abstained"] == 0


# --------------------------------------------------------------------------- #
# 4. UNVERIFIED is an abstention, never a kill
# --------------------------------------------------------------------------- #


def _mixed_runner(observable):
    if observable == RICH:
        return _verdict(PROVEN)
    if observable.get("expect_status") != RICH["expect_status"]:
        return _verdict(REFUTED)
    body = observable.get("expect_body") or {}
    if "name" not in body:
        return _verdict(REFUTED)
    name = body["name"]
    if name == "alpha":
        return _verdict(PROVEN)
    if isinstance(name, bool):
        return _verdict(PROVEN)
    if isinstance(name, int):
        return _verdict(PROVEN)
    if name == "alph":
        return _verdict(UNVERIFIED)
    return _verdict(UNVERIFIED)


def test_unverified_is_abstained_and_excluded_from_denominator():
    result = verifier_mutation.score(RICH, runner=_mixed_runner)
    assert result["measured"] is True
    assert result["killed"] == 2
    assert result["survived"] == 2
    assert result["abstained"] == 2
    assert result["kill_score"] == 0.5
    assert result["kill_score"] == result["killed"] / (result["killed"] + result["survived"])


def test_all_mutations_abstaining_does_not_crash():
    result = verifier_mutation.score(
        RICH, runner=lambda obs: _verdict(PROVEN if obs == RICH else UNVERIFIED)
    )
    assert result["killed"] == 0
    assert result["survived"] == 0
    assert result["abstained"] == 6
    assert result["kill_score"] is None
    # No kill score exists, so this is not a measurement. Saying "measured"
    # here would publish a null score as a result and ``admit(None)`` is True.
    assert result["measured"] is False


def test_observable_no_mutation_applies_is_unmeasured():
    """A function-surface observable has no body/status field to corrupt."""
    result = verifier_mutation.score({"surface": "function"},
                                     runner=lambda obs: _verdict(PROVEN))
    assert result["total"] == 0
    assert result["kill_score"] is None
    assert result["measured"] is False


# --------------------------------------------------------------------------- #
# 5. baseline not proven -> unmeasured
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize("status", [REFUTED, UNVERIFIED])
def test_unproven_baseline_is_unmeasured(status):
    result = verifier_mutation.score(RICH, runner=lambda obs: _verdict(status))
    assert result["measured"] is False
    assert result["kill_score"] is None
    assert "baseline" in result["reason"].lower()


# --------------------------------------------------------------------------- #
# 6. admit()
# --------------------------------------------------------------------------- #


def test_admit_none_true_and_default_floor(monkeypatch):
    monkeypatch.delenv("MO_VERIFIER_MUTATION_MIN", raising=False)
    assert verifier_mutation.admit(None) is True
    assert verifier_mutation.admit(0.79) is False
    assert verifier_mutation.admit(0.8) is True


def test_admit_env_threshold(monkeypatch):
    monkeypatch.setenv("MO_VERIFIER_MUTATION_MIN", "0.5")
    assert verifier_mutation.admit(0.6) is True
    assert verifier_mutation.admit(0.3) is False


def test_admit_explicit_min_kill_wins(monkeypatch):
    monkeypatch.delenv("MO_VERIFIER_MUTATION_MIN", raising=False)
    assert verifier_mutation.admit(0.85, min_kill=0.9) is False
    assert verifier_mutation.admit(0.9, min_kill=0.9) is True


# --------------------------------------------------------------------------- #
# 7. rank_verifiers admission gate
# --------------------------------------------------------------------------- #


def _cards(tmp_path):
    low = catalog.VerifierCard(
        name="low",
        kind="behavioral",
        surface="api",
        cost=1.0,
        stats=catalog.VerifierStats(0.5, 0.5, 0.0, 5),
        source=str(tmp_path / "low.card.yaml"),
    )
    unscored = catalog.VerifierCard(
        name="unscored",
        kind="behavioral",
        surface="api",
        cost=1.0,
        stats=catalog.VerifierStats(0.9, 0.9, 0.0, 5),
        source=str(tmp_path / "unscored.card.yaml"),
    )
    return low, unscored


_LOW_RESULT = {"kill_score": 0.2, "killed": 1, "survived": 4, "abstained": 0, "measured": True}


def _names(cards):
    return [card.name for card in cards]


def test_rank_verifiers_drops_low_score_keeps_unscored(tmp_path, monkeypatch):
    monkeypatch.setenv("MO_VERIFIER_MUTATION", "1")
    monkeypatch.delenv("MO_VERIFIER_MUTATION_MIN", raising=False)
    low, unscored = _cards(tmp_path)
    _home(monkeypatch, tmp_path)
    verifier_mutation.write_score(low.source, _LOW_RESULT)
    assert _names(catalog.rank_verifiers([low, unscored])) == ["unscored"]


def test_rank_verifiers_knob_off_keeps_both(tmp_path, monkeypatch):
    monkeypatch.delenv("MO_VERIFIER_MUTATION_MIN", raising=False)
    low, unscored = _cards(tmp_path)
    _home(monkeypatch, tmp_path)
    verifier_mutation.write_score(low.source, _LOW_RESULT)
    for off in ("0", "off"):
        monkeypatch.setenv("MO_VERIFIER_MUTATION", off)
        assert _names(catalog.rank_verifiers([low, unscored])) == ["unscored", "low"]


def test_rank_verifiers_supplied_scores_beat_sidecar(tmp_path, monkeypatch):
    monkeypatch.setenv("MO_VERIFIER_MUTATION", "1")
    monkeypatch.delenv("MO_VERIFIER_MUTATION_MIN", raising=False)
    low, unscored = _cards(tmp_path)
    _home(monkeypatch, tmp_path)
    verifier_mutation.write_score(low.source, _LOW_RESULT)

    assert _names(catalog.rank_verifiers([low, unscored], mutation_scores={"low": 0.9})) == [
        "unscored",
        "low",
    ]
    assert _names(catalog.rank_verifiers([low, unscored], mutation_scores={"low": 0.2})) == [
        "unscored"
    ]
    # an empty mapping was still supplied: no sidecar reads
    assert _names(catalog.rank_verifiers([low, unscored], mutation_scores={})) == [
        "unscored",
        "low",
    ]
    assert _names(catalog.rank_verifiers([low, unscored], mutation_scores={"low": None})) == [
        "unscored",
        "low",
    ]


# --------------------------------------------------------------------------- #
# 8. certificate: byte-identical without the score, sealed with it
# --------------------------------------------------------------------------- #

CERT_KWARGS = dict(
    verdict="PROVEN",
    reason="every declared check held",
    repo_path="/tmp/repo",
    remote=None,
    base_sha="0f" * 20,
    head_sha="1e" * 20,
    patch_text="--- a/foo.py\n+++ b/foo.py\n@@ -1 +1 @@\n-old\n+new\n",
    issue_text="The verifier never rejects a subtly wrong artifact.",
    oracle_method="metamorphic",
    mr_n=3,
    proven_bar=0.8,
    model="oracle-m",
    image="img:tag",
    poc_plus=None,
    mr_pass_rate=0.9,
    invariants=["inv-1"],
    cost_usd=1.5,
    llm_calls=7,
    duration_s=12.5,
)


def _digest_of(base: dict) -> str:
    canonical = json.dumps(base, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def test_certificate_without_score_is_byte_identical_to_prechange_shape():
    cert = certificate.build_certificate(**CERT_KWARGS)
    assert "mutation_kill_score" not in json.dumps(cert)
    base = {key: value for key, value in cert.items() if key != "digest"}
    assert cert["digest"] == _digest_of(base)

    cert_none = certificate.build_certificate(**CERT_KWARGS, mutation_kill_score=None)
    assert "mutation_kill_score" not in json.dumps(cert_none)


def test_certificate_with_kill_score_adds_key_and_changes_digest():
    plain = certificate.build_certificate(**CERT_KWARGS)
    scored = certificate.build_certificate(**CERT_KWARGS, mutation_kill_score=0.9)
    assert scored["method"]["mutation_kill_score"] == 0.9
    base = {key: value for key, value in scored.items() if key != "digest"}
    assert scored["digest"] == _digest_of(base)

    # same inputs apart from id/issued_at: the score is the only difference
    plain_base = {key: value for key, value in plain.items() if key != "digest"}
    same_inputs = {**plain_base, "id": scored["id"], "issued_at": scored["issued_at"]}
    with_key = copy.deepcopy(same_inputs)
    with_key["method"]["mutation_kill_score"] = 0.9
    assert scored["digest"] != _digest_of(same_inputs)
    assert scored["digest"] == _digest_of(with_key)


# --------------------------------------------------------------------------- #
# 9. sidecar round-trip and corrupt input
# --------------------------------------------------------------------------- #


def test_sidecar_round_trip(tmp_path, monkeypatch):
    _home(monkeypatch, tmp_path)
    card = str(tmp_path / "verifier.card.yaml")
    result = verifier_mutation.score(RICH, runner=lambda obs: _verdict(PROVEN))
    sidecar = verifier_mutation.write_score(card, result)
    assert sidecar == verifier_mutation.sidecar_path(card)
    data = json.loads(Path(sidecar).read_text(encoding="utf-8"))
    for key in ("state", "kill_score", "killed", "survived", "abstained", "measured_at"):
        assert key in data, key
    assert data["state"] == "measured"
    assert verifier_mutation.read_score(card) == 0.0


def test_sidecar_latest_write_wins(tmp_path, monkeypatch):
    _home(monkeypatch, tmp_path)
    card = str(tmp_path / "c.card.yaml")
    verifier_mutation.write_score(card, {"kill_score": 0.75, "killed": 3, "survived": 1})
    verifier_mutation.write_score(card, {"kill_score": 0.4, "killed": 2, "survived": 3})
    assert verifier_mutation.read_score(card) == 0.4


def test_sidecar_missing_or_corrupt_returns_none(tmp_path, monkeypatch):
    _home(monkeypatch, tmp_path)
    card = str(tmp_path / "missing.card.yaml")
    assert verifier_mutation.read_score(card) is None
    corrupt = verifier_mutation.sidecar_path(card)
    assert corrupt is not None
    Path(corrupt).parent.mkdir(parents=True, exist_ok=True)
    Path(corrupt).write_text("{not json at all", encoding="utf-8")
    assert verifier_mutation.read_score(card) is None


def test_sidecar_unmeasured_stays_none(tmp_path, monkeypatch):
    _home(monkeypatch, tmp_path)
    card = str(tmp_path / "u.card.yaml")
    verifier_mutation.write_score(
        card,
        {"kill_score": None, "killed": 0, "survived": 0, "abstained": 0, "measured": False},
    )
    assert verifier_mutation.read_score(card) is None


# --------------------------------------------------------------------------- #
# 9b. relocation: the sidecar lives under MINI_ORK_HOME, never beside the card
# --------------------------------------------------------------------------- #


def test_sidecar_path_hashes_the_absolute_card_path_and_the_basename(tmp_path, monkeypatch):
    _home(monkeypatch, tmp_path)
    card = str(tmp_path / "verifiers" / "thing.card.yaml")
    Path(card).parent.mkdir(parents=True, exist_ok=True)
    digest = hashlib.sha256(os.path.abspath(card).encode("utf-8")).hexdigest()[:16]
    expected = os.path.join(
        str(tmp_path / "home"),
        "verifier-mutation",
        f"{digest}-{os.path.basename(card)}.json",
    )
    assert verifier_mutation.sidecar_path(card) == expected
    # A relative path resolves to the same absolute-path hash.
    monkeypatch.chdir(str(tmp_path))
    assert verifier_mutation.sidecar_path(
        os.path.join("verifiers", "thing.card.yaml")
    ) == expected


def test_write_score_writes_under_home_and_leaves_the_card_directory_alone(
        tmp_path, monkeypatch):
    _home(monkeypatch, tmp_path)
    card_dir = tmp_path / "verifiers"
    card_dir.mkdir()
    card = str(card_dir / "thing.card.yaml")
    Path(card).write_text("verifier: thing\n", encoding="utf-8")

    written = verifier_mutation.write_score(card, _LOW_RESULT)

    assert written == verifier_mutation.sidecar_path(card)
    assert Path(written).parent == tmp_path / "home" / "verifier-mutation"
    assert sorted(p.name for p in card_dir.iterdir()) == ["thing.card.yaml"]


def test_read_score_falls_back_to_the_legacy_sidecar(tmp_path, monkeypatch):
    _home(monkeypatch, tmp_path)
    card = str(tmp_path / "legacy.card.yaml")
    Path(card + ".mutation.json").write_text(
        json.dumps({"kill_score": 0.5, "killed": 1, "survived": 1}), encoding="utf-8"
    )
    assert verifier_mutation.read_score(card) == 0.5


def test_read_score_prefers_the_new_location_over_the_legacy_one(tmp_path, monkeypatch):
    _home(monkeypatch, tmp_path)
    card = str(tmp_path / "both.card.yaml")
    verifier_mutation.write_score(card, {"kill_score": 0.9, "killed": 9, "survived": 1})
    Path(card + ".mutation.json").write_text(
        json.dumps({"kill_score": 0.1, "killed": 0, "survived": 10}), encoding="utf-8"
    )
    assert verifier_mutation.read_score(card) == 0.9


def test_write_score_without_a_home_returns_empty_and_writes_nothing(
        tmp_path, monkeypatch, capsys):
    monkeypatch.delenv("MINI_ORK_HOME", raising=False)
    card = str(tmp_path / "homeless.card.yaml")
    Path(card).write_text("verifier: thing\n", encoding="utf-8")
    before = sorted(p.name for p in tmp_path.iterdir())

    written = verifier_mutation.write_score(card, _LOW_RESULT)

    assert written == ""
    assert capsys.readouterr().err.strip()
    assert sorted(p.name for p in tmp_path.iterdir()) == before
    assert not (tmp_path / ".mini-ork").exists()


def test_record_unmeasured_writes_a_per_run_file_under_home(tmp_path, monkeypatch):
    _home(monkeypatch, tmp_path)

    written = verifier_mutation.record_unmeasured(run_id="run-7")

    assert written == str(
        tmp_path / "home" / "verifier-mutation" / "unmeasured" / "run-7.json"
    )
    payload = json.loads(Path(written).read_text(encoding="utf-8"))
    assert payload["state"] == "unmeasured"
    assert payload["reason"] == verifier_mutation.NO_OBSERVABLE_SPEC
    assert payload["measured_at"].endswith("Z")


def test_record_unmeasured_sanitizes_the_run_id(tmp_path, monkeypatch):
    _home(monkeypatch, tmp_path)

    written = verifier_mutation.record_unmeasured(run_id="../../escape")

    assert written is not None
    unmeasured = tmp_path / "home" / "verifier-mutation" / "unmeasured"
    assert Path(written).parent == unmeasured
    assert not (tmp_path / "home" / "escape.json").exists()


def test_record_unmeasured_refuses_to_replace_a_measured_score(
        tmp_path, monkeypatch, capsys):
    _home(monkeypatch, tmp_path)
    card = str(tmp_path / "thing.card.yaml")
    verifier_mutation.write_score(card, {"kill_score": 0.2, "killed": 1, "survived": 4})

    assert verifier_mutation.record_unmeasured(card) is None

    assert verifier_mutation.read_score(card) == 0.2
    assert "keeping the measured score" in capsys.readouterr().err


def test_record_unmeasured_refuses_to_shadow_a_legacy_score(tmp_path, monkeypatch):
    _home(monkeypatch, tmp_path)
    card = str(tmp_path / "legacy.card.yaml")
    Path(card + ".mutation.json").write_text(
        json.dumps({"kill_score": 0.1, "killed": 0, "survived": 9}), encoding="utf-8"
    )

    assert verifier_mutation.record_unmeasured(card) is None

    assert verifier_mutation.read_score(card) == 0.1
    assert not Path(verifier_mutation.sidecar_path(card)).exists()


def test_record_unmeasured_without_a_home_writes_nothing(tmp_path, monkeypatch, capsys):
    monkeypatch.delenv("MINI_ORK_HOME", raising=False)

    assert verifier_mutation.record_unmeasured(run_id="run-7") is None

    assert capsys.readouterr().err.strip()
    assert not (tmp_path / "verifier-mutation").exists()


def test_a_measurement_leaves_a_fixture_git_repo_clean(tmp_path, monkeypatch):
    import subprocess

    _home(monkeypatch, tmp_path)
    repo = tmp_path / "repo"
    (repo / "verifiers").mkdir(parents=True)
    card = repo / "verifiers" / "thing.card.yaml"
    card.write_text("verifier: thing\n", encoding="utf-8")

    def git(*args):
        return subprocess.run(
            ["git", *args], cwd=str(repo), capture_output=True, text=True, check=False
        )

    assert git("init", "-q").returncode == 0
    assert git("add", "-A").returncode == 0
    commit = git(
        "-c", "user.email=tn@example.invalid", "-c", "user.name=Tn",
        "-c", "commit.gpgsign=false", "commit", "-q", "-m", "fixture",
    )
    assert commit.returncode == 0, commit.stderr
    assert git("status", "--porcelain").stdout == ""

    assert verifier_mutation.write_score(str(card), _LOW_RESULT)
    assert git("status", "--porcelain").stdout == ""


# --------------------------------------------------------------------------- #
# 10. autoproduce(): the in-run producer for instrument ⑩
# --------------------------------------------------------------------------- #


def _strict_runner(original: dict):
    """PROVEN for exactly ``original``, REFUTED for any mutated expectation."""

    def _run(observable):
        return _verdict(PROVEN if observable == original else REFUTED)

    return _run


def _spec_and_card(tmp_path, *, with_card=True):
    """Write an observable spec beside its card; ``with_card=False`` omits the card."""
    spec = tmp_path / "api_contract.observable.yaml"
    spec.write_text("surface: api\n", encoding="utf-8")
    card = tmp_path / "api_contract.card.yaml"
    if with_card:
        card.write_text("name: api_contract\nkind: behavioral\n", encoding="utf-8")
    return str(spec), str(card)


def test_card_for_spec_follows_the_sibling_convention():
    assert verifier_mutation.card_for_spec("/x/api_contract.observable.yaml") == (
        "/x/api_contract.card.yaml")
    assert verifier_mutation.card_for_spec("/x/journey.observable.json") == (
        "/x/journey.card.yaml")
    assert verifier_mutation.card_for_spec("/x/thing.yaml") == "/x/thing.card.yaml"


def test_autoproduce_writes_the_sidecar_a_proven_observable_earns(tmp_path, monkeypatch):
    _home(monkeypatch, tmp_path)
    spec, card = _spec_and_card(tmp_path)
    monkeypatch.setattr(verifier_mutation, "_load_spec_mapping", lambda _p: dict(RICH))
    monkeypatch.delenv("MO_VERIFIER_MUTATION_PRODUCE", raising=False)

    result = verifier_mutation.autoproduce(spec, runner=_strict_runner(RICH))

    assert result["measured"] is True
    assert result["written"] == verifier_mutation.sidecar_path(card)
    assert verifier_mutation.read_score(card) == 1.0


def test_autoproduce_without_a_home_reports_it_did_not_record(
        tmp_path, monkeypatch, capsys):
    """A measured score that could not be written must not report a write."""
    monkeypatch.delenv("MINI_ORK_HOME", raising=False)
    spec, _card = _spec_and_card(tmp_path)
    monkeypatch.setattr(verifier_mutation, "_load_spec_mapping", lambda _p: dict(RICH))
    monkeypatch.delenv("MO_VERIFIER_MUTATION_PRODUCE", raising=False)

    result = verifier_mutation.autoproduce(spec, runner=_strict_runner(RICH))

    assert result["measured"] is True
    assert result["written"] is None
    assert "MINI_ORK_HOME" in result["reason"]
    capsys.readouterr()  # the write_score stderr note


def test_autoproduce_is_a_no_op_without_a_card(tmp_path, monkeypatch):
    """No card means no reader — writing a sidecar would only litter the tree."""
    _home(monkeypatch, tmp_path)
    spec, card = _spec_and_card(tmp_path, with_card=False)
    monkeypatch.setattr(verifier_mutation, "_load_spec_mapping", lambda _p: dict(RICH))
    monkeypatch.delenv("MO_VERIFIER_MUTATION_PRODUCE", raising=False)

    result = verifier_mutation.autoproduce(spec, runner=_strict_runner(RICH))

    assert result["measured"] is False
    assert result["written"] is None
    assert spec in result["reason"]
    assert not Path(verifier_mutation.sidecar_path(card)).exists()


def test_a_recipe_local_spec_finds_the_card_under_an_ancestor_verifiers_dir(
        tmp_path, monkeypatch):
    """Cards live at ``<root>/verifiers``; a recipe keeps its observable locally."""
    _home(monkeypatch, tmp_path)
    root = tmp_path / "repo"
    recipe = root / "recipes" / "x" / "verifiers"
    recipe.mkdir(parents=True)
    (root / "verifiers").mkdir()
    (root / "verifiers" / "api_contract.card.yaml").write_text("name: api_contract\n")
    spec = recipe / "api_contract.observable.yaml"
    spec.write_text("surface: api\n", encoding="utf-8")
    monkeypatch.setattr(verifier_mutation, "_load_spec_mapping", lambda _p: dict(RICH))
    monkeypatch.delenv("MO_VERIFIER_MUTATION_PRODUCE", raising=False)

    result = verifier_mutation.autoproduce(str(spec), runner=_strict_runner(RICH))

    card = str(root / "verifiers" / "api_contract.card.yaml")
    assert result["written"] == verifier_mutation.sidecar_path(card)


def test_an_explicit_card_that_does_not_exist_is_not_guessed_around(tmp_path, monkeypatch):
    """``MO_VERIFIER_MUTATION_CARD`` is an operator instruction, not a hint."""
    _home(monkeypatch, tmp_path)
    spec, card = _spec_and_card(tmp_path)  # a sibling card DOES exist
    monkeypatch.setattr(verifier_mutation, "_load_spec_mapping", lambda _p: dict(RICH))
    monkeypatch.delenv("MO_VERIFIER_MUTATION_PRODUCE", raising=False)

    result = verifier_mutation.autoproduce(
        spec, card_path=str(tmp_path / "missing.card.yaml"), runner=_strict_runner(RICH))

    assert result["measured"] is False
    assert not Path(verifier_mutation.sidecar_path(card)).exists()


def test_autoproduce_honours_an_explicit_card(tmp_path, monkeypatch):
    _home(monkeypatch, tmp_path)
    spec, _card = _spec_and_card(tmp_path, with_card=False)
    other = tmp_path / "elsewhere.card.yaml"
    other.write_text("name: elsewhere\n", encoding="utf-8")
    monkeypatch.setattr(verifier_mutation, "_load_spec_mapping", lambda _p: dict(RICH))
    monkeypatch.delenv("MO_VERIFIER_MUTATION_PRODUCE", raising=False)

    result = verifier_mutation.autoproduce(
        spec, card_path=str(other), runner=_strict_runner(RICH))

    assert result["written"] == verifier_mutation.sidecar_path(str(other))


def test_autoproduce_can_be_switched_off(tmp_path, monkeypatch):
    _home(monkeypatch, tmp_path)
    spec, card = _spec_and_card(tmp_path)
    monkeypatch.setenv("MO_VERIFIER_MUTATION_PRODUCE", "off")

    result = verifier_mutation.autoproduce(spec, runner=_strict_runner(RICH))

    assert result["measured"] is False
    assert "MO_VERIFIER_MUTATION_PRODUCE" in result["reason"]
    assert not Path(verifier_mutation.sidecar_path(card)).exists()


def test_autoproduce_reports_an_unmeasurable_observable_instead_of_writing_null(
        tmp_path, monkeypatch):
    """A ``function`` observable has no mutatable field; ``admit(None)`` is True,
    so a null sidecar would silently replace a real earlier score."""
    _home(monkeypatch, tmp_path)
    spec, card = _spec_and_card(tmp_path)
    flat = {"surface": "api", "target": "/x"}
    monkeypatch.setattr(verifier_mutation, "_load_spec_mapping", lambda _p: dict(flat))
    monkeypatch.delenv("MO_VERIFIER_MUTATION_PRODUCE", raising=False)

    result = verifier_mutation.autoproduce(spec, runner=_strict_runner(flat))

    assert result["measured"] is False
    assert result["written"] is None
    assert not Path(verifier_mutation.sidecar_path(card)).exists()


def test_autoproduce_never_raises_on_an_unparseable_spec(tmp_path, monkeypatch):
    _home(monkeypatch, tmp_path)
    spec, card = _spec_and_card(tmp_path)

    def _boom(_path):
        raise ValueError("not a mapping")

    monkeypatch.setattr(verifier_mutation, "_load_spec_mapping", _boom)
    monkeypatch.delenv("MO_VERIFIER_MUTATION_PRODUCE", raising=False)

    result = verifier_mutation.autoproduce(spec, runner=_strict_runner(RICH))

    assert result["measured"] is False
    assert "not a mapping" in result["reason"]
    assert not Path(verifier_mutation.sidecar_path(card)).exists()


def test_the_master_switch_covers_both_halves(monkeypatch):
    for value in ("0", "off", "false", "no"):
        monkeypatch.setenv("MO_VERIFIER_MUTATION", value)
        assert verifier_mutation.gate_enabled() is False, value
    monkeypatch.setenv("MO_VERIFIER_MUTATION", "1")
    assert verifier_mutation.gate_enabled() is True
    monkeypatch.delenv("MO_VERIFIER_MUTATION", raising=False)
    assert verifier_mutation.gate_enabled() is True


def test_min_kill_reads_the_floor_from_the_env(monkeypatch):
    monkeypatch.delenv("MO_VERIFIER_MUTATION_MIN", raising=False)
    assert verifier_mutation.min_kill() == verifier_mutation.DEFAULT_MIN_KILL
    monkeypatch.setenv("MO_VERIFIER_MUTATION_MIN", "0.65")
    assert verifier_mutation.min_kill() == 0.65

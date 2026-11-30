"""P0: behavioral verifier — API surface (``mini_ork.verify.behavioral``).

Covers the three-valued verdict (PROVEN / REFUTED / UNVERIFIED), the honest
abstain-does-not-pass rule, metamorphic relations, the path-escape guard, and
the process-seam exit-code mapping. No network: the HTTP requester is injected.
"""
from __future__ import annotations

import json
from pathlib import Path

import pytest

from mini_ork.gates import verifier_mutation
from mini_ork.verify.behavioral import (
    PROVEN,
    REFUTED,
    UNVERIFIED,
    HttpResult,
    Observable,
    ObservableError,
    _exit_code,
    main,
    observable_from_env,
    run,
    run_api_check,
)


class FakeRequester:
    """Returns queued HttpResults in order; repeats the last for extra calls."""

    def __init__(self, *results: HttpResult):
        self._results = list(results)
        self.calls: list[tuple[str, str]] = []

    def __call__(self, method: str, url: str, **_kw) -> HttpResult:
        self.calls.append((method, url))
        idx = min(len(self.calls) - 1, len(self._results) - 1)
        return self._results[idx]


def _ok(status=200, body=None):
    return HttpResult(status, body if body is not None else {"status": "ok"}, "", ok_transport=True)


def _api(**over):
    base = {"surface": "api", "staging_url": "https://staging.example", "target": "/health"}
    base.update(over)
    return Observable.from_mapping(base)


# --- verdict resolution --------------------------------------------------- #
def test_proven_on_status_and_idempotent():
    obs = _api(expect_status=[200], metamorphic=["idempotent_repeat"])
    v = run_api_check(obs, requester=FakeRequester(_ok(), _ok()))
    assert v.status == PROVEN
    assert v.to_json()  # non-empty evidence for the dispatcher


def test_refuted_on_bad_status():
    obs = _api(expect_status=[200])
    v = run_api_check(obs, requester=FakeRequester(_ok(status=500)))
    assert v.status == REFUTED
    assert any(c.name == "status" and c.ok is False for c in v.checks)


def test_refuted_on_missing_required_key():
    obs = _api(expect_json_schema={"type": "object", "required": ["status"]})
    v = run_api_check(obs, requester=FakeRequester(_ok(body={})))
    assert v.status == REFUTED
    assert any(c.name == "json_shape" and c.ok is False for c in v.checks)


def test_refuted_when_idempotent_repeat_diverges():
    obs = _api(metamorphic=["idempotent_repeat"])
    # P2 amplification runs N=3 probes; queue a 3rd result that bounces back to
    # the canonical body so the 3 amplify probes see {changed, ok, ok} — still
    # divergent, so the verdict is REFUTED.
    reqr = FakeRequester(
        _ok(body={"status": "ok"}),
        _ok(body={"status": "changed"}),
        _ok(body={"status": "ok"}),
    )
    v = run_api_check(obs, requester=reqr)
    assert v.status == REFUTED


def test_unverified_when_unreachable():
    obs = _api()
    reqr = FakeRequester(HttpResult(0, None, "", ok_transport=False, error="ConnectError"))
    v = run_api_check(obs, requester=reqr)
    assert v.status == UNVERIFIED


def test_unverified_when_nothing_to_probe():
    obs = Observable.from_mapping({"surface": "api"})  # no staging_url/target
    v = run_api_check(obs, requester=FakeRequester(_ok()))
    assert v.status == UNVERIFIED


def test_unverified_when_relation_not_evaluable():
    obs = _api(metamorphic=["filtered_subset_of_unfiltered"])
    v = run_api_check(obs, requester=FakeRequester(_ok(), _ok()))
    assert v.status == UNVERIFIED  # abstains rather than falsely passing


def test_failure_outranks_abstention():
    # A broken status AND an unevaluable relation must still REFUTE, not abstain.
    obs = _api(expect_status=[200], metamorphic=["filtered_subset_of_unfiltered"])
    v = run_api_check(obs, requester=FakeRequester(_ok(status=500), _ok(status=500)))
    assert v.status == REFUTED


def test_order_invariant_holds_across_reordered_lists():
    obs = _api(metamorphic=["order_invariant"])
    reqr = FakeRequester(_ok(body=[1, 2, 3]), _ok(body=[3, 1, 2]))
    v = run_api_check(obs, requester=reqr)
    assert v.status == PROVEN


# --- dispatch + unimplemented surfaces ------------------------------------ #
def test_ui_surface_unverified_in_p0():
    obs = Observable.from_mapping({"surface": "ui", "target": "/signup"})
    v = run(obs)
    assert v.status == UNVERIFIED


def test_run_dispatches_api_surface():
    obs = _api(expect_status=[200])
    v = run(obs, requester=FakeRequester(_ok()))
    assert v.status == PROVEN


# --- descriptor validation ------------------------------------------------ #
def test_path_escape_rejected():
    with pytest.raises(ObservableError):
        Observable.from_mapping({"surface": "api", "target": "../etc/passwd"})


def test_unknown_surface_rejected():
    with pytest.raises(ObservableError):
        Observable.from_mapping({"surface": "grpc"})


def test_unknown_metamorphic_rejected():
    with pytest.raises(ObservableError):
        Observable.from_mapping({"surface": "api", "metamorphic": ["teleport"]})


# --- env parsing ---------------------------------------------------------- #
def test_observable_from_env_none_when_undeclared():
    assert observable_from_env(env={}) is None


def test_observable_from_env_builds_from_behav_vars():
    env = {
        "MO_BEHAV_SURFACE": "api",
        "MO_BEHAV_STAGING_URL": "https://staging.example",
        "MO_BEHAV_TARGET": "/health",
        "MO_BEHAV_EXPECT_STATUS": "200,204",
        "MO_BEHAV_METAMORPHIC": "idempotent_repeat",
    }
    obs = observable_from_env(env=env)
    assert obs is not None
    assert obs.expect_status == [200, 204]
    assert obs.metamorphic == ["idempotent_repeat"]


# --- exit-code mapping (process seam) ------------------------------------- #
def test_exit_code_mapping():
    assert _exit_code(PROVEN, abstain_exit=1) == 0
    assert _exit_code(REFUTED, abstain_exit=1) == 1
    assert _exit_code(UNVERIFIED, abstain_exit=1) == 1  # conservative default
    assert _exit_code(UNVERIFIED, abstain_exit=0) == 0  # advisory-only override


def test_main_prints_json_and_returns_exit_code(monkeypatch, capsys):
    monkeypatch.delenv("MINI_ORK_HOME", raising=False)
    monkeypatch.delenv("MO_OBSERVABLE_SPEC", raising=False)
    monkeypatch.setenv("MO_BEHAV_SURFACE", "api")
    monkeypatch.setenv("MO_BEHAV_STAGING_URL", "https://staging.example")
    monkeypatch.setenv("MO_BEHAV_TARGET", "/health")
    rc = main(requester=FakeRequester(_ok()))
    out = capsys.readouterr().out
    payload = json.loads(out)
    assert payload["status"] == PROVEN
    assert payload["pass"] is True
    assert rc == 0


def test_main_abstains_nonzero_when_no_observable(monkeypatch, capsys):
    for k in ("MO_OBSERVABLE_SPEC", "MO_BEHAV_SURFACE"):
        monkeypatch.delenv(k, raising=False)
    rc = main()
    payload = json.loads(capsys.readouterr().out)
    assert payload["status"] == UNVERIFIED
    assert rc == 1  # abstain must not green a run


def test_main_abstain_exit_override(monkeypatch, capsys):
    monkeypatch.delenv("MO_BEHAV_SURFACE", raising=False)
    monkeypatch.setenv("MO_BEHAV_ABSTAIN_EXIT", "0")
    rc = main()
    assert json.loads(capsys.readouterr().out)["status"] == UNVERIFIED
    assert rc == 0


# --------------------------------------------------------------------------- #
# instrument ⑩: a PROVEN verdict produces its mutation score
# --------------------------------------------------------------------------- #

_SPEC = {
    "surface": "api",
    "staging_url": "https://staging.example",
    "target": "/health",
    "expect_status": [200],
    "expect_body": {"status": "ok", "region": "eu", "tags": ["a", "b"]},
}


def _write_spec(tmp_path, *, with_card=True):
    import yaml

    spec = tmp_path / "api_contract.observable.yaml"
    spec.write_text(yaml.safe_dump(_SPEC), encoding="utf-8")
    card = tmp_path / "api_contract.card.yaml"
    if with_card:
        card.write_text("name: api_contract\nkind: behavioral\n", encoding="utf-8")
    return str(spec), str(card)


def test_a_proven_verdict_measures_its_own_discrimination(tmp_path, monkeypatch, capsys):
    spec, card = _write_spec(tmp_path)
    monkeypatch.setenv("MINI_ORK_HOME", str(tmp_path / "home"))
    monkeypatch.setenv("MO_OBSERVABLE_SPEC", spec)
    monkeypatch.delenv("MO_VERIFIER_MUTATION_PRODUCE", raising=False)
    monkeypatch.delenv("MO_BEHAV_ABSTAIN_EXIT", raising=False)
    reqr = FakeRequester(_ok(body={"status": "ok", "region": "eu", "tags": ["a", "b"]}))

    rc = main([], requester=reqr)

    assert rc == 0
    sidecar = verifier_mutation.sidecar_path(card)
    payload = json.loads(Path(sidecar).read_text(encoding="utf-8"))
    assert payload["state"] == "measured"
    assert payload["kill_score"] == 1.0
    # Nothing is written next to the card any more.
    assert not Path(card + ".mutation.json").exists()
    out, err = capsys.readouterr()
    assert "mutation kill score 1.00" in err
    # stdout stays the verdict envelope the dispatcher parses, on its own line
    assert json.loads(out)["status"] == PROVEN


def test_a_refuted_verdict_measures_nothing(tmp_path, monkeypatch):
    spec, card = _write_spec(tmp_path)
    monkeypatch.setenv("MINI_ORK_HOME", str(tmp_path / "home"))
    monkeypatch.setenv("MO_OBSERVABLE_SPEC", spec)
    monkeypatch.delenv("MO_VERIFIER_MUTATION_PRODUCE", raising=False)
    reqr = FakeRequester(_ok(status=500, body={"boom": True}))

    assert main([], requester=reqr) != 0
    assert not Path(verifier_mutation.sidecar_path(card)).exists()
    assert not (tmp_path / "home" / "verifier-mutation" / "unmeasured").exists()


def test_the_measurement_cannot_change_the_verdict_or_the_exit_code(
        tmp_path, monkeypatch, capsys):
    """The instrument measures a green run; it must never be able to red it."""
    spec, card = _write_spec(tmp_path)
    monkeypatch.setenv("MINI_ORK_HOME", str(tmp_path / "home"))

    def _no_space(_card, _result):
        raise OSError("No space left on device")

    monkeypatch.setattr(verifier_mutation, "write_score", _no_space)
    monkeypatch.setenv("MO_OBSERVABLE_SPEC", spec)
    monkeypatch.delenv("MO_VERIFIER_MUTATION_PRODUCE", raising=False)
    reqr = FakeRequester(_ok(body={"status": "ok", "region": "eu", "tags": ["a", "b"]}))

    assert main([], requester=reqr) == 0
    assert not Path(verifier_mutation.sidecar_path(card)).exists()
    out, err = capsys.readouterr()
    assert json.loads(out)["status"] == PROVEN
    assert "No space left on device" in err


def test_no_card_means_no_sidecar(tmp_path, monkeypatch):
    spec, card = _write_spec(tmp_path, with_card=False)
    monkeypatch.setenv("MINI_ORK_HOME", str(tmp_path / "home"))
    monkeypatch.setenv("MO_OBSERVABLE_SPEC", spec)
    monkeypatch.delenv("MO_VERIFIER_MUTATION_PRODUCE", raising=False)
    reqr = FakeRequester(_ok(body={"status": "ok", "region": "eu", "tags": ["a", "b"]}))

    assert main([], requester=reqr) == 0
    assert not Path(verifier_mutation.sidecar_path(card)).exists()


# --------------------------------------------------------------------------- #
# instrument ⑩: no spec -> an explicit unmeasured record, exit unchanged
# --------------------------------------------------------------------------- #


def _proven_env_without_a_spec(monkeypatch, tmp_path):
    """A behavioral environment that reaches PROVEN with no observable spec."""
    monkeypatch.setenv("MINI_ORK_HOME", str(tmp_path / "home"))
    monkeypatch.setenv("MO_BEHAV_SURFACE", "api")
    monkeypatch.setenv("MO_BEHAV_STAGING_URL", "https://staging.example")
    monkeypatch.setenv("MO_BEHAV_TARGET", "/health")
    monkeypatch.setenv("MO_BEHAV_EXPECT_STATUS", "200")
    for name in (
        "MO_OBSERVABLE_SPEC",
        "MO_VERIFIER_MUTATION_CARD",
        "MO_BEHAV_ABSTAIN_EXIT",
        "MO_VERIFIER_MUTATION_PRODUCE",
    ):
        monkeypatch.delenv(name, raising=False)


def test_a_proven_verdict_without_a_spec_leaves_an_unmeasured_record(tmp_path, monkeypatch):
    _proven_env_without_a_spec(monkeypatch, tmp_path)
    monkeypatch.setenv("MINI_ORK_RUN_ID", "run-42")

    assert main([], requester=FakeRequester(_ok())) == 0

    record = tmp_path / "home" / "verifier-mutation" / "unmeasured" / "run-42.json"
    payload = json.loads(record.read_text(encoding="utf-8"))
    assert payload["state"] == "unmeasured"
    assert payload["reason"] == "no_observable_spec"
    assert payload["measured_at"].endswith("Z")


def test_the_unmeasured_record_falls_back_to_no_run_id(tmp_path, monkeypatch):
    _proven_env_without_a_spec(monkeypatch, tmp_path)
    monkeypatch.delenv("MINI_ORK_RUN_ID", raising=False)

    assert main([], requester=FakeRequester(_ok())) == 0

    assert (
        tmp_path / "home" / "verifier-mutation" / "unmeasured" / "no-run-id.json"
    ).is_file()


def test_a_declared_card_records_unmeasured_at_the_card_sidecar(tmp_path, monkeypatch):
    _proven_env_without_a_spec(monkeypatch, tmp_path)
    monkeypatch.setenv("MINI_ORK_RUN_ID", "run-42")
    card = tmp_path / "verifiers" / "thing.card.yaml"
    card.parent.mkdir()
    card.write_text("verifier: thing\n", encoding="utf-8")
    monkeypatch.setenv("MO_VERIFIER_MUTATION_CARD", str(card))

    assert main([], requester=FakeRequester(_ok())) == 0

    payload = json.loads(
        Path(verifier_mutation.sidecar_path(str(card))).read_text(encoding="utf-8")
    )
    assert payload["state"] == "unmeasured"
    assert payload["reason"] == "no_observable_spec"
    # The card case suppresses the per-run directory record.
    assert not (tmp_path / "home" / "verifier-mutation" / "unmeasured").exists()


def test_an_unmeasured_record_never_replaces_a_measured_score(
        tmp_path, monkeypatch, capsys):
    """A below-floor score is a real reading; a null record must not mask it.

    ``admit(None)`` is True, so overwriting a refused score with an unmeasured
    record would turn a refused verifier into an admitted one.
    """
    _proven_env_without_a_spec(monkeypatch, tmp_path)
    monkeypatch.setenv("MINI_ORK_RUN_ID", "run-42")
    card = tmp_path / "verifiers" / "thing.card.yaml"
    card.parent.mkdir()
    card.write_text("verifier: thing\n", encoding="utf-8")
    monkeypatch.setenv("MO_VERIFIER_MUTATION_CARD", str(card))
    verifier_mutation.write_score(
        str(card), {"kill_score": 0.2, "killed": 1, "survived": 4}
    )
    assert verifier_mutation.read_score(str(card)) == 0.2
    assert verifier_mutation.admit(0.2) is False

    assert main([], requester=FakeRequester(_ok())) == 0

    assert verifier_mutation.read_score(str(card)) == 0.2
    assert "keeping the measured score" in capsys.readouterr().err


def test_an_unmeasured_record_never_masks_a_legacy_measured_score(
        tmp_path, monkeypatch):
    _proven_env_without_a_spec(monkeypatch, tmp_path)
    card = tmp_path / "legacy.card.yaml"
    card.write_text("verifier: thing\n", encoding="utf-8")
    monkeypatch.setenv("MO_VERIFIER_MUTATION_CARD", str(card))
    Path(str(card) + ".mutation.json").write_text(
        json.dumps({"kill_score": 0.1, "killed": 0, "survived": 9}),
        encoding="utf-8",
    )

    assert main([], requester=FakeRequester(_ok())) == 0

    assert verifier_mutation.read_score(str(card)) == 0.1
    # And no new-location record was written to shadow the legacy file.
    assert not Path(verifier_mutation.sidecar_path(str(card))).exists()


def test_the_unmeasured_record_filename_sanitizes_the_run_id(tmp_path, monkeypatch):
    """A run id can never steer the write out of verifier-mutation/unmeasured/."""
    _proven_env_without_a_spec(monkeypatch, tmp_path)
    monkeypatch.setenv("MINI_ORK_RUN_ID", "../../escape")

    assert main([], requester=FakeRequester(_ok())) == 0

    unmeasured = tmp_path / "home" / "verifier-mutation" / "unmeasured"
    records = list(unmeasured.iterdir())
    assert len(records) == 1
    assert records[0].parent == unmeasured
    assert not (tmp_path / "home" / "escape.json").exists()
    assert not (tmp_path / "escape.json").exists()


def test_an_all_dots_run_id_falls_back_to_no_run_id(tmp_path, monkeypatch):
    _proven_env_without_a_spec(monkeypatch, tmp_path)
    monkeypatch.setenv("MINI_ORK_RUN_ID", "..")

    assert main([], requester=FakeRequester(_ok())) == 0

    assert (
        tmp_path / "home" / "verifier-mutation" / "unmeasured" / "no-run-id.json"
    ).is_file()

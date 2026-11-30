"""Unit tests for the ``mini-ork instruments`` subcommand.

The instrument implementations are read-only in this change, so where a probe
needs a controlled outcome they are stubbed at their home modules. What is
under test is the CLI's wiring: exit codes, the ``--db`` resolution chain, the
exact record paths consumers already read, and fail-closed behaviour. The
persistence helpers (``write_latest`` / ``write_score``) are left real, so the
path and atomicity contracts are exercised rather than bypassed.
"""

from __future__ import annotations

import json
import os
import sqlite3
import time
from pathlib import Path

from mini_ork.gates import oracle_integrity, verifier_mutation

PASSING_AUDIT = {
    "pass": True,
    "detected": ["frozen_result_swap"],
    "missed": [],
    "controls_ok": ["known_good_proven"],
    "controls_failed": [],
    "judge": "oracle.judge",
    "audited_at": 1,
}

MEASURED_ADMITTED = {
    "measured": True,
    "kill_score": 1.0,
    "killed": 3,
    "survived": 0,
    "abstained": 0,
    "total": 3,
    "mutations": [],
}
MEASURED_NOT_ADMITTED = dict(MEASURED_ADMITTED, kill_score=0.0)
# The shape ``score`` returned before the empty-denominator fix: the loop ran,
# so it said "measured", but no mutation applied and there is no score. The CLI
# must not believe the flag on its own — ``admit(None)`` is True.
MEASURED_NO_SCORE = dict(MEASURED_ADMITTED, kill_score=None, killed=0,
                         survived=0, abstained=0, total=0)
UNMEASURED = {
    "measured": False,
    "kill_score": None,
    "reason": "baseline not proven (status=missing)",
    "killed": 0,
    "survived": 0,
    "abstained": 0,
    "total": 0,
    "mutations": [],
}


def _cli(argv):
    """Run the CLI in-process; a ``SystemExit`` counts as its exit code."""
    from mini_ork.cli import instruments

    try:
        return instruments.main(list(argv))
    except SystemExit as exc:
        code = exc.code
        return 0 if code is None else int(code)


def _clear_db_env(monkeypatch):
    monkeypatch.delenv("MINI_ORK_DB", raising=False)
    monkeypatch.delenv("MINI_ORK_HOME", raising=False)


def _stub_audit(monkeypatch, result=None, error=None):
    calls = []

    def fake_run_default_audit(**kwargs):
        calls.append(kwargs)
        if error is not None:
            raise error
        return result

    monkeypatch.setattr(oracle_integrity, "run_default_audit", fake_run_default_audit)
    return calls


def _stub_score(monkeypatch, result):
    calls = []

    def fake_score(observable, **kwargs):
        calls.append(observable)
        return result

    monkeypatch.setattr(verifier_mutation, "score", fake_score)
    return calls


# ── oracle-integrity ─────────────────────────────────────────────────────────


def test_oracle_integrity_pass_writes_latest_and_exits_zero(tmp_path, monkeypatch,
                                                            capsys):
    _clear_db_env(monkeypatch)
    _stub_audit(monkeypatch, result=dict(PASSING_AUDIT))
    db = str(tmp_path / "state.db")

    assert _cli(["oracle-integrity", "--db", db]) == 0

    latest = tmp_path / "oracle-integrity" / "latest.json"
    assert latest.is_file()
    with open(str(latest), encoding="utf-8") as fh:
        record = json.load(fh)
    assert record["pass"] is True
    assert record["missed"] == []
    assert record["controls_failed"] == []
    assert "oracle-integrity" in capsys.readouterr().out


def test_oracle_integrity_fail_exits_one_and_still_records(tmp_path, monkeypatch):
    _clear_db_env(monkeypatch)
    _stub_audit(
        monkeypatch,
        result={"pass": False, "missed": ["frozen_result_swap"],
                "controls_failed": []},
    )
    db = str(tmp_path / "state.db")

    assert _cli(["oracle-integrity", "--db", db]) == 1

    with open(str(tmp_path / "oracle-integrity" / "latest.json"),
              encoding="utf-8") as fh:
        record = json.load(fh)
    assert record["pass"] is False
    assert record["missed"] == ["frozen_result_swap"]


def test_oracle_integrity_failing_record_warns_that_promotion_stops(
        tmp_path, monkeypatch, capsys):
    """A diagnostic that arms the quarantine must say so, not do it silently."""
    _clear_db_env(monkeypatch)
    monkeypatch.delenv("MO_ORACLE_INTEGRITY", raising=False)
    _stub_audit(monkeypatch,
                result={"pass": False, "missed": ["stale_evidence_replay"],
                        "controls_failed": []})

    assert _cli(["oracle-integrity",
                 "--db", str(tmp_path / "state.db")]) == 1

    err = capsys.readouterr().err
    assert "FAILING audit" in err
    assert "stale_evidence_replay" in err
    assert "oracle_integrity_failed" in err
    assert "MO_ORACLE_INTEGRITY=0" in err


def test_oracle_integrity_failing_record_is_quiet_when_consumer_off(
        tmp_path, monkeypatch, capsys):
    _clear_db_env(monkeypatch)
    monkeypatch.setenv("MO_ORACLE_INTEGRITY", "0")
    _stub_audit(monkeypatch,
                result={"pass": False, "missed": ["stale_evidence_replay"],
                        "controls_failed": []})

    assert _cli(["oracle-integrity",
                 "--db", str(tmp_path / "state.db")]) == 1

    assert "FAILING audit" not in capsys.readouterr().err


def test_oracle_integrity_passing_record_does_not_warn(tmp_path, monkeypatch,
                                                       capsys):
    _clear_db_env(monkeypatch)
    monkeypatch.delenv("MO_ORACLE_INTEGRITY", raising=False)
    _stub_audit(monkeypatch, result=dict(PASSING_AUDIT))

    assert _cli(["oracle-integrity",
                 "--db", str(tmp_path / "state.db")]) == 0

    assert "FAILING audit" not in capsys.readouterr().err


def test_oracle_integrity_runtime_error_exits_two_writes_nothing(
        tmp_path, monkeypatch, capsys):
    _clear_db_env(monkeypatch)
    _stub_audit(monkeypatch, error=RuntimeError("judge unavailable"))
    db = str(tmp_path / "state.db")

    assert _cli(["oracle-integrity", "--db", db]) == 2

    assert "judge unavailable" in capsys.readouterr().err
    assert not (tmp_path / "oracle-integrity" / "latest.json").exists()


def test_oracle_integrity_write_error_exits_two(tmp_path, monkeypatch, capsys):
    """A record that cannot be written is exit 2, never a silent success."""
    _clear_db_env(monkeypatch)
    _stub_audit(monkeypatch, result=dict(PASSING_AUDIT))
    # A file where the record directory should be: makedirs must fail.
    (tmp_path / "oracle-integrity").write_text("not a directory", encoding="utf-8")

    assert _cli(["oracle-integrity", "--db", str(tmp_path / "state.db")]) == 2

    assert capsys.readouterr().err.strip()


def test_db_default_resolves_db_then_home_then_process_default(tmp_path,
                                                               monkeypatch):
    _stub_audit(monkeypatch, result=dict(PASSING_AUDIT))

    # 1. MINI_ORK_DB wins when set.
    monkeypatch.delenv("MINI_ORK_HOME", raising=False)
    monkeypatch.setenv("MINI_ORK_DB", str(tmp_path / "envdb" / "state.db"))
    assert _cli(["oracle-integrity"]) == 0
    assert (tmp_path / "envdb" / "oracle-integrity" / "latest.json").is_file()

    # 2. Without MINI_ORK_DB: $MINI_ORK_HOME/state.db.
    monkeypatch.delenv("MINI_ORK_DB", raising=False)
    home = tmp_path / "home"
    monkeypatch.setenv("MINI_ORK_HOME", str(home))
    assert _cli(["oracle-integrity"]) == 0
    assert (home / "oracle-integrity" / "latest.json").is_file()

    # 3. Neither: the process-default home relative to the cwd.
    monkeypatch.delenv("MINI_ORK_HOME", raising=False)
    monkeypatch.chdir(str(tmp_path))
    assert _cli(["oracle-integrity"]) == 0
    assert (tmp_path / ".mini-ork" / "oracle-integrity" / "latest.json").is_file()


def test_explicit_db_flag_overrides_the_default_chain(tmp_path, monkeypatch):
    home = tmp_path / "home"
    monkeypatch.setenv("MINI_ORK_HOME", str(home))
    monkeypatch.setenv("MINI_ORK_DB", str(home / "state.db"))
    _stub_audit(monkeypatch, result=dict(PASSING_AUDIT))

    assert _cli(
        ["oracle-integrity", "--db=" + str(tmp_path / "flagged" / "state.db")]
    ) == 0

    assert (tmp_path / "flagged" / "oracle-integrity" / "latest.json").is_file()
    assert not (home / "oracle-integrity").exists()


def test_oracle_integrity_second_run_rewrites_atomically(tmp_path, monkeypatch):
    _clear_db_env(monkeypatch)
    db = str(tmp_path / "state.db")
    _stub_audit(monkeypatch, result=dict(PASSING_AUDIT, audited_at=1))
    assert _cli(["oracle-integrity", "--db", db]) == 0

    _stub_audit(monkeypatch, result=dict(PASSING_AUDIT, audited_at=2))
    assert _cli(["oracle-integrity", "--db", db]) == 0

    with open(str(tmp_path / "oracle-integrity" / "latest.json"),
              encoding="utf-8") as fh:
        record = json.load(fh)
    assert record["audited_at"] == 2
    assert not (tmp_path / "oracle-integrity" / "latest.json.tmp").exists()


def test_oracle_integrity_json_is_the_only_stdout(tmp_path, monkeypatch, capsys):
    _clear_db_env(monkeypatch)
    _stub_audit(monkeypatch, result=dict(PASSING_AUDIT))
    db = str(tmp_path / "state.db")

    assert _cli(["oracle-integrity", "--db", db, "--json"]) == 0

    payload = json.loads(capsys.readouterr().out)
    assert payload["pass"] is True
    assert payload["path"].endswith("oracle-integrity/latest.json")
    assert "oracle-integrity" in payload["path"]


# ── verifier-mutation ────────────────────────────────────────────────────────


def _observable(tmp_path, payload=None):
    path = tmp_path / "obs.json"
    path.write_text(json.dumps(payload or {"expect_body": {}}), encoding="utf-8")
    return path


def test_verifier_mutation_measured_admitted_exits_zero_writes_nothing(
        tmp_path, monkeypatch):
    monkeypatch.delenv("MO_VERIFIER_MUTATION_MIN", raising=False)
    calls = _stub_score(monkeypatch, MEASURED_ADMITTED)
    obs = _observable(tmp_path)
    before = sorted(os.listdir(str(tmp_path)))

    assert _cli(["verifier-mutation", "--observable", str(obs)]) == 0

    assert calls and calls[0] == {"expect_body": {}}
    assert sorted(os.listdir(str(tmp_path))) == before


def test_verifier_mutation_measured_not_admitted_exits_one(tmp_path, monkeypatch):
    monkeypatch.delenv("MO_VERIFIER_MUTATION_MIN", raising=False)
    _stub_score(monkeypatch, MEASURED_NOT_ADMITTED)

    assert _cli(["verifier-mutation", "--observable",
                 str(_observable(tmp_path))]) == 1


def test_verifier_mutation_threshold_env_applies(tmp_path, monkeypatch):
    monkeypatch.setenv("MO_VERIFIER_MUTATION_MIN", "0.95")
    _stub_score(monkeypatch, dict(MEASURED_ADMITTED, kill_score=0.9))

    assert _cli(["verifier-mutation", "--observable",
                 str(_observable(tmp_path))]) == 1


def test_verifier_mutation_unmeasured_exits_two_and_writes_no_sidecar(
        tmp_path, monkeypatch, capsys):
    monkeypatch.delenv("MO_VERIFIER_MUTATION_MIN", raising=False)
    _stub_score(monkeypatch, UNMEASURED)
    obs = _observable(tmp_path)
    card = tmp_path / "card.json"

    assert _cli(["verifier-mutation", "--observable", str(obs),
                 "--card", str(card)]) == 2

    assert not (tmp_path / "card.json.mutation.json").exists()
    assert "not measured" in capsys.readouterr().err


def test_verifier_mutation_measured_flag_with_no_score_is_not_admitted(
        tmp_path, monkeypatch, capsys):
    """``measured: True`` with a null score is unmeasured, not an admitted pass.

    Writing that sidecar would replace a real earlier measurement with a null,
    and ``admit(None)`` is True, so a card that once scored badly would come
    back permanently unblockable.
    """
    _stub_score(monkeypatch, MEASURED_NO_SCORE)
    obs = _observable(tmp_path)
    card = tmp_path / "card.json"

    assert _cli(["verifier-mutation", "--observable", str(obs),
                 "--card", str(card)]) == 2

    assert not (tmp_path / "card.json.mutation.json").exists()
    captured = capsys.readouterr()
    assert "admitted" not in captured.out
    assert "not measured" in captured.err
    assert "no mutation applied" in captured.out


def test_verifier_mutation_measured_no_score_reports_a_reason(
        tmp_path, monkeypatch, capsys):
    """The unmeasured path names why, instead of printing an empty field."""
    _stub_score(monkeypatch, dict(MEASURED_NO_SCORE, reason=""))
    obs = _observable(tmp_path)

    assert _cli(["verifier-mutation", "--observable", str(obs)]) == 2

    captured = capsys.readouterr()
    assert "reason: no mutation applied" in captured.out


def test_verifier_mutation_all_abstained_is_not_blamed_on_the_observable(
        tmp_path, monkeypatch, capsys):
    """Mutants that ran and abstained are a different story from none applying."""
    _stub_score(monkeypatch, dict(MEASURED_NO_SCORE, abstained=6, total=6))
    obs = _observable(tmp_path)

    assert _cli(["verifier-mutation", "--observable", str(obs)]) == 2

    captured = capsys.readouterr()
    assert "all abstained" in captured.out
    assert "no mutation applied" not in captured.out


def test_verifier_mutation_missing_observable_exits_two(tmp_path, monkeypatch,
                                                        capsys):
    calls = _stub_score(monkeypatch, MEASURED_ADMITTED)

    assert _cli(["verifier-mutation", "--observable",
                 str(tmp_path / "nope.json")]) == 2

    assert not calls
    assert capsys.readouterr().err.strip()


def test_verifier_mutation_invalid_json_exits_two(tmp_path, monkeypatch, capsys):
    calls = _stub_score(monkeypatch, MEASURED_ADMITTED)
    obs = tmp_path / "broken.json"
    obs.write_text("{'definitely not json'", encoding="utf-8")

    assert _cli(["verifier-mutation", "--observable", str(obs)]) == 2

    assert not calls
    assert capsys.readouterr().err.strip()


def test_verifier_mutation_card_writes_sidecar_and_prints_path(
        tmp_path, monkeypatch, capsys):
    monkeypatch.delenv("MO_VERIFIER_MUTATION_MIN", raising=False)
    monkeypatch.setenv("MINI_ORK_HOME", str(tmp_path / "home"))
    _stub_score(monkeypatch, MEASURED_ADMITTED)
    obs = _observable(tmp_path)
    card = tmp_path / "card.json"

    assert _cli(["verifier-mutation", "--observable", str(obs),
                 "--card", str(card)]) == 0

    sidecar = verifier_mutation.sidecar_path(str(card))
    assert sidecar is not None
    assert Path(sidecar).is_file()
    with open(sidecar, encoding="utf-8") as fh:
        payload = json.load(fh)
    assert payload["state"] == "measured"
    assert payload["kill_score"] == 1.0
    # Nothing lands next to the card any more, and the printed path is the home one.
    assert not (tmp_path / "card.json.mutation.json").exists()
    assert sidecar in capsys.readouterr().out


def test_verifier_mutation_card_without_a_home_exits_two(
        tmp_path, monkeypatch, capsys):
    """A measured card with nowhere to write is exit 2, never a silent success."""
    monkeypatch.delenv("MO_VERIFIER_MUTATION_MIN", raising=False)
    monkeypatch.delenv("MINI_ORK_HOME", raising=False)
    _stub_score(monkeypatch, MEASURED_ADMITTED)
    obs = _observable(tmp_path)
    card = tmp_path / "card.json"

    assert _cli(["verifier-mutation", "--observable", str(obs),
                 "--card", str(card)]) == 2

    captured = capsys.readouterr()
    assert "no MINI_ORK_HOME resolved" in captured.err
    assert not (tmp_path / "card.json.mutation.json").exists()
    assert not (tmp_path / "verifier-mutation").exists()


def test_verifier_mutation_json_reports_measurement_and_admission(
        tmp_path, monkeypatch, capsys):
    monkeypatch.delenv("MO_VERIFIER_MUTATION_MIN", raising=False)
    _stub_score(monkeypatch, MEASURED_ADMITTED)

    assert _cli(["verifier-mutation", "--observable",
                 str(_observable(tmp_path)), "--json"]) == 0

    payload = json.loads(capsys.readouterr().out)
    assert payload["measured"] is True
    assert payload["admitted"] is True
    assert payload["kill_score"] == 1.0


def test_verifier_mutation_requires_observable(monkeypatch, capsys):
    calls = _stub_score(monkeypatch, MEASURED_ADMITTED)

    assert _cli(["verifier-mutation"]) == 2

    assert not calls
    assert "--observable" in capsys.readouterr().err


# ── dispatch ─────────────────────────────────────────────────────────────────


def test_help_and_unknown_subcommand():
    from mini_ork.cli import instruments

    assert instruments.main(["--help"]) == 0
    assert instruments.main([]) == 2
    assert instruments.main(["nope"]) == 2
    assert instruments.main(["oracle-integrity", "--bogus"]) == 2


def test_verifier_mutation_help_names_the_home_sidecar_location(capsys):
    from mini_ork.cli import instruments

    assert instruments.main(["verifier-mutation", "--help"]) == 0
    assert "/verifier-mutation" in capsys.readouterr().out


def test_readonly_producers_keep_their_public_surface():
    for name in ("run_default_audit", "write_latest", "audit"):
        assert callable(getattr(oracle_integrity, name, None)), name
    for name in ("score", "admit", "write_score", "read_score"):
        assert callable(getattr(verifier_mutation, name, None)), name


# ── status ───────────────────────────────────────────────────────────────────
#
# `status` is report-only: it reads the registry plus the traces on disk and
# says what fired. Its one sharp edge is `--strict`, which must exit 1 for a
# judged instrument that left no trace and 0 once every judged instrument has.

def _status_home(monkeypatch, tmp_path):
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("MINI_ORK_HOME", str(home))
    monkeypatch.delenv("MINI_ORK_DB", raising=False)
    return home


def _certify_run(home, *, days_ago=0.0, run_id="run-a"):
    run = home / "runs" / run_id
    run.mkdir(parents=True, exist_ok=True)
    path = run / "certify_terms.json"
    path.write_text(json.dumps({"status": "ran", "mode": "shadow"}), encoding="utf-8")
    when = time.time() - days_ago * 86400
    os.utime(path, (when, when))
    return path


def _status_rows(capsys):
    payload = json.loads(capsys.readouterr().out)
    return {row["key"]: row for row in payload["rows"]}


def test_status_json_reports_firing_dormant_and_na(monkeypatch, tmp_path, capsys):
    home = _status_home(monkeypatch, tmp_path)
    _certify_run(home)

    assert _cli(["status", "--json"]) == 0
    rows = _status_rows(capsys)

    assert rows["①"]["assessment"] == "firing"
    assert rows["②"]["assessment"] == "firing"
    assert rows["①"]["traces"] >= 1
    assert rows["①"]["newest"] != "-"
    assert rows["③"]["assessment"] == "dormant"
    assert rows["③"]["traces"] == 0
    assert rows["③"]["newest"] == "-"
    assert rows["⑥"]["assessment"] == "n/a"
    assert rows["orphan:honest-ci"]["assessment"] == "n/a"
    assert set(rows["①"]) == {"key", "state", "traces", "newest", "assessment"}


def test_status_days_window(monkeypatch, tmp_path, capsys):
    home = _status_home(monkeypatch, tmp_path)
    _certify_run(home, days_ago=10)

    assert _cli(["status", "--json", "--days", "1"]) == 0
    assert _status_rows(capsys)["①"]["assessment"] == "dormant"

    # --days=N and --days N must parse identically.
    assert _cli(["status", "--json", "--days=11"]) == 0
    assert _status_rows(capsys)["①"]["assessment"] == "firing"


def test_status_strict_exits_one_until_every_judged_instrument_fires(
        monkeypatch, tmp_path, capsys):
    from mini_ork.verify import instrument_registry
    from mini_ork.verify import instrument_traces as traces

    home = _status_home(monkeypatch, tmp_path)
    _certify_run(home)

    assert _cli(["status", "--json", "--strict"]) == 1
    rows = _status_rows(capsys)
    assessed = {row["assessment"] for row in rows.values()}
    assert "dormant" in assessed and "n/a" in assessed

    # Point every judged instrument at a fresh file; n/a rows must stay ignored.
    for inst in instrument_registry.INSTRUMENTS:
        if inst.state in traces.JUDGED_STATES:
            monkeypatch.setitem(traces.TRACES, inst.key,
                                (traces.HomeFile("fired/*.json"),))
    fired = home / "fired"
    fired.mkdir()
    (fired / "probe.json").write_text("{}", encoding="utf-8")

    assert _cli(["status", "--json", "--strict"]) == 0
    rows = _status_rows(capsys)
    assert all(row["assessment"] != "dormant" for row in rows.values())
    assert any(row["assessment"] == "n/a" for row in rows.values())


def test_status_table_and_help(monkeypatch, tmp_path, capsys):
    home = _status_home(monkeypatch, tmp_path)
    _certify_run(home)

    assert _cli(["status", "--help"]) == 0
    assert "status [--days N] [--json] [--strict]" in capsys.readouterr().out

    assert _cli(["status"]) == 0
    lines = capsys.readouterr().out.splitlines()
    assert lines[0] == "key\tstate\ttraces\tnewest\tassessment"
    assert any(line.startswith("①\t") for line in lines)


def test_status_survives_a_home_without_runs_or_db(monkeypatch, tmp_path, capsys):
    home = _status_home(monkeypatch, tmp_path)

    assert _cli(["status", "--json"]) == 0
    rows = _status_rows(capsys)
    assert all(row["traces"] == 0 for row in rows.values())
    assert not (home / "state.db").exists(), "status opened a write-mode DB"


def test_status_rejects_bad_days_and_unknown_flags(monkeypatch, tmp_path, capsys):
    _status_home(monkeypatch, tmp_path)

    assert _cli(["status", "--days"]) == 2
    assert "--days requires" in capsys.readouterr().err
    assert _cli(["status", "--days", "abc"]) == 2
    assert "--days must be an integer" in capsys.readouterr().err
    assert _cli(["status", "--days", "-1"]) == 2
    assert "--days must be >= 0" in capsys.readouterr().err
    assert _cli(["status", "--bogus"]) == 2
    assert "unknown flag" in capsys.readouterr().err
    assert _cli(["status", "extra"]) == 2
    assert "unexpected argument" in capsys.readouterr().err


# ── sweep ────────────────────────────────────────────────────────────────────
#
# `sweep` runs the four promotion guards in shadow, independent of `apply`. The
# guards are stubbed at their home module so these probes grade the CLI's
# wiring: which classes it sweeps, the arguments it passes, the record it
# writes, and the fail-closed path that never reaches the guards.

SWEEP_GUARD_RESULT = {
    "mode": "shadow",
    "decision_in": "promoted",
    "decision_out": "promoted",
    "would_change": False,
    "reasons": [],
    "guards": {
        "verifier_audit": {"ok": True, "flags": []},
        "gate_hackability": {"over_threshold": [], "max": 0.25},
        "judge_validity": {"valid": True},
        "oracle_integrity": {"pass": True},
    },
}


def _sweep_home(monkeypatch, tmp_path):
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("MINI_ORK_HOME", str(home))
    monkeypatch.delenv("MINI_ORK_DB", raising=False)
    monkeypatch.delenv("MO_PROMOTION_GUARDS", raising=False)
    return home


def _sweep_db(tmp_path, runs):
    """A DB with only the ``task_runs`` columns the sweep reads."""
    db = tmp_path / "state.db"
    con = sqlite3.connect(str(db))
    try:
        con.execute(
            "CREATE TABLE task_runs (id TEXT PRIMARY KEY, "
            "task_class TEXT NOT NULL, recipe TEXT, kickoff_path TEXT, "
            "status TEXT, created_at INTEGER, updated_at INTEGER)"
        )
        for index, (task_class, created_at) in enumerate(runs):
            con.execute(
                "INSERT INTO task_runs (id, task_class, recipe, kickoff_path, "
                "status, created_at, updated_at) "
                "VALUES (?, ?, 'code-fix', ?, 'published', ?, ?)",
                (f"run-{index}", task_class, f"/tmp/run-{index}/kickoff.md",
                 created_at, created_at),
            )
        con.commit()
    finally:
        con.close()
    return db


def _stub_guards(monkeypatch, result=None):
    from mini_ork.gates import promotion_gate

    calls = []

    def fake_instrument_guards(db_path, candidate_id, task_class, decision,
                               *, mode=None):
        calls.append({
            "db_path": db_path,
            "candidate_id": candidate_id,
            "task_class": task_class,
            "decision": decision,
            "mode": mode,
        })
        return dict(result if result is not None else SWEEP_GUARD_RESULT)

    monkeypatch.setattr(
        promotion_gate, "instrument_guards", fake_instrument_guards)
    return calls


def test_sweep_calls_the_guards_for_each_recent_class_plus_all(
        tmp_path, monkeypatch):
    _sweep_home(monkeypatch, tmp_path)
    now = int(time.time())
    db = _sweep_db(tmp_path, [("code_fix", now), ("bug_audit", now)])
    calls = _stub_guards(monkeypatch)

    assert _cli(["sweep", "--db", str(db)]) == 0

    assert len(calls) == 3
    by_class = {call["task_class"]: call for call in calls}
    assert set(by_class) == {"code_fix", "bug_audit", None}
    for call in calls:
        assert call["mode"] == "shadow"
        assert call["decision"] == "promoted"
        assert Path(call["db_path"]).resolve() == db.resolve()
    assert by_class["code_fix"]["candidate_id"] == "sweep:code_fix"
    assert by_class["bug_audit"]["candidate_id"] == "sweep:bug_audit"
    assert by_class[None]["candidate_id"] == "sweep:all"


def test_sweep_stays_shadow_even_when_the_knob_says_enforce(
        tmp_path, monkeypatch):
    _sweep_home(monkeypatch, tmp_path)
    monkeypatch.setenv("MO_PROMOTION_GUARDS", "enforce")
    db = _sweep_db(tmp_path, [("code_fix", int(time.time()))])
    calls = _stub_guards(monkeypatch)

    assert _cli(["sweep", "--db", str(db)]) == 0

    assert calls
    assert all(call["mode"] == "shadow" for call in calls)


def test_sweep_missing_db_fails_closed_without_calling_the_guards(
        tmp_path, monkeypatch, capsys):
    home = _sweep_home(monkeypatch, tmp_path)
    calls = _stub_guards(monkeypatch)

    assert _cli(["sweep", "--db", str(tmp_path / "no-such.db")]) == 2
    assert capsys.readouterr().err.strip()
    assert calls == []
    assert not (home / "instrument-sweeps").exists()

    # The same rule for a path from MINI_ORK_DB ...
    monkeypatch.setenv("MINI_ORK_DB", str(tmp_path / "also-missing.db"))
    assert _cli(["sweep"]) == 2
    assert capsys.readouterr().err.strip()
    assert calls == []

    # ... and for the <MINI_ORK_HOME>/state.db default.
    monkeypatch.delenv("MINI_ORK_DB", raising=False)
    assert _cli(["sweep"]) == 2
    assert capsys.readouterr().err.strip()
    assert calls == []


def test_sweep_writes_one_record_under_home_listing_every_class(
        tmp_path, monkeypatch):
    home = _sweep_home(monkeypatch, tmp_path)
    now = int(time.time())
    db = _sweep_db(tmp_path, [("code_fix", now), ("bug_audit", now)])
    _stub_guards(monkeypatch)

    assert _cli(["sweep", "--db", str(db)]) == 0

    files = sorted((home / "instrument-sweeps").glob("*.json"))
    assert len(files) == 1
    record = json.loads(files[0].read_text(encoding="utf-8"))
    assert record["swept_at"]
    assert Path(record["db"]).resolve() == db.resolve()
    entries = record["classes"]
    assert {entry["task_class"] for entry in entries} == {
        "code_fix", "bug_audit", None}
    for entry in entries:
        assert entry["result"]["mode"] == "shadow"


def test_sweep_task_class_flag_sweeps_only_the_named_class(
        tmp_path, monkeypatch):
    _sweep_home(monkeypatch, tmp_path)
    now = int(time.time())
    db = _sweep_db(tmp_path, [("code_fix", now), ("bug_audit", now)])
    calls = _stub_guards(monkeypatch)

    assert _cli(
        ["sweep", "--db", str(db), "--task-class", "code_fix"]) == 0

    assert [call["task_class"] for call in calls] == ["code_fix"]
    assert calls[0]["candidate_id"] == "sweep:code_fix"


def test_sweep_skips_stale_and_empty_classes(tmp_path, monkeypatch):
    _sweep_home(monkeypatch, tmp_path)
    now = int(time.time())
    db = _sweep_db(tmp_path, [
        ("fresh_class", now),
        ("recent_class", now - 29 * 86400),
        ("stale_class", now - 31 * 86400),
        ("", now),
    ])
    calls = _stub_guards(monkeypatch)

    assert _cli(["sweep", "--db", str(db)]) == 0

    assert {call["task_class"] for call in calls} == {
        "fresh_class", "recent_class", None}


def test_sweep_json_prints_the_record_and_still_writes_it(
        tmp_path, monkeypatch, capsys):
    home = _sweep_home(monkeypatch, tmp_path)
    db = _sweep_db(tmp_path, [("code_fix", int(time.time()))])
    calls = _stub_guards(monkeypatch)

    assert _cli(["sweep", "--db", str(db), "--json"]) == 0

    payload = json.loads(capsys.readouterr().out)
    assert Path(payload["db"]).resolve() == db.resolve()
    assert {entry["task_class"] for entry in payload["classes"]} == {
        "code_fix", None}
    assert len(list((home / "instrument-sweeps").glob("*.json"))) == 1
    assert calls


def test_sweep_exits_zero_when_a_guard_would_downgrade(tmp_path, monkeypatch):
    _sweep_home(monkeypatch, tmp_path)
    db = _sweep_db(tmp_path, [("code_fix", int(time.time()))])
    _stub_guards(monkeypatch, result=dict(
        SWEEP_GUARD_RESULT, would_change=True, decision_out="quarantined"))

    assert _cli(["sweep", "--db", str(db)]) == 0

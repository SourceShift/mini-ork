"""Trace probes for the verification instruments (report-only).

``mini_ork/verify/instrument_traces.py`` is the write-side companion to the
instrument registry: it maps each registry key to the artifact its producer
leaves, and says whether that artifact appeared in a window. These tests pin the
kickoff's Done When 1, 2, 4 and 6 against a fixture home and a fixture DB.
"""
from __future__ import annotations

import json
import os
import sqlite3
import time

import pytest

from mini_ork.verify import instrument_registry
from mini_ork.verify import instrument_traces as traces

REG_KEYS = [inst.key for inst in instrument_registry.INSTRUMENTS]
DAY = 86400


def _home(tmp_path):
    home = tmp_path / "home"
    home.mkdir()
    return home


def _certify(home, run_id="run-x", name="certify_terms.json", doc=None, mtime=None):
    run = home / "runs" / run_id
    run.mkdir(parents=True, exist_ok=True)
    path = run / name
    payload = doc if doc is not None else {
        "status": "ran", "mode": "shadow", "would_block": False,
    }
    path.write_text(json.dumps(payload), encoding="utf-8")
    if mtime is not None:
        os.utime(path, (mtime, mtime))
    return path


# ── Done When 6: every registry entry is either traced or explained ──────────

def test_every_registry_key_is_traced_or_explained():
    untraced = [k for k in REG_KEYS
                if k not in traces.TRACES and k not in traces.UNTRACEABLE]
    assert not untraced, f"registry keys with no probe and no reason: {untraced}"
    for key, probes in traces.TRACES.items():
        assert isinstance(probes, tuple), key
        for probe in probes:
            assert isinstance(probe, (traces.HomeFile, traces.RunFile,
                                      traces.DbRows)), key
    for key, reason in traces.UNTRACEABLE.items():
        assert reason.strip(), f"{key}: empty reason"
        assert not traces.TRACES.get(key), f"{key}: has both probes and a reason"


# ── Done When 1: the minimal fixture fires ①② and leaves ③ with no trace ────

def test_minimal_fixture_fires_relations_and_differential_only(tmp_path):
    home = _home(tmp_path)
    now = time.time()
    _certify(home, mtime=now)
    db = tmp_path / "state.db"

    for key in ("①", "②"):
        result = traces.collect(key, home, db, since_epoch=now - DAY)
        assert result["traces"] >= 1, key
        assert result["newest"] is not None, key

    assert traces.collect("③", home, db, since_epoch=now - DAY)["traces"] == 0

    # ⑥ is opt-in: reported, never judged — zero traces is not "dormant".
    assert traces.assessment("⑥", instrument_registry.by_key("⑥").state, 0) == "n/a"
    for inst in instrument_registry.INSTRUMENTS:
        if inst.state == "orphan":
            assert traces.assessment(inst.key, inst.state, 0) == "n/a", inst.key


# ── Done When 2: the window is what separates firing from dormant ────────────

def test_window_excludes_a_trace_older_than_it(tmp_path):
    home = _home(tmp_path)
    db = tmp_path / "state.db"
    now = time.time()
    _certify(home, mtime=now - 10 * DAY)

    assert traces.collect("①", home, db, since_epoch=now - DAY)["traces"] == 0
    assert traces.collect("①", home, db, since_epoch=now - 11 * DAY)["traces"] == 1


# ── Done When 4: a missing home, runs dir, DB or table is zero, not a crash ─

def test_missing_home_db_and_table_count_zero_without_raising(tmp_path):
    now = time.time()
    home = tmp_path / "no-such-home"
    db = tmp_path / "missing-dir" / "state.db"
    for key in REG_KEYS:
        result = traces.collect(key, home, db, since_epoch=now)
        assert set(result) == {"traces", "newest", "probes"}, key
        assert result["traces"] == 0, key
        assert result["newest"] is None, key
        assert isinstance(result["probes"], list), key
        if traces.TRACES.get(key):
            assert result["probes"], f"{key}: a configured probe that found nothing is noted"
    assert not home.exists(), "collect() created the fixture home"
    assert not db.exists(), "collect() created the DB path"

    # A real DB that simply lacks the queried table.
    home2 = _home(tmp_path)
    db2 = tmp_path / "real.db"
    con = sqlite3.connect(str(db2))
    try:
        con.execute("CREATE TABLE unrelated_table_xyz (id INTEGER)")
        con.commit()
    finally:
        con.close()
    for key in REG_KEYS:
        result = traces.collect(key, home2, db2, since_epoch=now)
        assert result["traces"] == 0, key
        assert result["newest"] is None, key


def test_collect_never_creates_the_database(tmp_path):
    home = _home(tmp_path)
    now = time.time()
    _certify(home, mtime=now)
    db = tmp_path / "state.db"

    traces.collect("⑨", home, db, since_epoch=now)
    assert not db.exists(), "collect() opened a write-mode connection"

    result = traces.collect("①", home, db, since_epoch=now)
    assert result["traces"] == 1


# ── probe mechanics ──────────────────────────────────────────────────────────

def test_runfile_counts_only_files_with_the_top_level_key(tmp_path, monkeypatch):
    home = _home(tmp_path)
    db = tmp_path / "state.db"
    now = time.time()
    path = _certify(home, name="payload.json", doc={"terms": [1]}, mtime=now)

    probe = traces.RunFile("payload.json", key="terms")
    with pytest.raises(AttributeError):
        probe.name = "other.json"  # frozen dataclass
    monkeypatch.setitem(traces.TRACES, "spec:keyed", (probe,))
    assert traces.collect("spec:keyed", home, db, since_epoch=now - DAY)["traces"] == 1

    path.write_text(json.dumps({"other": 1}), encoding="utf-8")
    os.utime(path, (now, now))
    assert traces.collect("spec:keyed", home, db, since_epoch=now - DAY)["traces"] == 0

    path.write_text("not json at all", encoding="utf-8")
    os.utime(path, (now, now))
    assert traces.collect("spec:keyed", home, db, since_epoch=now - DAY)["traces"] == 0

    # Without a key, any file of that name under runs/*/ counts.
    monkeypatch.setitem(traces.TRACES, "spec:any", (traces.RunFile("payload.json"),))
    assert traces.collect("spec:any", home, db, since_epoch=now - DAY)["traces"] == 1


def test_scan_is_bounded_to_the_500_newest_run_dirs(tmp_path, monkeypatch):
    home = _home(tmp_path)
    db = tmp_path / "state.db"
    monkeypatch.setitem(traces.TRACES, "spec:bound", (traces.RunFile("trace.json"),))

    now = time.time()
    t0 = now - DAY
    for i in range(505):
        run = home / "runs" / f"run-{i:04d}"
        run.mkdir(parents=True)
        if i <= 5:
            # The six oldest dirs; only run-0005 is among the newest 500.
            path = run / "trace.json"
            path.write_text("{}", encoding="utf-8")
            os.utime(path, (t0 + i * 10, t0 + i * 10))
        # Set the dir mtime after creating the file: file creation bumps it.
        os.utime(run, (t0 + i * 10, t0 + i * 10))

    result = traces.collect("spec:bound", home, db, since_epoch=now - 2 * DAY)
    assert result["traces"] == 1
    assert result["newest"] == pytest.approx(t0 + 50, abs=2)


def test_bounded_scan_dates_a_dir_by_its_artifact(tmp_path, monkeypatch):
    """Creating the probe file bumps the parent dir's mtime to "now".

    That bump must not drag a stale run dir into the newest 500: the run is as
    new as the artifact the probe looks for, not as the directory.
    """
    home = _home(tmp_path)
    db = tmp_path / "state.db"
    monkeypatch.setitem(traces.TRACES, "spec:bumped", (traces.RunFile("trace.json"),))

    now = time.time()
    t0 = now - DAY
    for i in range(505):
        run = home / "runs" / f"run-{i:04d}"
        run.mkdir(parents=True)
        os.utime(run, (t0 + i * 10, t0 + i * 10))
        if i <= 5:
            path = run / "trace.json"
            path.write_text("{}", encoding="utf-8")
            os.utime(path, (t0 + i * 10, t0 + i * 10))
            # No second utime on the dir: file creation just bumped it.

    result = traces.collect("spec:bumped", home, db, since_epoch=now - 2 * DAY)
    assert result["traces"] == 1
    assert result["newest"] == pytest.approx(t0 + 50, abs=2)


def test_scan_orders_by_mtime_not_name(tmp_path, monkeypatch):
    """Run ids are not uniformly timestamp-prefixed, so name order is not age.

    A fresh ``run-*`` dir sorts *after* every ``wt-*`` dir descending, so a
    name-sorted bound would drop the only run that fired today.
    """
    home = _home(tmp_path)
    db = tmp_path / "state.db"
    monkeypatch.setitem(traces.TRACES, "spec:bound", (traces.RunFile("trace.json"),))

    now = time.time()
    old = now - 60 * DAY
    for i in range(505):
        run = home / "runs" / f"wt-old-slug-{i:04d}"
        run.mkdir(parents=True)
        os.utime(run, (old - i, old - i))

    fresh = home / "runs" / "run-0001"
    fresh.mkdir()
    path = fresh / "trace.json"
    path.write_text("{}", encoding="utf-8")
    os.utime(path, (now, now))
    os.utime(fresh, (now, now))

    result = traces.collect("spec:bound", home, db, since_epoch=now - DAY)
    assert result["traces"] == 1
    assert result["newest"] == pytest.approx(now, abs=2)


def test_certify_record_that_did_not_run_is_not_a_firing(tmp_path):
    home = _home(tmp_path)
    db = tmp_path / "state.db"
    now = time.time()
    # _record_certify writes a record even when the terms skipped or errored;
    # neither is ①/② firing.
    _certify(home, doc={"status": "skipped", "relations": None,
                        "differential": None}, mtime=now)
    for key in ("①", "②"):
        assert traces.collect(key, home, db, since_epoch=now - DAY)["traces"] == 0

    _certify(home, run_id="run-err",
             doc={"status": "error", "relations": None,
                  "differential": None}, mtime=now)
    for key in ("①", "②"):
        assert traces.collect(key, home, db, since_epoch=now - DAY)["traces"] == 0


def _verifier_db(tmp_path, rows):
    """A state.db whose ``verifier_results`` holds ``(name, verdict, created_at)``."""
    db = tmp_path / "state.db"
    db.parent.mkdir(parents=True, exist_ok=True)
    con = sqlite3.connect(str(db))
    try:
        con.execute(
            "CREATE TABLE verifier_results ("
            "result_id TEXT PRIMARY KEY, run_id TEXT, verifier_name TEXT, "
            "verdict TEXT, created_at INTEGER)")
        for index, (name, verdict, created_at) in enumerate(rows):
            con.execute(
                "INSERT INTO verifier_results VALUES (?, 'run-1', ?, ?, ?)",
                (f"vr-{index}", name, verdict, created_at))
        con.commit()
    finally:
        con.close()
    return db


def test_probe_ignores_a_pre_cutoff_vacuous_recorded_pass(tmp_path):
    """A ``pass`` recorded before 8ec15d6f may be a vacuous envelope: not a firing."""
    from mini_ork.learning.reward_audit import VACUOUS_RECORDING_SINCE

    home = _home(tmp_path)
    pre = _verifier_db(
        tmp_path / "pre", [("deception", "pass", VACUOUS_RECORDING_SINCE - 1)])
    post = _verifier_db(
        tmp_path / "post", [("deception", "pass", VACUOUS_RECORDING_SINCE)])

    assert traces.collect("sec:G07-T03", home, pre, since_epoch=0)["traces"] == 0
    assert traces.collect("sec:G07-T03", home, post, since_epoch=0)["traces"] == 1


def test_homefile_counts_each_file_and_dates_by_mtime(tmp_path, monkeypatch):
    home = _home(tmp_path)
    db = tmp_path / "state.db"
    now = time.time()
    logs = home / "logs"
    logs.mkdir()
    old = logs / "a.json"
    fresh = logs / "b.json"
    old.write_text("{}", encoding="utf-8")
    fresh.write_text("{}", encoding="utf-8")
    os.utime(old, (now - 100, now - 100))
    os.utime(fresh, (now - 50, now - 50))

    monkeypatch.setitem(traces.TRACES, "spec:home", (traces.HomeFile("logs/*.json"),))
    result = traces.collect("spec:home", home, db, since_epoch=now - DAY)
    assert result["traces"] == 2
    assert result["newest"] == pytest.approx(now - 50, abs=2)

    result = traces.collect("spec:home", home, db, since_epoch=now - 60)
    assert result["traces"] == 1
    assert result["newest"] == pytest.approx(now - 50, abs=2)

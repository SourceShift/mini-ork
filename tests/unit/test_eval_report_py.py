"""Unit + CLI tests for ``mini-ork eval-report`` (mini_ork.eval_report).

Every fixture is a minimal SQLite database built in ``tmp_path`` with exactly
the columns the kickoff lists; the real ``.mini-ork/state.db`` is never read.
"""
from __future__ import annotations

import copy
import hashlib
import json
import sqlite3
import time
from datetime import datetime
from pathlib import Path

import pytest

import mini_ork.cli.eval_report_cmd as erc
import mini_ork.eval_report as er
import mini_ork.version

NOW = 2_000_000_000
SIGNING_KEY = "k" * 32

DEFAULT_GATES = {
    "min_runs": 5,
    "min_delivery_rate": 0.8,
    "max_vacuous_rate": 0.05,
    "min_verifier_pass_rate": None,
    "max_p95_cost_usd": None,
    "max_p95_duration_s": None,
}

_SCHEMA = """
CREATE TABLE task_runs (
    id INTEGER PRIMARY KEY, recipe TEXT, status TEXT, verdict TEXT,
    cost_usd REAL, duration_ms INTEGER, created_at INTEGER,
    ended_at INTEGER, artifact_hash TEXT);
CREATE TABLE execution_traces (run_id INTEGER, status TEXT);
CREATE TABLE verifier_results (run_id INTEGER, verifier_name TEXT, verdict TEXT,
    is_false_positive INTEGER, is_false_negative INTEGER);
CREATE TABLE node_attempts (run_id INTEGER, node_id TEXT, node_type TEXT,
    result TEXT, failure_class TEXT, cost_usd REAL);
CREATE TABLE llm_calls (run_id INTEGER, lane TEXT, model_id TEXT, cost_usd REAL);
"""

_ALL_TABLES = ("task_runs", "execution_traces", "verifier_results",
               "node_attempts", "llm_calls")


class Db:
    def __init__(self, path, *, without=()):
        self.path = Path(path)
        self._cx = sqlite3.connect(str(self.path))
        missing = set(without)
        for statement in [s.strip() for s in _SCHEMA.split(";") if s.strip()]:
            head = statement.split("\n")[0].split()
            created = [token for token in head if token in _ALL_TABLES]
            if created and created[0] in missing:
                continue
            self._cx.execute(statement)
        self._cx.commit()

    def run(self, rid, *, recipe="r", status="published", verdict=None,
            cost_usd=0.0, duration_ms=0, created_at=None, ended_at=None):
        self._cx.execute(
            "INSERT INTO task_runs (id, recipe, status, verdict, cost_usd,"
            " duration_ms, created_at, ended_at, artifact_hash)"
            " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (rid, recipe, status, verdict, cost_usd, duration_ms,
             NOW - 3600 if created_at is None else created_at, ended_at, "h"))
        self._cx.commit()

    def trace(self, rid, status):
        self._cx.execute("INSERT INTO execution_traces (run_id, status)"
                         " VALUES (?, ?)", (rid, status))
        self._cx.commit()

    def verifier(self, rid, *, name="v1", verdict="pass", fp=0, fn=0):
        self._cx.execute(
            "INSERT INTO verifier_results (run_id, verifier_name, verdict,"
            " is_false_positive, is_false_negative) VALUES (?, ?, ?, ?, ?)",
            (rid, name, verdict, fp, fn))
        self._cx.commit()

    def node(self, rid, node_id, *, result="success", failure_class=None):
        self._cx.execute(
            "INSERT INTO node_attempts (run_id, node_id, node_type, result,"
            " failure_class, cost_usd) VALUES (?, ?, ?, ?, ?, ?)",
            (rid, node_id, "implementer", result, failure_class, 0.0))
        self._cx.commit()

    def call(self, rid, lane, *, cost_usd=0.0):
        self._cx.execute(
            "INSERT INTO llm_calls (run_id, lane, model_id, cost_usd)"
            " VALUES (?, ?, ?, ?)", (rid, lane, "m1", cost_usd))
        self._cx.commit()

    def close(self):
        self._cx.close()


def _report(db_path, *, gates=None, since_days=30, last=None):
    collected = er.collect(str(db_path), "r", since_days=since_days,
                           last=last, now=NOW)
    return er.compute(collected, gates or DEFAULT_GATES)


def _metric(report, name):
    for container in (report.get("metrics"), report.get("counts"), report):
        if isinstance(container, dict) and name in container:
            return container[name]
    raise AssertionError(f"{name!r} not found")


def _home(tmp_path, name="home"):
    home = Path(tmp_path) / name
    home.mkdir(parents=True, exist_ok=True)
    return home


def _write(home, rel, text):
    path = Path(home) / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


def _ready_home(tmp_path):
    """6 considered runs: 5 published + 1 failed, plus excluded runs."""
    home = _home(tmp_path)
    db = Db(home / "state.db")
    for index, rid in enumerate(range(11, 17)):
        db.run(rid, status="published" if rid <= 15 else "failed",
               cost_usd=1.0, duration_ms=5000 + index * 100,
               created_at=NOW - (100 - rid) * 60,
               ended_at=NOW - (100 - rid) * 60 + 60)
    db.run(90, recipe="other", status="published", created_at=NOW - 30)
    db.run(91, status="executing", created_at=NOW - 20)
    db.close()
    return home


def _cli_json(monkeypatch, capsys, home, extra=()):
    monkeypatch.setenv("MINI_ORK_HOME", str(home))
    monkeypatch.delenv("MINI_ORK_DB", raising=False)
    rc = erc.main(["r", "--format", "json", *extra])
    return rc, json.loads(capsys.readouterr().out)


# ── population / verdict ─────────────────────────────────────────────────────

def test_ready_verdict_delivery_and_exclusions(tmp_path):
    home = _ready_home(tmp_path)
    report = _report(home / "state.db")
    assert report["verdict"] == "READY"
    assert report["failed_gates"] == []
    assert _metric(report, "delivery_rate") == pytest.approx(0.8333, abs=1e-3)
    ids = {entry["id"] for entry in report["runs"]}
    assert ids == {11, 12, 13, 14, 15, 16}  # other recipe + LIVE excluded


def test_insufficient_data_below_min_runs(tmp_path):
    db = Db(tmp_path / "state.db")
    for rid in range(41, 44):
        db.run(rid, created_at=NOW - rid * 60)
    db.close()
    assert _report(tmp_path / "state.db")["verdict"] == "INSUFFICIENT_DATA"


def test_not_needed_and_superseded_excluded_from_denominator(tmp_path):
    db = Db(tmp_path / "state.db")
    for rid in range(31, 35):
        db.run(rid, created_at=NOW - rid * 60)
    db.run(35, status="failed", created_at=NOW - 35 * 60)
    db.run(36, status="not_needed", created_at=NOW - 36 * 60)
    db.run(37, status="superseded", created_at=NOW - 37 * 60)
    db.close()
    report = _report(tmp_path / "state.db")
    assert _metric(report, "delivery_rate") == pytest.approx(0.8, abs=1e-9)
    assert report["counts"]["not_needed"] == 1
    assert report["counts"]["superseded"] == 1


# ── vacuous ──────────────────────────────────────────────────────────────────

def test_vacuous_from_execution_traces_and_verifiers(tmp_path):
    db = Db(tmp_path / "state.db")
    for rid in range(11, 16):
        db.run(rid, created_at=NOW - rid * 60)
    db.run(16, status="failed", created_at=NOW - 16 * 60)
    db.trace(11, "vacuous")
    db.verifier(12, verdict="vacuous")
    db.close()
    report = _report(tmp_path / "state.db")
    assert _metric(report, "vacuous_rate") == pytest.approx(2 / 6, abs=1e-9)


def test_vacuous_gate_not_ready(tmp_path):
    db = Db(tmp_path / "state.db")
    for rid in range(11, 16):
        db.run(rid, created_at=NOW - rid * 60)
    db.run(16, status="failed", created_at=NOW - 16 * 60)
    db.trace(12, "vacuous")
    db.close()
    report = _report(tmp_path / "state.db")
    assert report["verdict"] == "NOT_READY"
    assert report["failed_gates"][0]["gate"] == "max_vacuous_rate"
    assert report["failed_gates"][0]["actual"] == pytest.approx(1 / 6, abs=1e-3)


def test_excluded_runs_do_not_count_vacuous(tmp_path):
    db = Db(tmp_path / "state.db")
    for rid in range(11, 16):
        db.run(rid, created_at=NOW - rid * 60)
    db.run(16, status="failed", created_at=NOW - 16 * 60)
    db.run(17, status="not_needed", created_at=NOW - 17 * 60)
    db.trace(17, "vacuous")
    db.close()
    report = _report(tmp_path / "state.db")
    assert _metric(report, "vacuous_rate") == 0.0


# ── verifier metrics ─────────────────────────────────────────────────────────

def test_verifier_pass_rate_and_annotations(tmp_path):
    db = Db(tmp_path / "state.db")
    for rid in range(51, 56):
        db.run(rid, created_at=NOW - rid * 60)
    db.run(56, status="failed", created_at=NOW - 56 * 60)
    for rid in (51, 52, 53):
        db.verifier(rid, verdict="pass")
    db.verifier(54, verdict="fail", fp=1)
    db.verifier(55, verdict="indeterminate")
    db.verifier(51, name="v2", verdict="pass", fn=1)
    db.close()
    report = _report(tmp_path / "state.db")
    assert _metric(report, "verifier_pass_rate") == pytest.approx(4 / 5)
    assert _metric(report, "false_positives") == 1
    assert _metric(report, "false_negatives") == 1


def test_verifier_pass_rate_null_when_none(tmp_path):
    db = Db(tmp_path / "state.db")
    for rid in range(51, 56):
        db.run(rid, created_at=NOW - rid * 60)
    db.close()
    assert _metric(_report(tmp_path / "state.db"),
                   "verifier_pass_rate") is None


def test_reviewer_verdicts_none_bucket(tmp_path):
    db = Db(tmp_path / "state.db")
    db.run(71, verdict="APPROVE", created_at=NOW - 1)
    db.run(72, verdict="APPROVE", created_at=NOW - 2)
    db.run(73, verdict="ESCALATE", created_at=NOW - 3)
    db.run(74, verdict=None, created_at=NOW - 4)
    db.run(75, verdict=None, created_at=NOW - 5)
    db.run(76, status="failed", verdict=None, created_at=NOW - 6)
    db.close()
    verdicts = _metric(_report(tmp_path / "state.db"), "reviewer_verdicts")
    assert verdicts == {"APPROVE": 2, "ESCALATE": 1, "none": 3}


# ── cost / duration ──────────────────────────────────────────────────────────

def test_cost_llm_sum_with_fallback(tmp_path):
    db = Db(tmp_path / "state.db")
    db.run(81, cost_usd=99.0, created_at=NOW - 1)
    db.call(81, "impl", cost_usd=0.40)
    db.call(81, "impl", cost_usd=0.60)
    db.run(82, cost_usd=2.5, created_at=NOW - 2)
    db.close()
    report = _report(tmp_path / "state.db")
    by_id = {entry["id"]: entry for entry in report["runs"]}
    assert by_id[81]["cost_usd"] == pytest.approx(1.0)
    assert by_id[82]["cost_usd"] == pytest.approx(2.5)
    assert _metric(report, "cost_total_usd") == pytest.approx(3.5)


def test_cost_percentiles_nearest_rank(tmp_path):
    db = Db(tmp_path / "state.db")
    for offset, rid in enumerate(range(101, 121), start=1):
        db.run(rid, cost_usd=float(offset), created_at=NOW - offset)
    db.close()
    report = _report(tmp_path / "state.db")
    # nearest-rank on 1..20: p50 -> rank 10 -> 10; p95 -> rank 19 -> 19.
    assert _metric(report, "cost_total_usd") == pytest.approx(210.0)
    assert _metric(report, "cost_p50_usd") == pytest.approx(10.0)
    assert _metric(report, "cost_p95_usd") == pytest.approx(19.0)


def test_duration_fallback_and_percentiles(tmp_path):
    db = Db(tmp_path / "state.db")
    db.run(91, duration_ms=5000, created_at=NOW - 600, ended_at=None)
    db.run(92, duration_ms=7000, created_at=NOW - 700, ended_at=None)
    db.run(93, duration_ms=0, created_at=NOW - 640, ended_at=NOW - 620)
    db.close()
    report = _report(tmp_path / "state.db")
    assert _metric(report, "duration_p50_s") == pytest.approx(7.0)
    assert _metric(report, "duration_p95_s") == pytest.approx(20.0)


# ── failing nodes / lanes / runs ─────────────────────────────────────────────

def test_failing_nodes_dominant_class_ordered(tmp_path):
    db = Db(tmp_path / "state.db")
    for rid in range(11, 16):
        db.run(rid, created_at=NOW - rid * 60)
    db.node(11, "nodeA", result="failure", failure_class="timeout")
    db.node(12, "nodeA", result="failure", failure_class="timeout")
    db.node(13, "nodeA", result="failure", failure_class="panic")
    db.node(11, "nodeB", result="failure", failure_class="compile")
    db.node(12, "nodeB", result="failure", failure_class="compile")
    db.node(11, "nodeC", result="success")
    db.close()
    nodes = _report(tmp_path / "state.db")["failing_nodes"]
    assert nodes[0]["node_id"] == "nodeA"
    assert nodes[0]["failure_class"] == "timeout"
    assert [entry["node_id"] for entry in nodes] == ["nodeA", "nodeB"]


def test_lanes_sorted_by_cost_desc(tmp_path):
    db = Db(tmp_path / "state.db")
    for rid in range(11, 16):
        db.run(rid, created_at=NOW - rid * 60)
    db.call(11, "impl", cost_usd=1.0)
    db.call(12, "impl", cost_usd=1.0)
    db.call(13, "impl", cost_usd=1.0)
    db.call(11, "review", cost_usd=2.0)
    db.call(14, "plan", cost_usd=0.5)
    db.call(14, "plan", cost_usd=0.5)
    db.close()
    lanes = _report(tmp_path / "state.db")["lanes"]
    assert [entry["lane"] for entry in lanes] == ["impl", "review", "plan"]
    assert lanes[0]["calls"] == 3
    assert lanes[0]["cost_usd"] == pytest.approx(3.0)


def test_runs_entry_shape(tmp_path):
    db = Db(tmp_path / "state.db")
    db.run(95, verdict="APPROVE", cost_usd=1.25, duration_ms=4000,
           created_at=NOW - 1)
    db.close()
    runs = _report(tmp_path / "state.db")["runs"]
    assert set(runs[0]) == {"id", "status", "verdict", "cost_usd", "duration_s"}
    assert runs[0]["id"] == 95
    assert runs[0]["verdict"] == "APPROVE"
    assert runs[0]["cost_usd"] == pytest.approx(1.25)
    assert runs[0]["duration_s"] == pytest.approx(4.0)


# ── degradation / gates ──────────────────────────────────────────────────────

def test_missing_node_attempts_table_warns(tmp_path):
    db = Db(tmp_path / "state.db", without=("node_attempts",))
    for rid in range(11, 16):
        db.run(rid, created_at=NOW - rid * 60)
    db.close()
    report = _report(tmp_path / "state.db")
    assert "node_attempts" in json.dumps(report["warnings"])
    assert report["failing_nodes"] == []


def test_load_gates_defaults_merge_and_unknown(tmp_path):
    bare = _home(tmp_path, "bare")
    assert er.load_gates(bare) == dict(DEFAULT_GATES)

    home = _home(tmp_path, "configured")
    explicit = _write(home, "gates.yaml", "min_runs: 3\nmin_delivery_rate: 0.5\n")
    merged = er.load_gates(home, explicit)
    assert merged["min_runs"] == 3
    assert merged["min_delivery_rate"] == 0.5
    assert merged["max_vacuous_rate"] == DEFAULT_GATES["max_vacuous_rate"]

    _write(home, "config/release-gates.yaml", "min_runs: 7\n")
    assert er.load_gates(home)["min_runs"] == 7

    bad = _write(home, "bad.yaml", "bogus_gate_key: 1\n")
    with pytest.raises(ValueError, match="bogus_gate_key"):
        er.load_gates(home, bad)


def test_null_gate_not_applied(tmp_path):
    db = Db(tmp_path / "state.db")
    for rid in range(11, 15):
        db.run(rid, created_at=NOW - rid * 60)
    db.trace(11, "vacuous")
    db.close()
    gates = dict(DEFAULT_GATES, min_runs=3, min_delivery_rate=None,
                 max_vacuous_rate=None)
    collected = er.collect(str(tmp_path / "state.db"), "r", now=NOW)
    report = er.compute(collected, gates)
    assert report["verdict"] == "READY"
    assert report["failed_gates"] == []


# ── report dict, digest, markdown ────────────────────────────────────────────

def test_cli_json_report_keys_and_digest(tmp_path, monkeypatch, capsys):
    home = _ready_home(tmp_path)
    rc, report = _cli_json(monkeypatch, capsys, home)
    assert rc == 0
    expected = {
        "recipe", "window", "generated_at", "engine_version", "tier",
        "counts", "metrics", "gates", "verdict", "failed_gates",
        "failing_nodes", "lanes", "runs", "warnings", "digest",
    }
    assert expected <= set(report)
    assert "signature" not in report
    assert report["tier"] == "simple"
    assert report["engine_version"] == mini_ork.version.__version__
    assert report["window"]["since_days"] == 30
    datetime.fromisoformat(report["generated_at"].replace("Z", "+00:00"))
    payload = {k: v for k, v in report.items()
               if k not in ("digest", "signature")}
    canonical = json.dumps(payload, sort_keys=True, separators=(",", ":"))
    assert report["digest"] == hashlib.sha256(
        canonical.encode("utf-8")).hexdigest()


def test_simple_tier_db_is_absolute(tmp_path, monkeypatch, capsys):
    home = _ready_home(tmp_path)
    _, report = _cli_json(monkeypatch, capsys, home)
    assert report["db"] == str(Path(home / "state.db").resolve())


def test_render_markdown_section_order(tmp_path):
    db = Db(tmp_path / "state.db")
    db.run(987654, recipe="renderrecipe", cost_usd=12.34, duration_ms=5000,
           created_at=NOW - 3)
    db.run(2, recipe="renderrecipe", cost_usd=1.0, duration_ms=4000,
           created_at=NOW - 2)
    db.run(3, recipe="renderrecipe", cost_usd=2.0, duration_ms=6000,
           created_at=NOW - 1)
    db.call(2, "lanelt", cost_usd=3.33)
    db.node(2, "fnode1", result="failure", failure_class="timeout")
    db.close()
    collected = er.collect(str(tmp_path / "state.db"), "renderrecipe", now=NOW)
    report = er.compute(collected, DEFAULT_GATES)
    md = er.render_markdown(report)
    assert md.splitlines()[0].startswith("#")
    assert "renderrecipe" in md.splitlines()[0]
    positions = {
        "verdict": md.find("INSUFFICIENT_DATA"),
        "metrics": md.find("12.34"),
        "nodes": md.find("fnode1"),
        "lanes": md.find("lanelt"),
        "runs": md.find("987654"),
    }
    assert all(pos != -1 for pos in positions.values()), positions
    order = ["verdict", "metrics", "nodes", "lanes", "runs"]
    for before, after in zip(order, order[1:]):
        assert positions[before] < positions[after], (before, after, positions)


# ── verify_report / secure tier ──────────────────────────────────────────────

def test_verify_report_true_then_false(tmp_path, monkeypatch, capsys):
    home = _ready_home(tmp_path)
    _, report = _cli_json(monkeypatch, capsys, home)
    assert er.verify_report(home, report) is True
    tampered = copy.deepcopy(report)
    key = sorted(k for k, v in tampered["metrics"].items()
                 if isinstance(v, (int, float)))[0]
    tampered["metrics"][key] += 1
    assert er.verify_report(home, tampered) is False


def test_invalid_tier_value_exit_2(tmp_path, monkeypatch, capsys):
    home = _ready_home(tmp_path)
    _write(home, "config/eval-report.yaml", "tier: bananas\n")
    monkeypatch.setenv("MINI_ORK_HOME", str(home))
    monkeypatch.delenv("MINI_ORK_DB", raising=False)
    assert erc.main(["r"]) == 2


def test_secure_tier_fail_closed(tmp_path, monkeypatch, capsys):
    home = _ready_home(tmp_path)
    _write(home, "config/eval-report.yaml", "tier: secure\n")
    out = tmp_path / "report.md"

    class Env(dict):
        def __init__(self, values, gap=None):
            super().__init__(values)
            self._gap = gap

        def protection_gap(self):
            return self._gap

    for env in (Env({}), Env({"MO_REPORT_SIGNING_KEY": SIGNING_KEY},
                             gap="secrets resolve in the clear")):
        monkeypatch.setenv("MINI_ORK_HOME", str(home))
        monkeypatch.delenv("MINI_ORK_DB", raising=False)
        monkeypatch.setattr(er, "_vault_env", lambda e=env: e)
        assert erc.main(["r", "--out", str(out)]) == 2
        assert not out.exists()
        assert "MO_REPORT_SIGNING_KEY" in capsys.readouterr().err
    assert issubclass(er.ReportConfigError, Exception)


def test_secure_tier_signed_redacted_verifies(tmp_path, monkeypatch, capsys):
    home = _ready_home(tmp_path)
    _write(home, "config/eval-report.yaml", "tier: secure\n")

    class Env(dict):
        def protection_gap(self):
            return None

    env = Env({"MO_REPORT_SIGNING_KEY": SIGNING_KEY})
    monkeypatch.setenv("MINI_ORK_HOME", str(home))
    monkeypatch.delenv("MINI_ORK_DB", raising=False)
    monkeypatch.setattr(er, "_vault_env", lambda: env)
    rc = erc.main(["r", "--format", "json"])
    assert rc == 0
    report = json.loads(capsys.readouterr().out)
    assert len(report["signature"]) == 64
    assert report["db"] == "<home>/state.db"
    text = json.dumps(report)
    assert str(home) not in text
    assert str(Path(home).resolve()) not in text
    assert er.verify_report(home, report) is True


def test_db_bytes_and_mtime_unchanged(tmp_path, monkeypatch, capsys):
    home = _ready_home(tmp_path)
    db_file = home / "state.db"
    before = hashlib.sha256(db_file.read_bytes()).hexdigest()
    stat = db_file.stat()
    monkeypatch.setenv("MINI_ORK_HOME", str(home))
    monkeypatch.delenv("MINI_ORK_DB", raising=False)
    assert erc.main(["r"]) in (0, 1, 3)
    capsys.readouterr()
    assert hashlib.sha256(db_file.read_bytes()).hexdigest() == before
    stat_after = db_file.stat()
    assert stat_after.st_mtime_ns == stat.st_mtime_ns
    assert stat_after.st_size == stat.st_size


# ── CLI surface ──────────────────────────────────────────────────────────────

def test_cli_exit_codes_and_defaults(tmp_path, monkeypatch, capsys):
    home = _ready_home(tmp_path)
    monkeypatch.setenv("MINI_ORK_HOME", str(home))
    monkeypatch.delenv("MINI_ORK_DB", raising=False)
    assert erc.main(["r"]) == 0
    out = capsys.readouterr().out
    assert out.startswith("#") and "READY" in out

    short = _home(tmp_path, "short")
    db = Db(short / "state.db")
    for rid in range(41, 44):
        db.run(rid, cost_usd=1.0, duration_ms=1000,
               created_at=int(time.time()) - 3600)
    db.close()
    monkeypatch.setenv("MINI_ORK_HOME", str(short))
    assert erc.main(["r"]) == 3
    assert "INSUFFICIENT_DATA" in capsys.readouterr().out


def test_cli_not_ready_exit_1(tmp_path, monkeypatch, capsys):
    home = _home(tmp_path)
    db = Db(home / "state.db")
    for rid in range(11, 16):
        db.run(rid, created_at=NOW - rid * 60)
    db.run(16, status="failed", created_at=NOW - 16 * 60)
    db.trace(12, "vacuous")
    db.close()
    monkeypatch.setenv("MINI_ORK_HOME", str(home))
    monkeypatch.delenv("MINI_ORK_DB", raising=False)
    monkeypatch.setattr(time, "time", lambda: NOW)
    assert erc.main(["r"]) == 1
    assert "NOT_READY" in capsys.readouterr().out


def test_cli_unknown_gate_and_missing_db_exit_2(tmp_path, monkeypatch, capsys):
    home = _ready_home(tmp_path)
    _write(home, "config/release-gates.yaml", "no_such_gate: 1\n")
    monkeypatch.setenv("MINI_ORK_HOME", str(home))
    monkeypatch.delenv("MINI_ORK_DB", raising=False)
    assert erc.main(["r"]) == 2

    missing = _home(tmp_path, "empty")
    monkeypatch.setenv("MINI_ORK_HOME", str(missing))
    assert erc.main(["r"]) == 2


def test_cli_out_mode_and_verify(tmp_path, monkeypatch, capsys):
    home = _ready_home(tmp_path)
    monkeypatch.setenv("MINI_ORK_HOME", str(home))
    monkeypatch.delenv("MINI_ORK_DB", raising=False)
    out = tmp_path / "report.json"
    assert erc.main(["r", "--format", "json", "--out", str(out)]) == 0
    assert (out.stat().st_mode & 0o777) == 0o644
    assert str(out) in capsys.readouterr().err

    assert erc.main(["--verify", str(out)]) == 0
    capsys.readouterr()
    report = json.loads(out.read_text(encoding="utf-8"))
    key = sorted(k for k, v in report["metrics"].items()
                 if isinstance(v, (int, float)))[0]
    report["metrics"][key] += 1
    out.write_text(json.dumps(report), encoding="utf-8")
    assert erc.main(["--verify", str(out)]) == 1


def test_cli_since_flag_bounds_window(tmp_path, monkeypatch, capsys):
    home = _home(tmp_path)
    db = Db(home / "state.db")
    db.run(501, cost_usd=1.0, duration_ms=1000,
           created_at=int(time.time()) - 3600)
    db.run(502, cost_usd=1.0, duration_ms=1000,
           created_at=int(time.time()) - 40 * 86400)
    db.close()
    monkeypatch.setenv("MINI_ORK_HOME", str(home))
    monkeypatch.delenv("MINI_ORK_DB", raising=False)
    erc.main(["r", "--format", "json"])
    default = json.loads(capsys.readouterr().out)
    assert [entry["id"] for entry in default["runs"]] == [501]
    erc.main(["r", "--since", "60", "--format", "json"])
    widened = json.loads(capsys.readouterr().out)
    assert [entry["id"] for entry in widened["runs"]] == [501, 502]


def test_cli_mini_ork_db_override(tmp_path, monkeypatch, capsys):
    home = _home(tmp_path)  # no state.db inside
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    db = Db(elsewhere / "state.db")
    for rid in range(11, 17):
        db.run(rid, status="published" if rid <= 15 else "failed",
               cost_usd=1.0, duration_ms=1000, created_at=NOW - rid * 60)
    db.close()
    monkeypatch.setenv("MINI_ORK_HOME", str(home))
    monkeypatch.setenv("MINI_ORK_DB", str(elsewhere / "state.db"))
    monkeypatch.setattr(time, "time", lambda: NOW)
    assert erc.main(["r"]) == 0


# ── registration / module shape ──────────────────────────────────────────────

def test_registry_contains_eval_report():
    import mini_ork.cli.main as main_mod
    assert "eval-report" in main_mod.SUBCOMMAND_REGISTRY
    assert "eval-report" not in main_mod._NATIVE_MODULE_SUBS
    assert "mini_ork.cli.eval_report_cmd" not in set(
        main_mod._NATIVE_MODULE_SUBS.values())


def test_main_guard_and_signature():
    source = Path(erc.__file__).read_text(encoding="utf-8")
    assert "def main(argv=None) -> int" in source
    assert 'raise SystemExit(main())' in source
    tail = source.rstrip().rsplit("\n", 3)[-3:]
    assert any("SystemExit(main())" in line for line in tail)

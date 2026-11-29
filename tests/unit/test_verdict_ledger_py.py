"""Unit tests for the tamper-evident verdict ledger (``mini_ork.verify.ledger``).

One test per kickoff "Done When" item, plus the record-shape and evidence
guarantees the contract pins. Every fixture home lives under ``tmp_path`` and
its ``state.db`` mirrors the production ``task_runs`` shape (migration 0013,
widened by 0076 and 0080), so ``sync``'s read-only queries behave against the
fixture exactly as they would against a real home.
"""
from __future__ import annotations

import hashlib
import hmac
import json
import os
import sqlite3
import subprocess
import sys
from pathlib import Path

import pytest

from mini_ork import run_status
from mini_ork.verify import ledger

REPO_ROOT = Path(ledger.__file__).resolve().parents[2]
SIGNING_KEY = "unit-test-ledger-hmac-key"

_TASK_RUNS_DDL = """
CREATE TABLE IF NOT EXISTS task_runs (
  id                TEXT PRIMARY KEY,
  task_class        TEXT NOT NULL,
  recipe            TEXT,
  workflow_version  TEXT NOT NULL DEFAULT 'latest',
  kickoff_path      TEXT NOT NULL,
  plan_path         TEXT,
  plan_hash         TEXT,
  artifact_path     TEXT,
  artifact_hash     TEXT,
  status            TEXT NOT NULL DEFAULT 'classified'
                    CHECK (status IN ('classified','planned','executing','verifying','reviewing','published','rolled_back','failed','not_needed','superseded')),
  verdict           TEXT
                    CHECK (verdict IN ('APPROVE','REQUEST_CHANGES','ESCALATE','CRASH') OR verdict IS NULL),
  cost_usd          REAL NOT NULL DEFAULT 0,
  duration_ms       INTEGER NOT NULL DEFAULT 0,
  trace_id          TEXT,
  created_at        INTEGER NOT NULL,
  updated_at        INTEGER NOT NULL,
  ended_at          INTEGER,
  parent_epic_id    TEXT,
  notes             TEXT,
  dispatch_config_json TEXT,
  agents_yaml_sha   TEXT,
  fuse_blown_lane   TEXT,
  fuse_consecutive_failures INTEGER NOT NULL DEFAULT 0
);
"""

_PASS_PUBLISH = {"verdict": "pass", "levels_decision": "publish", "levels_ok": True}


# ── fixture world ────────────────────────────────────────────────────────────

def _row(rid, status, created, ended, db_verdict=None, rv=None, files=None,
         no_dir=False):
    return dict(rid=rid, status=status, created=created, ended=ended,
                db_verdict=db_verdict, rv=rv, files=files, no_dir=no_dir)


RUN_A = _row("run-a", "published", 100, 1000, db_verdict="APPROVE",
             rv={"verdict": "pass", "levels_decision": "publish",
                 "levels_ok": True})
RUN_B = _row("run-b", "published", 200, 2000, db_verdict="REQUEST_CHANGES",
             rv={"verdict": "fail", "levels_decision": "publish",
                 "levels_ok": True})
RUN_C = _row("run-c", "failed", 300, 3000)
RUN_LIVE = _row("run-live", "executing", 50, None, rv=dict(_PASS_PUBLISH))
RUN_NODIR = _row("run-nodir", "failed", 700, 7000, no_dir=True)


def _write_state_db(home, rows):
    con = sqlite3.connect(str(home / "state.db"))
    try:
        con.executescript(_TASK_RUNS_DDL)
        for r in rows:
            con.execute(
                "INSERT INTO task_runs (id, task_class, recipe, kickoff_path,"
                " status, verdict, created_at, updated_at, ended_at)"
                " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (r["rid"], "code_fix", "code-fix",
                 str(home / "runs" / r["rid"] / "kickoff.md"),
                 r["status"], r["db_verdict"],
                 r["created"], r["created"], r["ended"]),
            )
        con.commit()
    finally:
        con.close()


def _build_home(tmp_path, rows):
    home = tmp_path / "home"
    home.mkdir(parents=True, exist_ok=True)
    _write_state_db(home, rows)
    for r in rows:
        if r["no_dir"]:
            continue
        run_dir = home / "runs" / r["rid"]
        run_dir.mkdir(parents=True)
        if r["files"] is not None:
            files = dict(r["files"])
        else:
            files = {
                "kickoff.md": f"# Kickoff {r['rid']}\n\nShip the change.\n",
                "plan.json": json.dumps({"run": r["rid"], "steps": 3}) + "\n",
            }
        if r["rv"] is not None:
            files["run-verdict.json"] = json.dumps(r["rv"], indent=2) + "\n"
        for name, content in files.items():
            (run_dir / name).write_text(content, encoding="utf-8")
    return home


def _trio_home(tmp_path):
    return _build_home(tmp_path, [RUN_A, RUN_B, RUN_C, RUN_LIVE, RUN_NODIR])


# ── helpers ──────────────────────────────────────────────────────────────────

def _ledger_file(home):
    return Path(home) / "ledger" / "verdicts.jsonl"


def _records(home):
    path = _ledger_file(home)
    if not path.exists():
        return []
    return [json.loads(line) for line in
            path.read_text(encoding="utf-8").splitlines() if line.strip()]


def _write_records(home, records):
    _ledger_file(home).write_text(
        "".join(json.dumps(r) + "\n" for r in records), encoding="utf-8")


def _canonical(obj):
    return json.dumps(obj, sort_keys=True, separators=(",", ":"))


def _sha(text):
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _file_sha256(path):
    digest = hashlib.sha256()
    with open(path, "rb") as handle:
        for chunk in iter(lambda: handle.read(1 << 20), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _by_id(home):
    return {rec["run_id"]: rec for rec in _records(home)}


def _enable_secure_tier(home):
    config = Path(home) / "config"
    config.mkdir(parents=True, exist_ok=True)
    (config / "ledger.yaml").write_text("tier: secure\n", encoding="utf-8")


class _FakeVault:
    """The ``_vault_env`` seam's shape: mapping access + protection_gap()."""

    def __init__(self, values=None, gap=None):
        self._values = dict(values or {})
        self._gap = gap

    def get(self, key, default=None):
        return self._values.get(key, default)

    def protection_gap(self):
        return self._gap

    def __contains__(self, key):
        return key in self._values


def _cli_env(home):
    env = dict(os.environ)
    for var in ("MINI_ORK_ROOT", "MO_LEDGER_SIGNING_KEY", "MINI_ORK_PROFILE"):
        env.pop(var, None)
    env["MINI_ORK_HOME"] = str(home)
    env["MINI_ORK_DB"] = str(Path(home) / "state.db")
    parts = [str(REPO_ROOT)]
    parts += [p for p in env.get("PYTHONPATH", "").split(os.pathsep) if p]
    env["PYTHONPATH"] = os.pathsep.join(dict.fromkeys(parts))
    return env


def _run_cli(home, *args):
    return subprocess.run(
        [sys.executable, "-m", "mini_ork.cli.ledger_cmd", *args],
        cwd=str(REPO_ROOT), env=_cli_env(home),
        capture_output=True, text=True, timeout=240,
    )


def _json_from_stdout(text):
    start = text.find("{")
    assert start != -1, f"no JSON object in stdout: {text!r}"
    obj, _ = json.JSONDecoder().raw_decode(text[start:])
    return obj


# ── Done When 1: sync appends terminal runs in ended_at order ────────────────

def test_sync_appends_three_in_ended_at_order_and_is_idempotent(tmp_path):
    home = _trio_home(tmp_path)
    assert ledger.sync(home) == ["run-a", "run-b", "run-c"]
    assert [rec["run_id"] for rec in _records(home)] == \
        ["run-a", "run-b", "run-c"]
    assert len(_ledger_file(home).read_text(encoding="utf-8").splitlines()) == 3

    before = _ledger_file(home).read_bytes()
    assert ledger.sync(home) == []
    assert _ledger_file(home).read_bytes() == before


def test_done_when_1_admissions_and_reasons(tmp_path):
    home = _trio_home(tmp_path)
    ledger.sync(home)
    records = _by_id(home)

    assert records["run-a"]["admission"] == "ADMIT"
    assert records["run-a"]["admission_reasons"] == []

    b = records["run-b"]
    assert b["admission"] == "DENY"
    assert any("fail" in reason.lower() for reason in b["admission_reasons"])

    c = records["run-c"]
    assert c["admission"] == "DENY"
    assert any("no run verdict" in reason.lower()
               for reason in c["admission_reasons"])


def test_admission_rule_has_one_reason_per_failed_condition(tmp_path):
    refute = _row("run-refute", "published", 10, 100,
                  rv={"verdict": "pass", "levels_decision": "refute",
                      "levels_ok": True})
    levels = _row("run-levels", "published", 20, 200,
                  rv={"verdict": "pass", "levels_decision": "publish",
                      "levels_ok": False})
    two = _row("run-two", "failed", 30, 300,
               rv={"verdict": "fail", "levels_decision": "publish",
                   "levels_ok": True})
    home = _build_home(tmp_path, [refute, levels, two])
    ledger.sync(home)
    records = _by_id(home)

    assert records["run-refute"]["admission"] == "DENY"
    assert any("refute" in r.lower()
               for r in records["run-refute"]["admission_reasons"])
    assert records["run-levels"]["admission"] == "DENY"
    # failed exactly two conditions: task_status and verdict
    assert len(records["run-two"]["admission_reasons"]) == 2


def test_record_fields_and_null_mapping(tmp_path):
    home = _trio_home(tmp_path)
    ledger.sync(home)
    a, c = _by_id(home)["run-a"], _by_id(home)["run-c"]

    declared = {"seq", "run_id", "recipe", "task_status", "reviewer_verdict",
                "verdict", "levels_decision", "levels_ok", "admission",
                "admission_reasons", "evidence", "proof_ref", "recorded_at",
                "prev_hash", "record_hash"}
    assert declared <= set(a)
    assert a["seq"] == 1
    assert a["recipe"] == "code-fix"
    assert a["task_status"] == "published"
    assert a["reviewer_verdict"] == "APPROVE"
    assert a["verdict"] == "pass"
    assert a["levels_decision"] == "publish"
    assert a["levels_ok"] is True
    assert a["recorded_at"]

    assert c["reviewer_verdict"] is None
    assert c["verdict"] is None
    assert c["levels_decision"] is None
    assert c["levels_ok"] is None


def test_genesis_prev_hash_and_links(tmp_path):
    home = _trio_home(tmp_path)
    ledger.sync(home)
    records = _records(home)
    assert records[0]["prev_hash"] == ledger.GENESIS_PREV_HASH
    assert [rec["seq"] for rec in records] == [1, 2, 3]
    for previous, current in zip(records, records[1:]):
        assert current["prev_hash"] == previous["record_hash"]


def test_ledger_location_mode_and_lock(tmp_path):
    home = _trio_home(tmp_path)
    ledger.sync(home)
    path = _ledger_file(home)
    assert path.exists()
    assert (path.stat().st_mode & 0o777) == 0o600
    assert (Path(home) / "ledger" / ".lock").exists()


def test_limit_and_db_path(tmp_path):
    home = _trio_home(tmp_path)
    assert ledger.sync(home, limit=1) == ["run-a"]
    assert ledger.sync(home) == ["run-b", "run-c"]

    other = tmp_path / "elsewhere"
    other.mkdir()
    (home / "state.db").rename(other / "state.db")
    (home / "ledger" / "verdicts.jsonl").unlink()
    assert ledger.sync(home, db_path=str(other / "state.db")) == \
        ["run-a", "run-b", "run-c"]


def test_created_at_fallback_orders_runs_without_ended_at(tmp_path):
    x = _row("run-x", "failed", 100, None, rv=dict(_PASS_PUBLISH))
    y = _row("run-y", "failed", 200, None, rv=dict(_PASS_PUBLISH))
    home = _build_home(tmp_path, [y, x])  # inserted out of order
    assert ledger.sync(home) == ["run-x", "run-y"]


def test_terminal_run_without_run_dir_is_skipped(tmp_path):
    home = _trio_home(tmp_path)
    appended = ledger.sync(home)
    assert "run-nodir" not in appended
    assert "run-nodir" not in _by_id(home)


# ── Done When 6: live statuses are never recorded ────────────────────────────

@pytest.mark.parametrize("live_status", sorted(run_status.LIVE))
def test_live_statuses_never_recorded(tmp_path, live_status):
    row = _row(f"live-{live_status}", live_status, 10, 9999,
               rv=dict(_PASS_PUBLISH))
    home = _build_home(tmp_path, [row])
    assert live_status not in run_status.TERMINAL
    assert ledger.sync(home) == []
    assert _records(home) == []


# ── Done When 2: evidence determinism ────────────────────────────────────────

def test_evidence_is_relative_sorted_and_hashed(tmp_path):
    rid = "run-evidence"
    files = {
        "kickoff.md": "# kickoff\n",
        "plan.json": '{"steps": 1}\n',
        "run-verdict.json": json.dumps(_PASS_PUBLISH) + "\n",
        "verdict.json": '{"verdict": "pass"}\n',
        "verify-result.json": '{"ok": true}\n',
        "review-verdict.json": '{"reviewer": "APPROVE"}\n',
        "verifier-agent.log": "agent stdout\n",
        "verifier_stats.json": '{"stats": 1}\n',
        "framework-edit.diff": "--- a/x\n+++ b/x\n",
        "notes.txt": "not evidence\n",
    }
    home = _build_home(tmp_path, [_row(rid, "published", 10, 100, files=files)])
    ledger.sync(home)
    record = _by_id(home)[rid]
    paths = [entry["path"] for entry in record["evidence"]]
    assert paths == sorted(paths)
    assert set(paths) == set(files) - {"notes.txt"}
    run_dir = home / "runs" / rid
    for entry in record["evidence"]:
        assert entry["sha256"] == _file_sha256(run_dir / entry["path"])
    assert record["proof_ref"] == _sha(_canonical(record["evidence"]))
    stripped = {k: v for k, v in record.items()
                if k not in ("record_hash", "signature")}
    assert record["record_hash"] == _sha(_canonical(stripped))


def test_proof_ref_deterministic_and_byte_sensitive(tmp_path):
    home = _trio_home(tmp_path)
    ledger.sync(home)
    first = _by_id(home)["run-a"]["proof_ref"]

    _ledger_file(home).unlink()
    ledger.sync(home)
    assert _by_id(home)["run-a"]["proof_ref"] == first

    kickoff = home / "runs" / "run-a" / "kickoff.md"
    kickoff.write_text(kickoff.read_text(encoding="utf-8") + "x",
                       encoding="utf-8")
    _ledger_file(home).unlink()
    ledger.sync(home)
    assert _by_id(home)["run-a"]["proof_ref"] != first


# ── Done When 3: verify detects tampering ────────────────────────────────────

def test_verify_ok_on_synced_ledger(tmp_path):
    home = _trio_home(tmp_path)
    ledger.sync(home)
    result = ledger.verify(home)
    assert {"ok", "records", "first_bad_seq", "problems"} <= set(result)
    assert result["ok"] is True
    assert len(result["records"]) == 3
    assert not result["first_bad_seq"]
    assert result["problems"] == []


def test_verify_detects_edited_admission(tmp_path):
    home = _trio_home(tmp_path)
    ledger.sync(home)
    records = _records(home)
    records[1]["admission"] = "ADMIT"  # run-b was DENY
    _write_records(home, records)

    result = ledger.verify(home)
    assert result["ok"] is False
    assert result["first_bad_seq"] == 2
    assert result["problems"]


def test_verify_detects_deleted_line(tmp_path):
    home = _trio_home(tmp_path)
    ledger.sync(home)
    records = _records(home)
    _write_records(home, [records[0], records[2]])
    result = ledger.verify(home)
    assert result["ok"] is False
    assert result["first_bad_seq"]
    assert result["problems"]


def test_verify_detects_swapped_lines(tmp_path):
    home = _trio_home(tmp_path)
    ledger.sync(home)
    records = _records(home)
    _write_records(home, [records[0], records[2], records[1]])
    result = ledger.verify(home)
    assert result["ok"] is False
    assert result["first_bad_seq"]
    assert result["problems"]


# ── Done When 4: verify --evidence ───────────────────────────────────────────

def test_verify_evidence_is_opt_in_and_names_the_file(tmp_path):
    home = _trio_home(tmp_path)
    ledger.sync(home)
    kickoff = home / "runs" / "run-c" / "kickoff.md"
    kickoff.write_text(kickoff.read_text(encoding="utf-8") + "tampered",
                       encoding="utf-8")

    assert ledger.verify(home)["ok"] is True
    result = ledger.verify(home, check_evidence=True)
    assert result["ok"] is False
    assert any("kickoff.md" in problem for problem in result["problems"])


def test_oversize_evidence_is_hashed_in_full(tmp_path):
    rid = "run-big"
    home = _build_home(tmp_path, [
        _row(rid, "published", 10, 100, rv=dict(_PASS_PUBLISH),
             files={"kickoff.md": "# kickoff\n"}),
    ])
    big = home / "runs" / rid / "verifier-big.log"
    with open(big, "wb") as handle:
        handle.seek(64 * 1024 * 1024)
        handle.write(b"\x01")
    ledger.sync(home)
    entries = {e["path"]: e for e in _by_id(home)[rid]["evidence"]}
    assert entries["verifier-big.log"]["sha256"] == _file_sha256(big)


# ── Done When 5: tiers ───────────────────────────────────────────────────────

def test_simple_tier_has_no_signature(tmp_path):
    home = _trio_home(tmp_path)  # no config/ledger.yaml
    ledger.sync(home)
    assert _records(home)
    for record in _records(home):
        assert "signature" not in record


def test_secure_missing_key_fails_closed(tmp_path, monkeypatch):
    home = _trio_home(tmp_path)
    _enable_secure_tier(home)
    monkeypatch.setattr(ledger, "_vault_env",
                        lambda: _FakeVault(values={}, gap=None))
    with pytest.raises(ledger.LedgerConfigError):
        ledger.sync(home)
    assert _records(home) == []


def test_secure_protection_gap_fails_closed(tmp_path, monkeypatch):
    home = _trio_home(tmp_path)
    _enable_secure_tier(home)
    monkeypatch.setattr(
        ledger, "_vault_env",
        lambda: _FakeVault(values={"MO_LEDGER_SIGNING_KEY": SIGNING_KEY},
                           gap="secrets resolve in the clear"))
    with pytest.raises(ledger.LedgerConfigError):
        ledger.sync(home)
    assert _records(home) == []


def test_secure_records_signed_and_verify_ok(tmp_path, monkeypatch):
    home = _trio_home(tmp_path)
    _enable_secure_tier(home)
    monkeypatch.setattr(
        ledger, "_vault_env",
        lambda: _FakeVault(values={"MO_LEDGER_SIGNING_KEY": SIGNING_KEY},
                           gap=None))
    assert ledger.sync(home) == ["run-a", "run-b", "run-c"]
    for record in _records(home):
        assert record.get("signature")
        expected = hmac.new(SIGNING_KEY.encode("utf-8"),
                            record["record_hash"].encode("utf-8"),
                            hashlib.sha256).hexdigest()
        assert record["signature"] == expected
    assert ledger.verify(home)["ok"] is True


def test_secure_rehashed_record_fails_verify(tmp_path, monkeypatch):
    home = _trio_home(tmp_path)
    _enable_secure_tier(home)
    monkeypatch.setattr(
        ledger, "_vault_env",
        lambda: _FakeVault(values={"MO_LEDGER_SIGNING_KEY": SIGNING_KEY},
                           gap=None))
    ledger.sync(home)

    records = _records(home)
    last = records[-1]
    last["admission"] = "ADMIT"  # was DENY ("no run verdict")
    stripped = {k: v for k, v in last.items()
                if k not in ("record_hash", "signature")}
    last["record_hash"] = _sha(_canonical(stripped))  # re-hashed, no key
    _write_records(home, records)

    result = ledger.verify(home)
    assert result["ok"] is False
    assert result["first_bad_seq"] == len(records)


# ── Done When 7/8: CLI and registration ──────────────────────────────────────

def test_cli_sync_show_and_stats(tmp_path):
    home = _trio_home(tmp_path)
    assert _run_cli(home, "sync").returncode == 0
    assert _run_cli(home, "sync").returncode == 0

    shown = _run_cli(home, "show", "run-a")
    assert shown.returncode == 0, shown.stderr
    assert "run-a" in shown.stdout + shown.stderr

    shown_json = _run_cli(home, "show", "run-a", "--json")
    assert shown_json.returncode == 0, shown_json.stderr
    assert "run-a" in json.dumps(_json_from_stdout(shown_json.stdout))

    stats = _run_cli(home, "stats", "--json")
    assert stats.returncode == 0, stats.stderr
    payload = _json_from_stdout(stats.stdout)
    assert payload["admission"] == {"ADMIT": 1, "DENY": 2}
    reasons = json.dumps(payload["top_reasons"]).lower()
    assert "fail" in reasons
    assert "no run verdict" in reasons


def test_cli_verify_exit_codes(tmp_path):
    home = _trio_home(tmp_path)
    assert _run_cli(home, "sync").returncode == 0
    assert _run_cli(home, "verify").returncode == 0

    records = _records(home)
    records[1]["admission"] = "ADMIT"
    _write_records(home, records)
    assert _run_cli(home, "verify").returncode == 1

    kickoff = home / "runs" / "run-a" / "kickoff.md"
    kickoff.write_text("changed\n", encoding="utf-8")
    assert _run_cli(home, "verify", "--evidence").returncode == 1


def test_cli_usage_and_config_errors_exit_2(tmp_path):
    home = _trio_home(tmp_path)
    assert _run_cli(home, "show").returncode == 2

    _enable_secure_tier(home)  # no key available anywhere
    result = _run_cli(home, "sync")
    assert result.returncode == 2, (result.stdout, result.stderr)
    assert _records(home) == []


def test_ledger_cmd_has_main_guard():
    source = (REPO_ROOT / "mini_ork" / "cli" / "ledger_cmd.py").read_text(
        encoding="utf-8")
    assert 'if __name__ == "__main__":' in source
    assert "raise SystemExit(main())" in source


def test_subcommand_registered_after_plugin():
    import mini_ork.cli.main as main_mod
    assert "ledger" in main_mod.SUBCOMMAND_REGISTRY
    assert main_mod.SUBCOMMAND_REGISTRY.get("ledger") is not None

    lines = (REPO_ROOT / "mini_ork" / "cli" / "main.py").read_text(
        encoding="utf-8").splitlines()
    plugin = [i for i, line in enumerate(lines) if 'registry["plugin"]' in line]
    assert len(plugin) == 1
    following = next(line for line in lines[plugin[0] + 1:] if line.strip())
    assert 'registry["ledger"]' in following
    assert "ledger_cmd" in following


def test_example_config_and_operator_doc_exist():
    example = REPO_ROOT / "config" / "ledger.example.yaml"
    assert example.is_file()
    text = example.read_text(encoding="utf-8").lower()
    for term in ("tier", "simple", "secure"):
        assert term in text

    doc = REPO_ROOT / "docs" / "operator" / "verdict-ledger.md"
    assert doc.is_file()
    body = doc.read_text(encoding="utf-8").lower()
    for term in ("admission", "publish", "fail", "record", "proof_ref",
                 "automations", "ledger sync", "verify", "tier", "qwed",
                 "apache"):
        assert term in body, term

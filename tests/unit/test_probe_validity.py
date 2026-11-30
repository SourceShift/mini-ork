"""I1 — probe validity in core verify (``mini_ork/verify/probe_validity.py``).

Behind ``MO_PROBE_VALIDITY=1`` (default OFF). With the flag on, the publisher
refuses a run whose verify proved nothing (AC3), whose probes are aliased
(AC1), or whose probes already pass on the untouched base tree (AC2). With the
flag off, behaviour is byte-identical to before (tested).
"""
from __future__ import annotations

import importlib.util
import json
import sqlite3
import subprocess
import sys
import time
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO))
from mini_ork.cli import publisher  # noqa: E402
from mini_ork.stores import migrate as mig  # noqa: E402
from mini_ork.verify import probe_validity as pv  # noqa: E402

SDD = REPO / "recipes" / "spec-driven-delivery" / "verifiers"


# ── moved helpers (and the SDD delegates) ───────────────────────────────────

def test_pass_definition_and_vacuity_rules() -> None:
    assert pv.expect_matches("exit 0", 0, "") and not pv.expect_matches("exit 0", 1, "")
    assert pv.expect_matches("ok$", 0, "all ok") and not pv.expect_matches("ok$", 0, "nope")
    assert all(pv.is_vacuous_probe(p) for p in ("", "true", ":", "exit 0;", None))
    assert not pv.is_vacuous_probe("pytest -q tests/test_x.py")
    assert pv.vacuous_expect("") == "expect is empty"
    assert pv.vacuous_expect(".*") == "expect is satisfied by any output"
    assert pv.vacuous_expect("exit 0") is None and pv.vacuous_expect("2 passed") is None
    res = pv.run_probe("echo 3 passed", "passed", timeout=10)
    assert res["status"] == "PASSED" and res["exit_code"] == 0


def test_sdd_common_delegates_to_core(monkeypatch) -> None:
    monkeypatch.setenv("MINI_ORK_ENGINE_ROOT", str(REPO))
    monkeypatch.syspath_prepend(str(SDD))
    spec = importlib.util.spec_from_file_location("_sdd_common", SDD / "_sdd_common.py")
    assert spec is not None and spec.loader is not None
    common = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(common)
    assert common.probe_validity() is pv
    assert common.is_vacuous_probe("true") and common.vacuous_expect(".*") == pv.vacuous_expect(".*")
    assert common.run_probe("false", "exit 0", timeout=10)["status"] == "FAILED"


# ── AC1: aliasing + coverage ────────────────────────────────────────────────

def test_one_probe_shared_across_criteria_is_aliased() -> None:
    shared = [{"gate_id": "G1", "acceptance_ref": "AC1", "probe": "pytest -q t.py", "expect": "exit 0"},
              {"gate_id": "G2", "acceptance_ref": "AC2", "probe": "pytest  -q t.py", "expect": "exit 0"}]
    out = pv.aliasing_violations(shared)
    assert len(out) == 1 and out[0].startswith("aliased_probe:") and "AC1, AC2" in out[0]
    listed = [{"gate_id": "G3", "acceptance_refs": ["AC1", "AC2"], "probe": "x"}]
    assert pv.aliasing_violations(listed)[0].startswith("aliased_probe: G3 covers 2")
    distinct = [{"gate_id": "G1", "acceptance_ref": "AC1", "probe": "a"},
                {"gate_id": "G2", "acceptance_ref": "AC2", "probe": "b"}]
    assert pv.aliasing_violations(distinct) == []


def test_coverage_needs_exactly_one_probe_per_criterion() -> None:
    probes = [{"acceptance_ref": "AC1"}, {"acceptance_ref": "AC1"}, {"acceptance_ref": "AC9"}]
    out = pv.coverage_violations(["AC1", "AC2"], probes)
    assert "acceptance 'AC1' has 2 probes, need exactly 1" in out
    assert "acceptance 'AC2' has 0 probes, need exactly 1" in out
    assert any("'AC9' is not a declared acceptance criterion" in v for v in out)


@pytest.mark.parametrize("passed, pre, delivered, status, violation", [
    (False, False, False, "FAILS_TODAY", None),
    (True, False, False, "VACUOUS", "probe already passes on the untouched tree (vacuous)"),
    (True, False, True, "DELIVERED_OK", None),
    (True, True, False, "PRECONDITION_OK", None),
    (False, True, False, "PRECONDITION_FAILED", "precondition probe does not pass now (exit 1)"),
])
def test_base_run_classification(passed, pre, delivered, status, violation) -> None:
    got = pv.classify_base_run(passed, precondition=pre, delivered=delivered, run_reason="exit 1")
    assert (got[0], got[2]) == (status, violation)


# ── AC2: the base tree ──────────────────────────────────────────────────────

def _git(cwd: Path, *args: str) -> str:
    return subprocess.run(["git", "-C", str(cwd), *args], capture_output=True, text=True, check=True).stdout.strip()


@pytest.fixture
def repo(tmp_path: Path) -> tuple[Path, str]:
    r = tmp_path / "target"
    r.mkdir()
    for args in (("init", "-q"), ("config", "user.email", "t@t"), ("config", "user.name", "t")):
        _git(r, *args)
    (r / "a.py").write_text("x = 1\n")
    _git(r, "add", "a.py")
    _git(r, "commit", "-qm", "base")
    base = _git(r, "rev-parse", "HEAD")
    (r / "new.txt").write_text("added by the change\n")  # the implementer's work (uncommitted is fine)
    return r, base


def test_a_probe_that_passes_on_base_is_vacuous(repo) -> None:
    r, base = repo
    rows = pv.run_on_base([
        {"gate_id": "P-new", "acceptance_ref": "AC1", "probe": "test -f new.txt", "expect": "exit 0"},
        {"gate_id": "P-old", "acceptance_ref": "AC2", "probe": "test -f a.py", "expect": "exit 0"},
    ], target_repo=str(r), base_ref=base, timeout=10)
    by = {row["gate_id"]: row for row in rows}
    assert by["P-new"]["status"] == "FAILS_TODAY" and by["P-new"]["violation"] is None
    assert by["P-old"]["status"] == "VACUOUS" and by["P-old"]["violation"]
    assert _git(r, "worktree", "list").count("\n") == 0  # throwaway checkout removed


def test_base_tree_is_detached_and_always_removed(repo) -> None:
    r, base = repo
    with pv.base_tree(str(r), base) as tmp:
        assert _git(Path(tmp), "rev-parse", "--abbrev-ref", "HEAD") == "HEAD"  # detached, no branch
    assert not Path(tmp).exists()
    with pytest.raises(RuntimeError):
        with pv.base_tree(str(r), base) as tmp2:
            raise RuntimeError("probe blew up")
    assert not Path(tmp2).exists()
    with pytest.raises(subprocess.CalledProcessError):
        with pv.base_tree(str(r), "0" * 40):  # a ref that does not exist
            pass
    assert _git(r, "worktree", "list").count("\n") == 0  # only the main worktree, nothing stale
    assert len(_git(r, "branch", "--list").splitlines()) == 1  # no branch was ever created


def test_absolute_target_paths_are_remapped_to_the_base_tree(repo) -> None:
    # Without the remap this probe would read the CHANGED tree and pass on "base".
    r, base = repo
    rows = pv.run_on_base([{"gate_id": "P-abs", "acceptance_ref": "AC1",
                            "probe": f"test -f {r}/new.txt", "expect": "exit 0"}],
                          target_repo=str(r), base_ref=base, timeout=10)
    assert rows[0]["status"] == "FAILS_TODAY"


# ── AC3: did verify prove anything ──────────────────────────────────────────

def _make_db(home: Path) -> str:
    home.mkdir(parents=True, exist_ok=True)
    path = str(home / "state.db")
    rc, _o, err = mig.init_db(db=path, root=str(REPO))
    assert rc == 0, err
    con = sqlite3.connect(path)
    now = int(time.time())
    con.execute("INSERT INTO task_runs (id,task_class,workflow_version,kickoff_path,status,cost_usd,created_at,"
                "updated_at) VALUES ('r','code_fix','v1','k','executing',0,?,?)", (now, now))
    con.commit()
    con.close()
    return path


@pytest.fixture
def db(tmp_path: Path) -> str:
    return _make_db(tmp_path / ".mini-ork")


def _verifier_end(db: str, node: str, ms: int, finish: str) -> None:
    con = sqlite3.connect(db)
    con.execute("INSERT INTO run_events (event_id, run_id, event_type, payload_json, created_at, finish_reason) "
                "VALUES (?,?,?,?,?,?)", (f"e-{node}", "r", "node_end",
                                         json.dumps({"node_id": node, "node_type": "verifier", "duration_ms": ms,
                                                     "finish_reason": finish}), int(time.time()), finish))
    con.commit()
    con.close()


def test_verify_proven_needs_a_done_verifier_with_passing_evidence(db: str, tmp_path: Path) -> None:
    run_dir = tmp_path / "run"
    run_dir.mkdir()
    assert pv.verify_proven(db, "r", str(run_dir))[0] is False           # nothing at all
    _verifier_end(db, "static", 0, "error")
    assert pv.verify_proven(db, "r", str(run_dir))[1]["errored"] == 1    # errored: not proof
    _verifier_end(db, "test", 0, "done")                                 # 0 ms is NORMAL (fallback emitter)
    assert pv.verify_proven(db, "r", str(run_dir))[0] is False           # done but no evidence file
    (run_dir / "verifier_test.json").write_text('[test] running\n{"verifier":"test","pass":false}\n')
    assert pv.verify_proven(db, "r", str(run_dir))[0] is False           # evidence says fail
    (run_dir / "verifier_typecheck.json").write_text('{"verifier":"typecheck","pass":true}')
    proven, detail = pv.verify_proven(db, "r", str(run_dir))
    assert proven and detail["evidence_pass"] == 1 and detail["done"] == 1
    (run_dir / "verifier_typecheck.json").unlink()
    (run_dir / "verifier_lint.log").write_text('[lint] ok\n{"verifier":"lint","pass":true}\n')  # pre-Sept name
    assert pv.verify_proven(db, "r", str(run_dir))[0]


def test_verify_proven_reads_both_live_evidence_shapes_and_dash_names(db: str, tmp_path: Path) -> None:
    """The two shapes real verifiers write must both count — a run that verified
    must not read as vacuous.

    ``{"status": "pass"}`` is what the docs family emits (grep-assert,
    link-verifier); a **dash**-named ``verifier-<stem>.stdout.json`` is what the
    framework-edit family writes. Both were invisible to the detector: the docs
    shape has no ``pass`` key, and the dash name missed a ``verifier_*`` glob.
    """
    run_dir = tmp_path / "run"
    run_dir.mkdir()
    _verifier_end(db, "verifier", 0, "done")

    (run_dir / "verifier_grep-assert.json").write_text(
        '{"verifier":"grep-assert","status":"pass","passed":1,"failed":0,"total":1}\n')
    assert pv.verify_proven(db, "r", str(run_dir))[1]["evidence_pass"] == 1   # docs shape
    assert pv.verify_proven(db, "r", str(run_dir))[0]

    (run_dir / "verifier_grep-assert.json").unlink()
    (run_dir / "verifier-test.stdout.json").write_text(
        '{"verifier":"test","pass":true,"verdict":"pass","reasons":[]}\n')
    detail = pv.verify_proven(db, "r", str(run_dir))[1]
    assert detail["evidence_files"] == 1 and detail["evidence_pass"] == 1     # dash name
    assert pv.verify_proven(db, "r", str(run_dir))[0]

    (run_dir / "verifier-test.stdout.json").write_text('{"verifier":"test","pass":false,"verdict":"fail"}\n')
    assert pv.verify_proven(db, "r", str(run_dir))[0] is False                # a real fail is still not proof

    (run_dir / "verifier-test.stdout.json").write_text('{"verifier":"grep-assert","status":"fail"}\n')
    assert pv.verify_proven(db, "r", str(run_dir))[1]["evidence_pass"] == 0   # status:fail is not a pass
    assert pv.verify_proven(db, "r", str(run_dir))[0] is False

    (run_dir / "verifier-test.stdout.json").write_text('{"verifier":"grep-assert","status":"skipped"}\n')
    assert pv.verify_proven(db, "r", str(run_dir))[0] is False                # skipped proves nothing either


# ── the gate through the publisher ──────────────────────────────────────────

def _publish(tmp_path, monkeypatch, db, repo, base, *, checks=None, flag="1"):
    run_dir = tmp_path / "run"
    run_dir.mkdir(exist_ok=True)
    plan = {"objective": "o", "task_class": "code_fix", "verifier_contract": {"checks": checks or []}}
    (run_dir / "plan.json").write_text(json.dumps(plan))
    (run_dir / "pre-implementer-ref").write_text(base + "\n")
    for name, value in {"MO_ORACLE_GATES_AUTO": "0", "MO_LEVEL_VECTOR": "0", "MO_TARGET_CWD": str(repo),
                        "MINI_ORK_PLAN_PATH": str(run_dir / "plan.json"),
                        "MINI_ORK_RECIPE_ROOT": str(tmp_path / "no-recipes")}.items():
        monkeypatch.setenv(name, value)
    if flag is None:
        monkeypatch.delenv("MO_PROBE_VALIDITY", raising=False)
    else:
        monkeypatch.setenv("MO_PROBE_VALIDITY", flag)
    rc = publisher.publisher_node(str(REPO), str(run_dir), db, "r", "probe-test", "code_fix")
    con = sqlite3.connect(db)
    status, notes = con.execute("SELECT status, coalesce(notes,'') FROM task_runs WHERE id='r'").fetchone()
    con.close()
    report = run_dir / "probe-validity.json"
    return rc, status, notes, (json.loads(report.read_text()) if report.exists() else None)


def _passing_verifier(db: str, tmp_path: Path) -> None:
    """A verifier node that ran and passed: node_end done + its evidence file."""
    _verifier_end(db, "test", 0, "done")
    (tmp_path / "run").mkdir(exist_ok=True)
    (tmp_path / "run" / "verifier_test.json").write_text('{"verifier":"test","pass":true}')


def test_flag_on_refuses_a_verify_that_proved_nothing(tmp_path, monkeypatch, db, repo, capsys) -> None:
    r, base = repo
    rc, status, notes, report = _publish(tmp_path, monkeypatch, db, r, base)
    assert rc == (1, "verdict_fail") and status == "executing"
    assert "probe_validity: verify_vacuous" in notes and report["reason"] == "verify_vacuous"
    assert "[BLOCK] probe-validity: verify_vacuous" in capsys.readouterr().out


def test_flag_on_a_done_verifier_without_evidence_proves_nothing(tmp_path, monkeypatch, db, repo) -> None:
    # e.g. the "[warn] verifier node: no outputs in artifact_contract" path: done, nothing ran
    r, base = repo
    _verifier_end(db, "static", 0, "done")
    assert _publish(tmp_path, monkeypatch, db, r, base)[3]["reason"] == "verify_vacuous"


def test_flag_on_refuses_aliased_probes(tmp_path, monkeypatch, db, repo) -> None:
    r, base = repo
    _passing_verifier(db, tmp_path)
    checks = [{"id": "c1", "acceptance_ref": "AC1", "command": "test -f new.txt"},
              {"id": "c2", "acceptance_ref": "AC2", "command": "test -f new.txt"}]
    rc, _status, notes, report = _publish(tmp_path, monkeypatch, db, r, base, checks=checks)
    assert rc == (1, "verdict_fail") and report["reason"] == "aliased_probe" and "aliased_probe" in notes


def test_flag_on_refuses_a_probe_that_passes_on_the_base_tree(tmp_path, monkeypatch, db, repo) -> None:
    r, base = repo
    _passing_verifier(db, tmp_path)
    checks = [{"id": "c1", "acceptance_ref": "AC1", "command": "test -f a.py"}]
    rc, _status, _notes, report = _publish(tmp_path, monkeypatch, db, r, base, checks=checks)
    assert rc == (1, "verdict_fail") and report["reason"] == "probe_passes_on_base"


def test_flag_on_valid_probes_pass_the_gate(tmp_path, monkeypatch, db, repo, capsys) -> None:
    r, base = repo
    _passing_verifier(db, tmp_path)
    checks = [{"id": "c1", "acceptance_ref": "AC1", "command": "test -f new.txt"}]
    rc, status, _notes, report = _publish(tmp_path, monkeypatch, db, r, base, checks=checks)
    assert report["ok"] is True and rc == (0, "done") and status == "published"
    assert "[ok] probe-validity: pre-publish pass" in capsys.readouterr().out


@pytest.mark.parametrize("off", [None, "0"])
def test_flag_off_is_byte_identical(tmp_path, monkeypatch, db, repo, capsys, off) -> None:
    # Same fixture as the refusing case above (no verifier evidence at all):
    # with the flag off the publisher behaves exactly as before I1.
    r, base = repo
    rc, status, notes, report = _publish(tmp_path, monkeypatch, db, r, base, flag=off)
    out = capsys.readouterr()
    assert rc == (0, "done") and status == "published" and report is None
    assert "probe-validity" not in out.out + out.err and "probe_validity" not in notes


# ── SDD test-validity: aliasing only with the flag on ───────────────────────

def _load_test_validity(monkeypatch):
    monkeypatch.setenv("MINI_ORK_ENGINE_ROOT", str(REPO))
    monkeypatch.syspath_prepend(str(SDD))
    spec = importlib.util.spec_from_file_location("sdd_test_validity", SDD / "test-validity.py")
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


@pytest.mark.parametrize("flag, aliased", [(None, False), ("1", True)])
def test_sdd_test_validity_flags_aliasing_only_with_the_flag(tmp_path, monkeypatch, flag, aliased) -> None:
    tv = _load_test_validity(monkeypatch)
    if flag:
        monkeypatch.setenv("MO_PROBE_VALIDITY", flag)
    else:
        monkeypatch.delenv("MO_PROBE_VALIDITY", raising=False)
    (tmp_path / "gates").mkdir()
    card = {"spec_id": "S1", "source_hash": "h",
            "acceptance": [{"id": "AC1", "gate": {"kind": "cmd"}}, {"id": "AC2", "gate": {"kind": "cmd"}}]}
    probe = {"kind": "cmd", "probe": "false", "expect": "exit 0"}
    (tmp_path / "gates" / "S1.json").write_text(json.dumps({"spec_id": "S1", "source_hash": "h", "probes": [
        {**probe, "gate_id": "G1", "acceptance_ref": "AC1"}, {**probe, "gate_id": "G2", "acceptance_ref": "AC2"}]}))
    out, rows = tv.check_spec(tmp_path, card, timeout=10, env=None)
    assert [r["status"] for r in rows] == ["FAILS_TODAY", "FAILS_TODAY"]
    assert any(v.startswith("aliased_probe") for v in out) is aliased


# ── shadow mode (sdd-i1-shadow) ─────────────────────────────────────────────

def test_mode_parsing() -> None:
    assert pv.mode({}) == "off" and pv.mode({"MO_PROBE_VALIDITY": "0"}) == "off"
    assert pv.mode({"MO_PROBE_VALIDITY": "1"}) == "enforce" and pv.mode({"MO_PROBE_VALIDITY": "shadow"}) == "shadow"
    # ``enforce`` is the token the settings catalogue documents; the shared
    # parser must resolve it (and the other on-tokens) to enforce, not off.
    assert pv.mode({"MO_PROBE_VALIDITY": "enforce"}) == "enforce"
    assert pv.mode({"MO_PROBE_VALIDITY": "true"}) == "enforce"
    assert pv.mode({"MO_PROBE_VALIDITY": "yes"}) == "enforce"
    assert pv.enabled({"MO_PROBE_VALIDITY": "1"}) and not pv.enabled({"MO_PROBE_VALIDITY": "shadow"})


def _arm(tmp_path: Path, name: str, monkeypatch, flag, capsys):
    """One publisher run in its own dir/DB/repo; returns comparable outputs."""
    root = tmp_path / name
    root.mkdir()
    r = root / "target"
    r.mkdir()
    for args in (("init", "-q"), ("config", "user.email", "t@t"), ("config", "user.name", "t")):
        _git(r, *args)
    (r / "a.py").write_text("x = 1\n")
    _git(r, "add", "a.py")
    _git(r, "commit", "-qm", "base")
    base = _git(r, "rev-parse", "HEAD")
    db = _make_db(root / ".mini-ork")
    capsys.readouterr()
    rc, status, notes, report = _publish(root, monkeypatch, db, r, base, flag=flag)
    out = capsys.readouterr()
    norm = lambda t: t.replace(str(root), "<ROOT>")  # noqa: E731
    return rc, status, notes, report, norm(out.out), norm(out.err)


def test_shadow_is_behaviour_identical_to_off_apart_from_its_writes(tmp_path, monkeypatch, capsys) -> None:
    # The fixture enforce mode refuses (no verifier evidence at all).
    off = _arm(tmp_path, "off", monkeypatch, None, capsys)
    shadow = _arm(tmp_path, "shadow", monkeypatch, "shadow", capsys)
    assert shadow[0] == off[0] == (0, "done")          # same return
    assert shadow[1] == off[1] == "published"          # same final status
    assert shadow[4] == off[4] and shadow[5] == off[5]  # same stdout / stderr
    # ...and the only differences are the two writes:
    assert off[3] is None and "[shadow]" not in off[2]
    assert shadow[3]["mode"] == "shadow" and shadow[3]["would_block"] is True
    assert shadow[3]["reasons"] == ["verify_vacuous"]
    assert "[shadow] would block: verify_vacuous" in shadow[2]


def test_shadow_pass_writes_its_report_but_no_note(tmp_path, monkeypatch, db, repo) -> None:
    r, base = repo
    _passing_verifier(db, tmp_path)
    rc, status, notes, report = _publish(tmp_path, monkeypatch, db, r, base, flag="shadow",
                                         checks=[{"id": "c1", "acceptance_ref": "AC1", "command": "test -f new.txt"}])
    assert rc == (0, "done") and status == "published"
    assert report["would_block"] is False and report["reasons"] == [] and "[shadow]" not in notes


def test_shadow_never_turns_on_sdd_aliasing(tmp_path, monkeypatch) -> None:
    tv = _load_test_validity(monkeypatch)
    monkeypatch.setenv("MO_PROBE_VALIDITY", "shadow")
    (tmp_path / "gates").mkdir()
    card = {"spec_id": "S1", "source_hash": "h",
            "acceptance": [{"id": "AC1", "gate": {"kind": "cmd"}}, {"id": "AC2", "gate": {"kind": "cmd"}}]}
    probe = {"kind": "cmd", "probe": "false", "expect": "exit 0"}
    (tmp_path / "gates" / "S1.json").write_text(json.dumps({"spec_id": "S1", "source_hash": "h", "probes": [
        {**probe, "gate_id": "G1", "acceptance_ref": "AC1"}, {**probe, "gate_id": "G2", "acceptance_ref": "AC2"}]}))
    out, _rows = tv.check_spec(tmp_path, card, timeout=10, env=None)
    assert not any(v.startswith("aliased_probe") for v in out)


# ── shadow evaluates every rule (re-audit X12 / Q5) ─────────────────────────

_VACUOUS_PROBE = {"gate_id": "g-vacuous", "acceptance_ref": "AC1",
                  "acceptance_refs": ["AC1"], "probe": "true", "expect": "exit 0",
                  "tags": [], "kind": "cmd"}
_CLEAN_BASE_ROW = {"gate_id": "g-vacuous", "acceptance_refs": ["AC1"], "status": "FAILS_TODAY",
                   "reason": "exit 1", "violation": None, "exit_code": 1, "output_tail": ""}


def _gate(tmp_path, monkeypatch, *, gate_mode, on_base):
    """A run whose verify proved nothing and whose only probe is statically vacuous."""
    run_dir = tmp_path / "run"
    run_dir.mkdir()
    (run_dir / "pre-implementer-ref").write_text("deadbeef\n", encoding="utf-8")
    monkeypatch.setattr(pv, "verify_proven", lambda *a, **k: (False, {"verifier_nodes": 0}))
    monkeypatch.setattr(pv, "load_probes", lambda *a, **k: (["AC1"], [dict(_VACUOUS_PROBE)]))
    monkeypatch.setattr(pv, "run_on_base", on_base)
    return pv.publish_gate(run_dir=str(run_dir), db="", run_id="r", target_repo=str(tmp_path),
                           plan={}, gate_mode=gate_mode)


def test_shadow_records_every_failing_rule_in_rule_order(tmp_path, monkeypatch) -> None:
    calls = []

    def _base(*_a, **_k):
        calls.append(True)
        return [dict(_CLEAN_BASE_ROW)]

    ok, reason, report = _gate(tmp_path, monkeypatch, gate_mode="shadow", on_base=_base)
    assert report["reasons"] == ["verify_vacuous", "vacuous_probe"]
    assert report["reason"] == "verify_vacuous" and reason == "verify_vacuous"
    assert ok is False and report["ok"] is False and report["would_block"] is True
    assert calls == [True]   # the base-tree rule ran after an earlier rule had failed


def test_enforce_short_circuits_at_the_first_failing_rule(tmp_path, monkeypatch) -> None:
    def _must_not_run(*_a, **_k):
        raise AssertionError("enforce must not pay the base-tree cost for an already-blocked run")

    ok, reason, report = _gate(tmp_path, monkeypatch, gate_mode="enforce", on_base=_must_not_run)
    assert report["reasons"] == ["verify_vacuous"]
    assert report["reason"] == "verify_vacuous" and reason == "verify_vacuous"
    assert ok is False and report["would_block"] is True


def test_default_mode_is_off_until_the_ab_artifact_exists() -> None:
    assert pv.AB_ARTIFACT == "docs/operator/probe-validity-ab.json"
    # The contract's guard: the code default stays off, and flipping it is only
    # legitimate once the A/B artifact records the measurement. This fails if
    # someone changes the default in code without committing the artifact.
    assert pv.mode({}) == "off" or (REPO / pv.AB_ARTIFACT).is_file()
    # An explicit token always decides, whatever the default is.
    assert pv.mode({"MO_PROBE_VALIDITY": "0"}) == "off"
    assert pv.mode({"MO_PROBE_VALIDITY": "shadow"}) == "shadow"


# ── dod_probes: a child run's only declaration of its probe ─────────────────

def test_load_probes_reads_dod_probes_and_uses_exit_zero_as_the_matcher() -> None:
    """A child plan declares {id, command, expected}; expected is narration."""
    plan = {"dod_probes": [{"id": "P1", "command": "pytest -q tests/unit/x.py",
                            "expected": "exits 0 and prints 'AC3 pass' — the matrix cases pass"}]}
    acceptance, probes = pv.load_probes("", plan)
    assert acceptance == [] and len(probes) == 1
    assert probes[0]["gate_id"] == "P1" and probes[0]["expect"] == "exit 0"
    assert probes[0]["probe"] == "pytest -q tests/unit/x.py"


def test_load_probes_does_not_read_one_probe_twice_when_both_shapes_agree() -> None:
    body = "pytest -q tests/unit/x.py"
    plan = {"verifier_contract": {"checks": [{"id": "c1", "acceptance_ref": "AC1", "command": body}]},
            "dod_probes": [{"id": "P1", "command": "pytest  -q  tests/unit/x.py"}]}
    _acceptance, probes = pv.load_probes("", plan)
    assert len(probes) == 1 and probes[0]["gate_id"] == "c1"


def test_load_probes_skips_a_dod_probe_with_no_command() -> None:
    plan = {"dod_probes": [{"id": "P1", "expected": "runs"}, {"id": "P2", "command": "true"}]}
    _acceptance, probes = pv.load_probes("", plan)
    # the commandless entry contributes nothing; the vacuous one is still seen
    assert [p["gate_id"] for p in probes] == ["P2"]
    assert pv.is_vacuous_probe(probes[0]["probe"])


def test_dod_probe_honours_an_explicit_matcher_over_narrated_expected() -> None:
    plan = {"dod_probes": [
        {"id": "P1", "command": "echo 'AC3 pass'", "expect": "AC3 pass"},
        {"id": "P2", "command": "echo 'AC4 pass'", "expected": "exits 0 and prints 'AC4 pass'"},
    ]}
    _acceptance, probes = pv.load_probes("", plan)
    assert [p["expect"] for p in probes] == ["AC3 pass", "exit 0"]

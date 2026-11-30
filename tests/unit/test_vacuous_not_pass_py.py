"""Vacuous is not pass — record it, and never let it back a reward or prove a level.

Four clauses, one file:

* a verifier node whose envelope says ``vacuous`` is recorded as ``vacuous``
  (the node's rc/reason are unchanged);
* an envelope with no vacuous marker records ``pass`` exactly as before;
* code-fix's hypothesis verifier says ``vacuous`` when no probe executed, and
  is byte-identical when one did;
* a vacuous envelope proves no contract level and backs no GRPO reward.

Hermetic: every fixture database is built from the shipped migrations under
pytest's ``tmp_path``; nothing here talks to the network or the operator's DB.
"""
from __future__ import annotations

import itertools
import json
import os
import sqlite3
import subprocess
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[2]
if str(REPO) not in sys.path:
    sys.path.insert(0, str(REPO))

from mini_ork.cli.execute_handlers import NodeDispatch, _handle_verifier  # noqa: E402
from mini_ork.learning import reward_audit  # noqa: E402
from mini_ork.stores import migrate  # noqa: E402
from mini_ork.verify import levels  # noqa: E402
from mini_ork.verify.behavioral import PROVEN, REFUTED, UNVERIFIED  # noqa: E402

HYPOTHESIS = REPO / "recipes" / "code-fix" / "verifiers" / "hypothesis.py"


# ── shared fixtures ──────────────────────────────────────────────────────────


@pytest.fixture(scope="module")
def state_db(tmp_path_factory):
    """A real state.db built from the shipped migrations (scratch, never live)."""
    db = str(tmp_path_factory.mktemp("state") / "state.db")
    rc, _out, err = migrate.init_db(db, str(REPO))
    assert rc == 0, "state.db init failed: %s" % err
    return db


@pytest.fixture(autouse=True)
def _no_leaked_non_backing_env(monkeypatch):
    """An operator's exported value must not decide what these probes measure."""
    monkeypatch.delenv("MO_REWARD_NON_BACKING_VERIFIERS", raising=False)


def _recorded(db, run_id):
    con = sqlite3.connect(db)
    try:
        return con.execute(
            "SELECT verifier_name, verdict FROM verifier_results "
            "WHERE run_id=? ORDER BY rowid",
            (run_id,),
        ).fetchall()
    finally:
        con.close()


@pytest.fixture()
def make_node(tmp_path, state_db, monkeypatch):
    """A fixture verifier node whose verifier writes ``envelope`` and exits 0."""
    counter = itertools.count(1)

    def _make(envelope=None, *, raw=None, verifier_ref="verifiers/fixture.py"):
        index = next(counter)
        base = tmp_path / ("node%d" % index)
        run_dir = base / "run"
        recipe_dir = base / "recipe"
        (recipe_dir / "verifiers").mkdir(parents=True, exist_ok=True)
        run_dir.mkdir(parents=True, exist_ok=True)
        body = ["import json, sys"]
        if raw is not None:
            body.append("sys.stdout.write(%r)" % raw)
        else:
            body.append("print(json.dumps(%r))" % (envelope,))
        body.append("sys.exit(0)")
        script = recipe_dir / verifier_ref
        script.parent.mkdir(parents=True, exist_ok=True)
        script.write_text("\n".join(body) + "\n", encoding="utf-8")
        plan_path = base / "plan.json"
        plan_path.write_text(
            json.dumps({"artifact_contract": {"outputs": []}}), encoding="utf-8")
        run_id = "run-vacuous-%s-%d" % (tmp_path.name, index)
        ctx = NodeDispatch(
            node_id="verifier-fixture",
            node_type="verifier",
            node_desc="fixture verifier node",
            prompt_ref="",
            verifier_ref=verifier_ref,
            model_lane="",
            node_requires_capabilities="",
            root=str(base),
            run_dir=str(run_dir),
            plan_path=str(plan_path),
            task_class="code_fix",
            db=state_db,
            run_id=run_id,
            recipe="code-fix",
            workflow="",
            lane="",
            run_dir_eff=str(run_dir),
            recipe_dir=str(recipe_dir),
            prompt_file="",
            plan_content="",
            learned="",
            dispatch_fn=None,
            trace=None,
            charge=None,
        )
        monkeypatch.setenv("MINI_ORK_RUN_DIR", str(run_dir))
        monkeypatch.setenv("MO_TARGET_CWD", str(base))
        monkeypatch.delenv("MO_PLACEMENT", raising=False)
        monkeypatch.delenv("MINI_ORK_RUN_ID", raising=False)
        return ctx, run_id

    return _make


# ── Done When 1 & 2: what the handler records ────────────────────────────────


def test_vacuous_envelope_is_recorded_as_vacuous_with_unchanged_outcome(make_node, state_db):
    """Done When 1: a vacuous envelope records ``vacuous``; (rc, reason) is unchanged."""
    ctx, run_id = make_node(
        envelope={"pass": True, "status": "vacuous",
                  "checks": [{"name": "c", "pass": True, "gating": False}]})
    rc, reason = _handle_verifier(ctx)
    assert (rc, reason) == (0, "done"), "recording must not change the node outcome"
    rows = _recorded(state_db, run_id)
    assert len(rows) == 1
    assert rows[0][1] == "vacuous", "a vacuous envelope is not a pass: %r" % (rows,)


def test_envelope_without_a_vacuous_marker_records_pass(make_node, state_db):
    """Done When 2: an envelope with no vacuous marker records ``pass``."""
    ctx, run_id = make_node(
        envelope={"pass": True, "verdict": "pass",
                  "checks": [{"name": "c", "pass": True, "gating": True}]})
    rc, reason = _handle_verifier(ctx)
    assert (rc, reason) == (0, "done")
    assert _recorded(state_db, run_id)[0][1] == "pass"


def test_unparsable_envelope_records_pass(make_node, state_db):
    """Done When 2: a missing/unparsable envelope records ``pass`` as today."""
    ctx, run_id = make_node(raw="this is not json\n")
    _handle_verifier(ctx)
    assert _recorded(state_db, run_id)[0][1] == "pass"


# ── Done When 3: the hypothesis verifier's zero-probe envelope ───────────────

BASE_LINES = ["import os", "", "def handler(request):", "    return 1"]
DANGEROUS_LINE = "    value = eval(request.args.get('x'))"
PROBE_NAME = "eval-exec__app.py__5.py"


def _git(root, *args):
    proc = subprocess.run(["git", "-C", str(root), *args],
                          capture_output=True, text=True)
    assert proc.returncode == 0, proc.stderr
    return proc.stdout


def _run_hypothesis(tmp_path, *, dangerous, probe_exit=None):
    """Run the real hypothesis verifier over a throwaway git repo."""
    target = tmp_path / "target"
    target.mkdir()
    _git(target, "init", "-q")
    (target / "app.py").write_text("\n".join(BASE_LINES) + "\n", encoding="utf-8")
    _git(target, "add", "app.py")
    _git(target, "-c", "user.email=t@t.example", "-c", "user.name=t",
         "commit", "-q", "-m", "base")
    run_dir = tmp_path / "run"
    (run_dir / "hypotheses").mkdir(parents=True, exist_ok=True)
    if dangerous:
        with open(target / "app.py", "a", encoding="utf-8") as fh:
            fh.write(DANGEROUS_LINE + "\n")
    if probe_exit is not None:
        (run_dir / "hypotheses" / PROBE_NAME).write_text(
            "import sys\nsys.exit(%d)\n" % probe_exit, encoding="utf-8")
    env = dict(os.environ)
    inherited = env.get("PYTHONPATH", "")
    env["PYTHONPATH"] = (str(REPO) + os.pathsep + inherited) if inherited else str(REPO)
    env["MO_TARGET_CWD"] = str(target)
    env["MINI_ORK_RUN_DIR"] = str(run_dir)
    env["MINI_ORK_TOUCHED_FILES"] = "app.py"
    for key in ("MINI_ORK_HOME", "MINI_ORK_RUN_ID", "MO_GOAL_SCOPED_BASE",
                "MO_PLACEMENT", "MINI_ORK_RUN_DIR_EFFECTIVE"):
        env.pop(key, None)
    proc = subprocess.run(
        [sys.executable, str(HYPOTHESIS)], env=env, cwd=str(target),
        capture_output=True, text=True, timeout=300)
    envelope = None
    for line in reversed(proc.stdout.splitlines()):
        line = line.strip()
        if line.startswith("{"):
            envelope = json.loads(line)
            break
    return envelope, proc.returncode


def test_hypothesis_with_no_probe_says_vacuous(tmp_path):
    """Done When 3: no probe executed emits status vacuous, pass true, exit 0."""
    envelope, rc = _run_hypothesis(tmp_path, dangerous=True, probe_exit=None)
    assert envelope is not None
    assert envelope.get("verdict") == "vacuous"
    assert envelope.get("status") == "vacuous"
    assert envelope.get("pass") is True
    assert rc == 0
    assert envelope.get("checks")
    assert all(c.get("pass") is True for c in envelope["checks"])


def test_hypothesis_with_a_cleared_probe_keeps_the_pass_envelope(tmp_path):
    """Done When 3: one executed probe keeps the pre-change pass envelope."""
    envelope, rc = _run_hypothesis(tmp_path, dangerous=True, probe_exit=0)
    assert envelope is not None
    assert envelope.get("verdict") == "pass"
    assert envelope.get("pass") is True
    assert "status" not in envelope
    assert rc == 0


def test_hypothesis_with_a_confirmed_probe_keeps_the_fail_envelope(tmp_path):
    """Done When 3: a confirmed probe's failing envelope is unchanged."""
    envelope, rc = _run_hypothesis(tmp_path, dangerous=True, probe_exit=1)
    assert envelope is not None
    assert envelope.get("verdict") == "fail"
    assert envelope.get("pass") is False
    assert "status" not in envelope
    assert rc == 1


# ── Done When 4: vacuous never proves a contract level ──────────────────────


def _write(run_dir, name, payload):
    (run_dir / name).write_text(json.dumps(payload), encoding="utf-8")


def _vacuous():
    return {"pass": True, "status": "vacuous",
            "checks": [{"name": "c", "pass": True, "gating": False}]}


def _proven():
    return {"verifier": "schema", "pass": True, "verdict": "pass",
            "checks": [{"name": "schema-ok", "pass": True, "gating": True}]}


def _refuted():
    return {"verifier": "schema", "pass": False, "verdict": "fail",
            "checks": [{"name": "schema-ok", "pass": False, "gating": True}]}


def test_only_vacuous_envelopes_leave_the_contract_unverified(tmp_path):
    """Done When 4: every envelope vacuous → UNVERIFIED naming the case."""
    _write(tmp_path, "verifier_deception.json", _vacuous())
    _write(tmp_path, "verifier_security_oracle.json", _vacuous())
    status, reason = levels._contract_from_recipe_verifiers(str(tmp_path))
    assert status == UNVERIFIED
    assert "every recipe verifier was vacuous" in reason
    assert "deception" in reason


def test_a_proven_envelope_beside_vacuous_ones_proves(tmp_path):
    """Done When 4: a mix is decided by the non-vacuous envelopes only."""
    _write(tmp_path, "verifier_schema.json", _proven())
    _write(tmp_path, "verifier_deception.json", _vacuous())
    _write(tmp_path, "verifier_security_oracle.json", _vacuous())
    status, _reason = levels._contract_from_recipe_verifiers(str(tmp_path))
    assert status == PROVEN


def test_a_refuted_envelope_still_refutes_beside_vacuous_ones(tmp_path):
    """Done When 4: vacuous contributes nothing; a demonstrated failure REFUTES."""
    _write(tmp_path, "verifier_schema.json", _refuted())
    _write(tmp_path, "verifier_deception.json", _vacuous())
    status, _reason = levels._contract_from_recipe_verifiers(str(tmp_path))
    assert status == REFUTED


def test_an_empty_run_directory_stays_undecided(tmp_path):
    """Done When 4: no envelope considered at all → (None, "")."""
    assert levels._contract_from_recipe_verifiers(str(tmp_path)) == (None, "")


def test_is_vacuous_envelope_reads_status_or_verdict_case_insensitively():
    assert levels.is_vacuous_envelope({"status": "  VACUOUS  "}) is True
    assert levels.is_vacuous_envelope({"verdict": "Vacuous"}) is True
    assert levels.is_vacuous_envelope({"status": "unverified"}) is False
    assert levels.is_vacuous_envelope({"pass": True}) is False


# ── Done When 5: only a real backing pass backs a reward ────────────────────


def _seed(db, run_id, rows):
    con = sqlite3.connect(db)
    try:
        for index, (name, verdict) in enumerate(rows):
            con.execute(
                "INSERT INTO verifier_results "
                "(result_id, run_id, verifier_name, verdict, is_false_positive) "
                "VALUES (?, ?, ?, ?, 0)",
                ("vr-%s-%d" % (run_id, index), run_id, name, verdict))
        con.commit()
    finally:
        con.close()


def _classify(db, run_id):
    con = sqlite3.connect(db)
    try:
        return reward_audit.classify_run(con, run_id)
    finally:
        con.close()


def test_non_backing_passes_never_back_a_run(state_db):
    """Done When 5: security/deception passes + a vacuous + an indeterminate is not backed."""
    run_id = "run-vacuous-not-backed"
    _seed(state_db, run_id, [
        ("security", "pass"), ("deception", "pass"),
        ("hypothesis", "vacuous"), ("test", "indeterminate")])
    assert _classify(state_db, run_id) != reward_audit.BACKED


def test_a_real_pass_backs_the_run(state_db):
    """Done When 5: the same run with a test pass is backed."""
    run_id = "run-vacuous-backed"
    _seed(state_db, run_id, [
        ("security", "pass"), ("deception", "pass"),
        ("hypothesis", "vacuous"), ("test", "pass")])
    assert _classify(state_db, run_id) == reward_audit.BACKED


def test_only_non_backing_passes_are_unmeasured(state_db):
    """Done When 5: only non-backing passes → unmeasured, not contradicted."""
    run_id = "run-vacuous-unmeasured"
    _seed(state_db, run_id, [("security", "pass"), ("deception", "pass")])
    assert _classify(state_db, run_id) == reward_audit.UNMEASURED


def test_a_non_backing_pass_beside_a_failure_is_contradicted(state_db):
    """Done When 5: a failing backing row still contradicts."""
    run_id = "run-vacuous-contradicted"
    _seed(state_db, run_id, [("security", "pass"), ("test", "fail")])
    assert _classify(state_db, run_id) == reward_audit.CONTRADICTED


def test_empty_env_override_makes_every_pass_back(state_db):
    """Done When 5: ``MO_REWARD_NON_BACKING_VERIFIERS=`` (empty) backs again."""
    run_id = "run-vacuous-env-empty"
    _seed(state_db, run_id, [("security", "pass")])
    os.environ["MO_REWARD_NON_BACKING_VERIFIERS"] = ""
    try:
        assert _classify(state_db, run_id) == reward_audit.BACKED
    finally:
        del os.environ["MO_REWARD_NON_BACKING_VERIFIERS"]


def test_non_backing_verifier_constant_is_the_kickoff_set():
    """Done When 5: the module exposes the named non-backing set."""
    assert reward_audit.NON_BACKING_VERIFIERS == {
        "hypothesis", "deception", "security_oracle", "security",
        "dep_guard", "fallback_guard", "kickoff-contract",
    }


# ── X15: the 15 pre-cutoff "judged nothing" passes stop counting ────────────

CUTOFF = reward_audit.VACUOUS_RECORDING_SINCE


def test_pre_vacuous_pass_only_matches_a_pre_cutoff_pass_from_a_named_verifier():
    """Done When 1a: the truth table, with the boundary strict at the top."""
    assert reward_audit.pre_vacuous_pass("deception", "pass", CUTOFF - 1) is True
    assert reward_audit.pre_vacuous_pass("verifiers/hypothesis.py", "pass", 1) is True
    # The cutoff itself is not pre-cutoff.
    assert reward_audit.pre_vacuous_pass("deception", "pass", CUTOFF) is False
    # A non-pass recorded before the cutoff is a measurement.
    assert reward_audit.pre_vacuous_pass("deception", "fail", CUTOFF - 1) is False
    # A verifier that cannot record a vacuous envelope is never excluded.
    assert reward_audit.pre_vacuous_pass("schema", "pass", CUTOFF - 1) is False


def test_pre_vacuous_pass_sql_keeps_exactly_the_post_cutoff_row(state_db):
    """Done When 1b: one pre- and one post-cutoff pass yield exactly one row."""
    run_id = "run-pre-vacuous-sql"
    con = sqlite3.connect(state_db)
    try:
        for result_id, created_at in (
                ("vr-pre-cutoff", CUTOFF - 1), ("vr-post-cutoff", CUTOFF)):
            con.execute(
                "INSERT INTO verifier_results "
                "(result_id, run_id, verifier_name, verdict, created_at) "
                "VALUES (?, ?, 'security_oracle', 'pass', ?)",
                (result_id, run_id, created_at))
        con.commit()
        kept = [row[0] for row in con.execute(
            "SELECT result_id FROM verifier_results "
            "WHERE run_id = ? AND " + reward_audit.pre_vacuous_pass_sql() +
            " ORDER BY result_id", (run_id,)).fetchall()]
    finally:
        con.close()
    assert kept == ["vr-post-cutoff"]


# ── X16: a declared skip is an unmeasured envelope ──────────────────────────


def test_is_unmeasured_envelope_covers_a_declared_skip_and_a_vacuous_one():
    """Done When 1c: pass + status unverified is a skip; a fail is not."""
    assert levels.is_unmeasured_envelope(
        {"pass": True, "status": "unverified"}) is True
    assert levels.is_unmeasured_envelope(
        {"pass": False, "status": "unverified"}) is False
    assert levels.is_unmeasured_envelope(_vacuous()) is True
    # The vacuous predicate itself is unchanged: an unverified status alone is
    # not a vacuous declaration.
    assert levels.is_vacuous_envelope({"status": "unverified"}) is False


def test_a_declared_skip_envelope_is_recorded_as_vacuous(make_node, state_db):
    """Done When 1d: ``pass: true, status: unverified`` records ``vacuous``."""
    ctx, run_id = make_node(envelope={"pass": True, "status": "unverified"})
    rc, reason = _handle_verifier(ctx)
    assert (rc, reason) == (0, "done"), "recording must not change the node outcome"
    assert _recorded(state_db, run_id)[0][1] == "vacuous"

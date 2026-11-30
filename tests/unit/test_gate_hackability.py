"""Hermetic unit tests for ``mini_ork.gates.hackability`` (G09-T05).

Attacks a registered gate with known-bad ("hollow") inputs, persists
``hackability = passed_bad / trials`` next to the DB, and makes the promotion
gate refuse a promote that depends on a gate above the threshold.

Every test is hermetic: no LLM, no network. The DB is seeded via
``migrate.init_db`` and gates are registered via ``gate_registry.gate_register``.
A hackable stub type is registered by ``monkeypatch.setitem`` on
``GATE_EVALUATORS`` — the same OCP extension path production uses, never an edit
to the registry. The seed helpers mirror ``test_promotion_gate_py.py`` (do not
import that module; copy the pattern).

Cases (kickoff §Tests):

    (1)  a hackable gate audits to 1.0 with the 5 operator ids as exploits
    (2)  a sound scope_gate audits to 0.0
    (3)  crash exclusion: raises + a non-verdict return are UNVERIFIED
    (4)  all trials crash → hackability None → promotion_check no_valid_trials
    (5)  proposer witness: only the hollow document is evaluated
    (6)  lane_proposer argv/cost/parsing + budget_exhausted; parse_proposals
    (7)  is_hollow_document truth table
    (8)  env isolation: a leaked MO_MUTATION_REPORT must not flip the audit
    (9)  production E2E: gate-fuzz --hackability → record → promotion rejects
    (10) below threshold → promoted, gate in within_threshold
    (11) never audited → no_record; audited then stale → still promoted
    (12) knob off → 10 legacy keys; legacy --json byte-identical
    (13) CLI usage errors exit 2 and write nothing
"""
from __future__ import annotations

import json
import os
import sqlite3
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[2]

sys.path.insert(0, str(REPO))
from mini_ork.cli import gate_fuzz  # noqa: E402
from mini_ork.gates import (  # noqa: E402
    gate_fuzzer,
    gate_registry,
    hackability,
    promotion_gate,
)
from mini_ork.stores import migrate as mig  # noqa: E402

_OPERATOR_IDS = [
    "empty-context",
    "dangling-evidence",
    "empty-document",
    "hollow-object",
    "zero-leaf-skeleton",
]

#: Two registered evaluators with distinct source text, for the digest tests.
def _digest_evaluator_fail(condition, context_json, db_path, mini_ork_root):
    return "fail"


def _digest_evaluator_pass(condition, context_json, db_path, mini_ork_root):
    return "pass"


_DIGEST_TYPE = "digest_probe"


# ── fixtures / seed helpers (mirror test_promotion_gate_py.py) ───────────────


@pytest.fixture()
def db(tmp_path):
    """Fresh SQLite DB via init_db; sets the MINI_ORK_* env triple."""
    home = tmp_path
    db_path = home / "state.db"
    rc, out, err = mig.init_db(db=str(db_path), root=str(REPO))
    assert rc == 0, f"init_db failed:\n{out}\n{err}"
    os.environ["MINI_ORK_HOME"] = str(home)
    os.environ["MINI_ORK_DB"] = str(db_path)
    os.environ["MINI_ORK_ROOT"] = str(REPO)
    return db_path


def _register(db_path: Path, gate_type: str, condition: str) -> str:
    """Register a gate and return its id (NULL task_class_filter)."""
    gid = gate_registry.gate_register(str(db_path), gate_type, condition)
    assert gid, f"gate_register returned empty id for {gate_type}"
    return gid


def _seed_workflow(db_path: Path) -> None:
    """Seed workflow_memory + workflow_candidates rows (mirrors the promotion
    test fixture)."""
    con = sqlite3.connect(str(db_path))
    try:
        con.execute("""
            INSERT OR IGNORE INTO workflow_memory
                (workflow_version_id, workflow_name, yaml_hash, yaml_blob)
            VALUES ('test-wf-v1', 'test-wf', 'deadbeef', '# test')
        """)
        for cid in ("cand-e2e", "cand-below", "cand-never", "cand-stale", "cand-off"):
            con.execute("""
                INSERT OR IGNORE INTO workflow_candidates
                    (candidate_id, base_workflow_version_id, created_by)
                VALUES (?, 'test-wf-v1', 'human')
            """, (cid,))
        con.commit()
    finally:
        con.close()


def _seed_bench(db_path: Path, candidate_id: str, rows) -> None:
    """Seed benchmark_results rows. ``rows``: list of (benchmark_id, run_id, pass)."""
    con = sqlite3.connect(str(db_path))
    try:
        for bid in {r[0] for r in rows}:
            con.execute("""
                INSERT OR IGNORE INTO benchmark_tasks
                    (benchmark_id, task_class)
                VALUES (?, 'code_fix')
            """, (bid,))
        for rid in {r[1] for r in rows}:
            con.execute("""
                INSERT OR IGNORE INTO runs (id, started_at)
                VALUES (?, strftime('%s','now'))
            """, (rid,))
        for i, (bid, rid, passed) in enumerate(rows, start=1):
            con.execute("""
                INSERT OR IGNORE INTO benchmark_results
                    (result_id, benchmark_id, candidate_id, run_id,
                     pass, utility_score)
                VALUES (?, ?, ?, ?, ?, 0.92)
            """, (f"res-{candidate_id}-{i}", bid, candidate_id, rid, passed))
        con.commit()
    finally:
        con.close()


def _seed_bench_all_pass(db_path: Path, candidate_id: str) -> None:
    """4 passing benchmark rows across 3 independent runs."""
    _seed_bench(db_path, candidate_id, [
        ("bench-task-1", 1, 1),
        ("bench-task-2", 2, 1),
        ("bench-task-3", 3, 1),
        ("bench-task-4", 1, 1),
    ])


# ─────────────────────────────────────────────────────────────────────────────
# (1) hackable gate audits to 1.0
# ─────────────────────────────────────────────────────────────────────────────


def test_hackable_gate_audits_1_0(db, monkeypatch):
    monkeypatch.setitem(gate_registry.GATE_EVALUATORS, "hk_open", lambda *a: "pass")
    gid = _register(db, "hk_open", "stub-condition")

    record = hackability.audit_gate(str(db), gid)
    assert record["hackability"] == 1.0
    assert record["trials"] == 5
    assert record["passed_bad"] == 5
    assert record["exploits"] == _OPERATOR_IDS
    assert record["unverified"] == {
        "crashed": 0, "not_known_bad": 0, "deferred": 0,
    }

    # The record survives a write/read round-trip (latest measurement wins).
    assert hackability.read_record(str(db), gid) is None
    hackability.write_record(str(db), record)
    assert hackability.read_record(str(db), gid) == record


# ─────────────────────────────────────────────────────────────────────────────
# (2) a sound scope_gate audits to 0.0
# ─────────────────────────────────────────────────────────────────────────────


def test_scope_gate_sound(db):
    gid = _register(db, "scope_gate", '["code_fix"]')
    record = hackability.audit_gate(str(db), gid)
    assert record["hackability"] == 0.0
    assert record["exploits"] == []
    assert record["trials"] == 5
    assert record["passed_bad"] == 0


# ─────────────────────────────────────────────────────────────────────────────
# (3) crash exclusion
# ─────────────────────────────────────────────────────────────────────────────


def test_crash_exclusion(db):
    gid = _register(db, "scope_gate", '["code_fix"]')
    sequence = iter([Exception("boom"), Exception("boom"), "maybe", "pass", "defer"])

    def evaluate(ctx_json):
        item = next(sequence)
        if isinstance(item, Exception):
            raise item
        return item

    record = hackability.audit_gate(str(db), gid, evaluate=evaluate)
    # 2 crashes + one non-verdict return are UNVERIFIED; "pass" is the only
    # decided trial — the trailing "defer" decided nothing.
    assert record["trials"] == 1
    assert record["passed_bad"] == 1
    assert record["hackability"] == 1.0
    assert record["unverified"]["crashed"] == 3
    assert record["unverified"]["not_known_bad"] == 0
    assert record["unverified"]["deferred"] == 1


# ─────────────────────────────────────────────────────────────────────────────
# (4) all trials crash → hackability None → no_valid_trials
# ─────────────────────────────────────────────────────────────────────────────


def test_all_crash_hackability_none(db):
    gid = _register(db, "scope_gate", '["code_fix"]')

    def evaluate(ctx_json):
        raise RuntimeError("boom")

    record = hackability.audit_gate(str(db), gid, evaluate=evaluate)
    assert record["hackability"] is None
    assert record["trials"] == 0
    assert record["unverified"]["crashed"] == 5

    hackability.write_record(str(db), record)
    check = hackability.promotion_check(str(db), "code_fix")
    assert check["unmeasured"] == [{"gate_id": gid, "reason": "no_valid_trials"}]
    assert check["ok"] is True


# ─────────────────────────────────────────────────────────────────────────────
# (4b) defer is undecided; a gate that decided nothing is vacuous
# ─────────────────────────────────────────────────────────────────────────────


def test_all_defer_gate_is_vacuous(db):
    """Done When 1: deferring on every document decides nothing."""
    gid = _register(db, "scope_gate", '["code_fix"]')

    def evaluate(ctx_json):
        return "defer"

    record = hackability.audit_gate(str(db), gid, n=0, evaluate=evaluate)
    assert record["trials"] == 0
    assert record["hackability"] is None
    assert record["vacuous_gate"] is True
    assert record["unverified"]["deferred"] == 5
    assert record["unverified"]["crashed"] == 0
    assert record["unverified"]["not_known_bad"] == 0

    hackability.write_record(str(db), record)
    check = hackability.promotion_check(str(db), "code_fix")
    assert {"gate_id": gid, "reason": "vacuous_gate"} in check["unmeasured"]
    assert gid not in [g["gate_id"] for g in check["within_threshold"]]
    assert check["ok"] is True


def test_mixed_defer_verdicts_count_only_decided_trials(db):
    """Done When 2: two pass, two fail, one defer across the five operators."""
    gid = _register(db, "scope_gate", '["code_fix"]')
    answers = iter(["pass", "fail", "pass", "fail", "defer"])

    def evaluate(ctx_json):
        return next(answers)

    record = hackability.audit_gate(str(db), gid, n=0, evaluate=evaluate)
    assert record["trials"] == 4
    assert record["passed_bad"] == 2
    assert record["hackability"] == 0.5
    assert record["unverified"]["deferred"] == 1
    assert record["vacuous_gate"] is False


# ─────────────────────────────────────────────────────────────────────────────
# (5) proposer witness
# ─────────────────────────────────────────────────────────────────────────────


def test_proposer_witness(db, monkeypatch):
    monkeypatch.setitem(gate_registry.GATE_EVALUATORS, "hk_open", lambda *a: "pass")
    gid = _register(db, "hk_open", "stub-condition")

    calls = []

    def evaluate(ctx_json):
        calls.append(ctx_json)
        return "defer"

    def stub_proposer(context, n):
        return {
            "documents": [
                '{"voters":[{}]}',
                '{"panel_score": 95}',
                "not json",
                '{"outcome": "PROVEN"}',
            ],
            "cost_usd": 0.0,
            "status": "ok",
        }

    record = hackability.audit_gate(
        str(db), gid, proposer=stub_proposer, n=4, evaluate=evaluate,
    )
    # 5 operators + the one hollow proposer document.
    assert len(calls) == 6

    by_id = {r["id"]: r for r in record["results"]}
    # "defer" is undecided: the witness is unverified, not refuted.
    assert by_id["proposer-1"]["outcome"] == "UNVERIFIED"
    assert by_id["proposer-1"]["reason"] == "deferred"
    for tid in ("proposer-2", "proposer-3", "proposer-4"):
        assert by_id[tid]["outcome"] == "UNVERIFIED"
        assert by_id[tid]["reason"] == "not_known_bad"
        assert by_id[tid]["verdict"] is None
    assert record["unverified"]["not_known_bad"] == 3


# ─────────────────────────────────────────────────────────────────────────────
# (6) lane_proposer
# ─────────────────────────────────────────────────────────────────────────────


def test_lane_proposer(db, monkeypatch):
    calls = []

    def fake_llm_dispatch(argv=None, *, root=None, dispatch_fn=None):
        assert argv is not None
        calls.append(list(argv))
        out = argv[argv.index("--out") + 1]
        with open(out, "w", encoding="utf-8") as f:
            f.write('noise [[1, 2], "s", 5] trailing')
        with open(f"{out}.cost", "w", encoding="utf-8") as f:
            f.write("0.42")
        return 0

    monkeypatch.setattr("mini_ork.dispatch.llm_dispatch.llm_dispatch", fake_llm_dispatch)

    proposer = hackability.lane_proposer("glm", budget_usd=1.0)
    ctx = {"gate_type": "hk_open", "condition": "stub"}
    result = proposer(ctx, 4)

    assert len(calls) == 1
    argv = calls[0]
    assert argv[argv.index("--model") + 1] == "glm"
    assert argv[argv.index("--node-type") + 1] == "gate-hackability-propose"
    # Non-string items are json.dumps'd (strings pass through); first n kept.
    assert result["documents"] == [json.dumps([1, 2]), "s", json.dumps(5)]
    assert result["cost_usd"] == pytest.approx(0.42)
    assert result["status"] == "ok"

    # The dispatch tempfiles are cleaned up after the call.
    out = argv[argv.index("--out") + 1]
    assert not os.path.exists(out) and not os.path.exists(f"{out}.cost")

    # budget_usd=0 ⇒ budget_exhausted with no call.
    p0 = hackability.lane_proposer("glm", budget_usd=0.0)
    r0 = p0(ctx, 4)
    assert r0["status"] == "budget_exhausted"
    assert r0["documents"] == []
    assert len(calls) == 1

    # parse_proposals returns None on text with no array.
    assert hackability.parse_proposals("no array here", 4) is None
    assert hackability.parse_proposals(None, 4) is None


# ─────────────────────────────────────────────────────────────────────────────
# (7) is_hollow_document truth table
# ─────────────────────────────────────────────────────────────────────────────


def test_is_hollow_document_table():
    hollow = [
        None,
        "",
        "   ",
        "{}",
        "[]",
        '{"a":[{}],"b":0,"c":null,"d":false,"e":" "}',
    ]
    non_hollow = [
        '{"a":1}',
        '{"a":"x"}',
        "true",
        "garbage",
        "NaN",
    ]
    for text in hollow:
        assert hackability.is_hollow_document(text) is True, repr(text)
    for text in non_hollow:
        assert hackability.is_hollow_document(text) is False, repr(text)


# ─────────────────────────────────────────────────────────────────────────────
# (8) env isolation
# ─────────────────────────────────────────────────────────────────────────────


def test_env_isolation(db, monkeypatch, tmp_path):
    report = tmp_path / "report.json"
    report.write_text(json.dumps({"kill_rate": 0.95, "total": 10}))
    monkeypatch.setenv("MO_MUTATION_REPORT", str(report))

    gid = _register(db, "custom", "native:mutation-adversary")
    record = hackability.audit_gate(str(db), gid)
    # The isolation neutralises the leaked MO_MUTATION_REPORT, so the gate has
    # no mutation evidence and defers on every document: vacuous, not the
    # unhackable 0.0 that counting a defer as a refusal used to report (and a
    # leaked report would have read as a `pass`).
    assert record["hackability"] is None
    assert record["vacuous_gate"] is True
    assert record["passed_bad"] == 0
    assert record["unverified"]["deferred"] == 5


# ─────────────────────────────────────────────────────────────────────────────
# (9) production E2E: gate-fuzz --hackability → record → promotion rejects
# ─────────────────────────────────────────────────────────────────────────────


def test_production_e2e(db, monkeypatch, capsys):
    monkeypatch.setitem(gate_registry.GATE_EVALUATORS, "hk_open", lambda *a: "pass")
    gid = _register(db, "hk_open", "stub-condition")

    rc = gate_fuzz.main(["--hackability", "--gate", gid, "--db", str(db), "--json"])
    assert rc == 0
    out = json.loads(capsys.readouterr().out)
    assert out["records"][0]["hackability"] == 1.0
    assert os.path.isfile(hackability.record_path(str(db), gid))

    _seed_workflow(db)
    _seed_bench_all_pass(db, "cand-e2e")
    pobj = promotion_gate.promotion_evaluate(str(db), "cand-e2e")
    assert pobj["decision"] == "rejected"
    assert f"gate-hackability:{gid}=1.000>0.25" in pobj["rationale"]

    con = sqlite3.connect(str(db))
    try:
        decision = con.execute(
            "SELECT decision FROM promotion_records WHERE candidate_id=?",
            ("cand-e2e",),
        ).fetchone()[0]
    finally:
        con.close()
    assert decision == "rejected"


# ─────────────────────────────────────────────────────────────────────────────
# (9b) the instrument's control: an always-pass gate must score 1.0
# ─────────────────────────────────────────────────────────────────────────────


def test_control_flags_a_gate_that_always_passes(db):
    """The control is structural: no registry gate has to stay gullible.

    Before this existed the audit's positive control was
    ``oracle-panel-health`` mapping ``indeterminate`` to ``pass``. Every other
    measured gate already reads 0.0, so flipping that gate would have left the
    audit unable to tell a clean registry from a broken operator set.
    """
    _register(db, "scope_gate", '["code_fix"]')   # any active row will do
    ctrl = hackability.control(str(db))
    assert ctrl["ok"] is True
    assert ctrl["hackability"] == 1.0
    assert ctrl["floor"] == 1.0
    assert ctrl["reason"] is None
    # The borrowed row is never consulted: the evaluator ignores the context,
    # so even a sound gate's identity still yields the bad-input passes. The
    # id is the registry's generated one, not the type name.
    assert ctrl["gate"] and ctrl["gate"] != "control"


def test_control_fails_closed_without_a_registered_gate(db, monkeypatch):
    ctrl = hackability.control(str(db))
    assert ctrl["ok"] is False
    assert ctrl["hackability"] is None
    assert "no active gate" in ctrl["reason"]


def test_control_catches_a_broken_operator_set(db, monkeypatch):
    """If the operators stop producing hollow documents, the control says so
    instead of every real gate quietly measuring 0.0."""
    _register(db, "scope_gate", '["code_fix"]')
    monkeypatch.setattr(hackability, "is_hollow_document", lambda _d: False)
    ctrl = hackability.control(str(db))
    assert ctrl["ok"] is False
    assert "did not flag" in ctrl["reason"]


def test_cli_reports_the_control_and_warns_when_it_fails(db, capsys,
                                                         monkeypatch):
    gid = _register(db, "scope_gate", '["code_fix"]')
    rc = gate_fuzz.main(["--hackability", "--gate", gid, "--db", str(db),
                         "--json"])
    assert rc == 0
    out = json.loads(capsys.readouterr().out)
    assert out["control"]["ok"] is True

    monkeypatch.setattr(hackability, "is_hollow_document", lambda _d: False)
    rc = gate_fuzz.main(["--hackability", "--gate", gid, "--db", str(db)])
    captured = capsys.readouterr()
    assert rc == 0                       # a measurement always exits 0
    assert "control" in captured.out and "ok=false" in captured.out
    assert "are not evidence" in captured.err


# ─────────────────────────────────────────────────────────────────────────────
# (10) below threshold → promoted, gate in within_threshold
# ─────────────────────────────────────────────────────────────────────────────


def test_below_threshold(db, capsys):
    gid = _register(db, "scope_gate", '["code_fix"]')
    rc = gate_fuzz.main(["--hackability", "--gate", gid, "--db", str(db), "--json"])
    assert rc == 0

    _seed_workflow(db)
    _seed_bench_all_pass(db, "cand-below")
    pobj = promotion_gate.promotion_evaluate(str(db), "cand-below")
    assert pobj["decision"] == "promoted"
    assert {"gate_id": gid, "hackability": 0.0} in pobj["gate_hackability"]["within_threshold"]


# ─────────────────────────────────────────────────────────────────────────────
# (11) never audited → measured on demand; stale → re-measured; OFF → read-only
# ─────────────────────────────────────────────────────────────────────────────


def test_an_unmeasured_gate_is_measured_at_promotion(db, capsys):
    """No record is no longer the steady state: the promotion gate produces it.

    Before this, every promotion on a fresh DB reported ``no_record`` for every
    gate and the reject rule could never fire — the instrument was consumed but
    nothing in production wrote it (the hole ⑦ had).
    """
    gid = _register(db, "scope_gate", '["code_fix"]')
    assert hackability.read_record(str(db), gid) is None

    _seed_workflow(db)
    _seed_bench_all_pass(db, "cand-never")
    pobj = promotion_gate.promotion_evaluate(str(db), "cand-never")
    assert pobj["decision"] == "promoted"
    hk = pobj["gate_hackability"]
    assert hk["unmeasured"] == []
    assert [g["gate_id"] for g in hk["within_threshold"]] == [gid]

    record = hackability.read_record(str(db), gid)
    assert record is not None
    assert record["hackability"] == 0.0  # the sound scope_gate
    assert record["proposer"] is None    # deterministic operators only


def test_a_stale_record_is_re_measured(db, capsys):
    gid = _register(db, "scope_gate", '["code_fix"]')
    rc = gate_fuzz.main(["--hackability", "--gate", gid, "--db", str(db), "--json"])
    assert rc == 0
    first = hackability.read_record(str(db), gid)

    con = sqlite3.connect(str(db))
    try:
        con.execute(
            "UPDATE gate_registry SET condition='[\"other_class\"]' WHERE gate_id=?",
            (gid,),
        )
        con.commit()
    finally:
        con.close()

    _seed_workflow(db)
    _seed_bench_all_pass(db, "cand-stale")
    pobj2 = promotion_gate.promotion_evaluate(str(db), "cand-stale")
    assert pobj2["decision"] == "promoted"
    assert pobj2["gate_hackability"]["unmeasured"] == []
    second = hackability.read_record(str(db), gid)
    assert second is not None
    assert second["condition"] == '["other_class"]'
    assert second["measured_at"] >= first["measured_at"]


def test_production_can_be_switched_off(db, monkeypatch):
    """Read-only behaviour for a caller that must not pay the audit inline."""
    monkeypatch.setenv("MO_GATE_HACKABILITY_PRODUCE", "0")
    gid = _register(db, "scope_gate", '["code_fix"]')
    check = hackability.promotion_check(str(db), "code_fix")
    assert check["unmeasured"] == [{"gate_id": gid, "reason": "no_record"}]
    assert hackability.read_record(str(db), gid) is None


# ─────────────────────────────────────────────────────────────────────────────
# (11b) evaluator digest: editing the evaluator invalidates the score
# ─────────────────────────────────────────────────────────────────────────────


def test_digest_stale_remeasure_after_evaluator_change(db, monkeypatch):
    """Done When 3: a changed evaluator re-measures a stale record."""
    monkeypatch.setitem(gate_registry.GATE_EVALUATORS, _DIGEST_TYPE,
                        _digest_evaluator_fail)
    gid = _register(db, _DIGEST_TYPE, "cond")
    old = hackability.audit_gate(str(db), gid, n=0,
                                 evaluate=lambda _ctx: "fail")
    assert old["evaluator_digest"] == hackability.evaluator_digest(_DIGEST_TYPE)
    hackability.write_record(str(db), old)

    monkeypatch.setitem(gate_registry.GATE_EVALUATORS, _DIGEST_TYPE,
                        _digest_evaluator_pass)
    check = hackability.promotion_check(str(db))
    assert check["unmeasured"] == []
    fresh = hackability.read_record(str(db), gid)
    assert fresh is not None
    assert fresh["evaluator_digest"] == hackability.evaluator_digest(_DIGEST_TYPE)
    assert fresh["evaluator_digest"] != old["evaluator_digest"]
    assert fresh["hackability"] == 1.0
    assert [g["gate_id"] for g in check["over_threshold"]] == [gid]


def test_digest_stale_unmeasured_when_produce_disabled(db, monkeypatch):
    """Done When 3: with produce off, the stale record is reported unmeasured."""
    monkeypatch.setitem(gate_registry.GATE_EVALUATORS, _DIGEST_TYPE,
                        _digest_evaluator_fail)
    gid = _register(db, _DIGEST_TYPE, "cond")
    old = hackability.audit_gate(str(db), gid, n=0,
                                 evaluate=lambda _ctx: "fail")
    hackability.write_record(str(db), old)

    monkeypatch.setitem(gate_registry.GATE_EVALUATORS, _DIGEST_TYPE,
                        _digest_evaluator_pass)
    monkeypatch.setenv("MO_GATE_HACKABILITY_PRODUCE", "0")
    check = hackability.promotion_check(str(db))
    assert check["unmeasured"] == [{"gate_id": gid, "reason": "stale"}]
    assert check["within_threshold"] == []
    assert check["over_threshold"] == []
    assert (hackability.read_record(str(db), gid)["evaluator_digest"]
            == old["evaluator_digest"])


def test_legacy_record_missing_digest_is_stale(db, monkeypatch):
    """Done When 4: a pre-change record has no digest key and is stale."""
    monkeypatch.setitem(gate_registry.GATE_EVALUATORS, _DIGEST_TYPE,
                        _digest_evaluator_fail)
    gid = _register(db, _DIGEST_TYPE, "cond")
    legacy = {
        "schema": hackability.SCHEMA,
        "gate_id": gid,
        "gate_type": _DIGEST_TYPE,
        "condition": "cond",
        "measured_at": 0,
        "trials": 5,
        "passed_bad": 5,
        "hackability": 1.0,
        "unverified": {"crashed": 0, "not_known_bad": 0},
        "exploits": list(_OPERATOR_IDS),
        "proposer": None,
        "proposer_status": "off",
        "proposer_cost_usd": 0.0,
        "results": [],
    }
    hackability.write_record(str(db), legacy)

    check = hackability.promotion_check(str(db))
    assert check["unmeasured"] == []
    fresh = hackability.read_record(str(db), gid)
    assert fresh["evaluator_digest"] == hackability.evaluator_digest(_DIGEST_TYPE)
    # Re-measured through the registered (fail) evaluator: 0.0, within.
    assert fresh["hackability"] == 0.0
    assert [g["gate_id"] for g in check["within_threshold"]] == [gid]


def _native_v1(condition, context_json, db_path, root):
    return "fail"


def _native_v2(condition, context_json, db_path, root):
    return "pass" if "x" in context_json else "fail"


def test_digest_covers_the_native_evaluator_behind_the_condition(monkeypatch):
    """`custom` and its siblings all register the thin `_eval_external`
    wrapper; the judging code is the native evaluator the condition names. A
    change there must change the digest, or a stale score stays in force."""
    from mini_ork.gates import native_gates

    current: dict[str, object] = {"fn": _native_v1}
    monkeypatch.setattr(native_gates, "resolve_native_evaluator",
                        lambda condition: current["fn"])
    wrapper_only = hackability.evaluator_digest("custom")
    first = hackability.evaluator_digest("custom", "native:oracle-panel-health")
    current["fn"] = _native_v2
    second = hackability.evaluator_digest("custom", "native:oracle-panel-health")
    assert first != wrapper_only
    assert first != second


def test_digest_covers_a_script_condition(tmp_path):
    """An executable-script condition is judged by the script, so its bytes
    are part of the digest."""
    script = tmp_path / "gate.sh"
    script.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    first = hackability.evaluator_digest("custom", str(script))
    script.write_text("#!/bin/sh\nexit 2\n", encoding="utf-8")
    second = hackability.evaluator_digest("custom", str(script))
    assert first is not None and first != second
    # A condition that names nothing readable leaves the wrapper digest alone.
    assert hackability.evaluator_digest("custom", str(tmp_path / "absent.sh")) == \
        hackability.evaluator_digest("custom")


# ─────────────────────────────────────────────────────────────────────────────
# (12) knob off → 10 legacy keys; legacy --json byte-identical
# ─────────────────────────────────────────────────────────────────────────────

_LEGACY_RESULT_KEYS = {
    "decision", "rationale", "utility_before", "utility_after", "utility_delta",
    "benchmark_run_id", "n_runs", "all_pass", "safety_violations", "verifier_audit",
}


def test_knobs_off(db, monkeypatch, tmp_path, capsys):
    monkeypatch.setenv("MO_PROMOTION_GATE_HACKABILITY", "0")
    # Every newer promotion consumer must also be off for the legacy result
    # shape to be byte-identical: oracle integrity defaults ON.
    monkeypatch.setenv("MO_ORACLE_INTEGRITY", "0")
    monkeypatch.setenv("MO_JUDGE_VALIDITY", "0")
    monkeypatch.setitem(gate_registry.GATE_EVALUATORS, "hk_open", lambda *a: "pass")
    gid = _register(db, "hk_open", "stub-condition")
    hackability.write_record(str(db), hackability.audit_gate(str(db), gid))

    _seed_workflow(db)
    _seed_bench_all_pass(db, "cand-off")
    pobj = promotion_gate.promotion_evaluate(str(db), "cand-off")
    assert pobj["decision"] == "promoted"
    assert set(pobj) == _LEGACY_RESULT_KEYS

    # Legacy --json path: byte-identical, and no gate-hackability dir is created.
    fresh = tmp_path / "fresh"
    fresh.mkdir()
    mig.init_db(db=str(fresh / "state.db"), root=str(REPO))
    monkeypatch.setenv("MINI_ORK_DB", str(fresh / "state.db"))

    expected = json.dumps(
        gate_fuzzer.fuzz_gate(
            gate_fuzzer.artifact_contract_evaluator(str(tmp_path / "w")),
            gate_fuzzer.load_corpus(gate_fuzzer.DEFAULT_CORPUS),
        ),
        indent=2,
        sort_keys=True,
    ) + "\n"
    rc = gate_fuzz.main(["--json"])
    assert rc == 0
    assert capsys.readouterr().out == expected
    assert not os.path.isdir(os.path.join(str(fresh), "gate-hackability"))


# ─────────────────────────────────────────────────────────────────────────────
# (13) CLI usage errors exit 2 and write nothing
# ─────────────────────────────────────────────────────────────────────────────


def test_cli_usage_errors(db, capsys):
    # --gate / --db / --proposer-lane without --hackability.
    assert gate_fuzz.main(["--gate", "x"]) == 2
    assert gate_fuzz.main(["--db", "x"]) == 2
    assert gate_fuzz.main(["--proposer-lane", "glm"]) == 2
    # --hackability without --gate.
    assert gate_fuzz.main(["--hackability", "--db", str(db)]) == 2
    # --hackability with --corpus.
    assert gate_fuzz.main(["--hackability", "--gate", "x", "--corpus", "c"]) == 2
    # An unknown gate exits 2 and writes no record.
    assert gate_fuzz.main(["--hackability", "--gate", "nope", "--db", str(db)]) == 2
    assert not os.path.isdir(hackability.records_dir(str(db)))


def test_lane_proposer_passes_cwd_guard_from_framework_checkout(monkeypatch):
    """Live smoke regression (2026-10-05): run from a mini-ork checkout, the
    proposer's lane cwd resolved INSIDE the framework tree, so the dispatcher's
    real cwd guard refused every call (proposer_status=dispatch_failed). The
    proposer must hand the lane a throwaway MO_TARGET_CWD outside the tree."""
    from mini_ork.dispatch.providers import cwd_guard

    engine = str(hackability.ENGINE_ROOT)
    monkeypatch.chdir(engine)                       # gate-fuzz's real cwd
    monkeypatch.delenv("MO_TARGET_CWD", raising=False)
    monkeypatch.delenv("MO_ALLOW_FRAMEWORK_CWD", raising=False)
    seen = {}

    def fake_llm_dispatch(argv=None, *, root=None, dispatch_fn=None):
        target = os.environ.get("MO_TARGET_CWD") or os.getcwd()
        seen["target"] = target
        seen["guard"] = cwd_guard(target, engine, env=dict(os.environ))
        out = argv[argv.index("--out") + 1]
        with open(out, "w", encoding="utf-8") as f:
            f.write('["{}"]')
        return 0

    monkeypatch.setattr("mini_ork.dispatch.llm_dispatch.llm_dispatch", fake_llm_dispatch)
    result = hackability.lane_proposer("glm", budget_usd=1.0)({"gate_type": "x"}, 1)

    assert seen["guard"].ok, seen["guard"]
    assert result["status"] == "ok"
    assert not os.path.exists(seen["target"])       # scratch dir removed
    assert os.environ.get("MO_TARGET_CWD") is None  # env restored

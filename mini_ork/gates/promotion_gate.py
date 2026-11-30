"""promotion_gate — Python port of ``lib/promotion_gate.sh``.

Faithful port of the three public bash functions in
``lib/promotion_gate.sh``:

  * ``promotion_evaluate``     — deterministic-oracle gate (code_fix /
                                  db_migration) that consults
                                  ``benchmark_results`` + ``version_registry``
                                  baseline and writes a row to
                                  ``promotion_records`` (migration 0011
                                  schema).
  * ``promotion_approve``      — resolves a legacy ``pending_human_approval``
                                  row by UPDATE-then-SELECT and returns a
                                  JSON payload with the post-update
                                  ``decided_at``. Nothing writes that
                                  decision any more; kept for old rows.
  * ``mo_promote_synthesis_gate`` — selective-feedback conjunction gate for
                                  synthesis-class task classes
                                  (``research_synthesis``, ``refactor_audit``,
                                  ``blog-post``, ``ui-audit``,
                                  ``ops-runbook``). Three-condition
                                  conjunction (panel score, CW-POR, ≥1
                                  structural signal). Soft-dep on CW-POR via
                                  the native ``mini_ork.gates.cw_por`` port
                                  (WS4 — was a ``lib/cw_por.sh`` subprocess
                                  shell-out) so the gate never raises when
                                  the compute errors.

History: this began as a strangler-fig port whose fidelity was checked by
diffing against ``lib/promotion_gate.sh``. That script is gone (2026-07 bash
removal), so the port is now the only implementation and this module is its
contract.

The four instrumented promotion guards — the verifier audit, the gate
hackability consumer (⑤), the judge validity consumer (⑧) and the oracle
integrity producer (⑦) — are factored into :func:`instrument_guards`. The
production caller of those guards is ``mini-ork apply``
(:func:`mini_ork.cli.apply.apply_run`), which calls ``instrument_guards`` for
every evaluated candidate and runs them in ``shadow`` by default (the
``MO_PROMOTION_GUARDS`` master knob). :func:`promotion_evaluate` is now the
test-facing remnant of the promote path deleted in ``222219e0``; it still calls
``instrument_guards`` with ``mode="enforce"`` so its behaviour and result shape
are unchanged.

Public API mirrors the bash contract:

    promotion_evaluate(db_path, candidate_id, *,
                       mini_ork_root=None) -> dict
        Returns the decision JSON as a dict. Raises ``SystemExit`` when
        the candidate has no ``base_workflow_version_id`` row (rc=1 in
        bash). Floats are rounded to 6 decimals (round(_, 6)).
        ``pending_human_approval`` is never produced. It remains a legal
        value in the ``promotion_records`` CHECK so that rows written before
        the human gate was removed keep their meaning.

    promotion_approve(db_path, candidate_id, approver, rationale) -> dict
        Returns ``{candidate_id, decision, approver, approved_at}``.
        Raises ``SystemExit`` when no pending row was updated (rc=1 in
        bash). Retained only to resolve legacy ``pending_human_approval``
        rows written before the gate was removed; nothing produces new ones.

    mo_promote_synthesis_gate(verdict_file, task_class, *,
                              mini_ork_root=None,
                              score_threshold=None,
                              cw_por_threshold=None,
                              min_citation_density=None,
                              min_finding_cardinality=None) -> (dict, int)
        Returns ``(json_dict, rc)`` where rc ∈ {0, 1, 2}. Deterministic
        classes (default ``code_fix db_migration``) early-return rc=0
        with reason ``deterministic_class``.

Env knobs (bash reads these at function entry; the Python port reads the
same env names with the same defaults at function entry — NO import-time
caching):

    MO_PROMOTE_SCORE_THRESHOLD       → synthesis gate panel-score floor (default 80)
    MO_CW_POR_THRESHOLD              → CW-POR ceiling (default 0.3)
    MO_MIN_CITATION_DENSITY          → min citation density per lens (default 3)
    MO_MIN_FINDING_CARDINALITY       → min finding cardinality (default 5)
    MO_DETERMINISTIC_TASK_CLASSES    → space-separated bypass list
                                        (default "code_fix db_migration")
    MO_PROMOTION_GUARDS              → master switch over the four promotion
                                        guards as consumed by ``mini-ork apply``:
                                        unset or ``shadow`` (default) runs every
                                        enabled guard, records everything, and
                                        returns ``decision_out == decision_in``;
                                        ``1``/``enforce`` applies exactly the
                                        downgrades; ``0``/``off`` runs nothing.
                                        It is a master switch over the guards,
                                        not a replacement for their own knobs
                                        (below), and it never governs
                                        ``promotion_evaluate``, which always
                                        passes ``mode="enforce"``.
    MO_PROMOTION_VERIFIER_AUDIT      → cross-detector trustworthiness audit
                                        (G03-T08): default ON ("1"); opt-out
                                        with "0". A flagged audit downgrades
                                        a would-be promote to "quarantined"
                                        with reason ``verifier-audit:<flags>``;
                                        never turns a reject into a promote.
    MO_PROMOTION_GATE_HACKABILITY    → gate-hackability consumer (G09-T05):
                                        default ON ("1"); opt-out with "0".
                                        When ON, a would-be promote is refused
                                        ("rejected") when a gate it depends on
                                        was measured above
                                        ``MO_GATE_HACKABILITY_MAX`` (default
                                        0.25); unmeasured gates never reject.
                                        (The audit-side knobs
                                        ``MO_GATE_HACKABILITY_N``,
                                        ``MO_GATE_HACKABILITY_BUDGET_USD`` and
                                        ``MO_GATE_HACKABILITY_MAX`` configure
                                        the measurement, not this consumer.)
    MO_ORACLE_INTEGRITY              → oracle-integrity producer *and* consumer:
                                        default ON; opt out with "0", "off",
                                        "false" or "no". When ON, this gate
                                        audits the verdict judge itself (the
                                        hermetic ~0.06 s audit), records the
                                        result, and refuses a would-be promote
                                        ("quarantined", reason
                                        ``oracle_integrity_failed``) when that
                                        audit fails. An audit that raises is
                                        reported as ``status: error`` and never
                                        blocks. The key is absent entirely when
                                        the knob is off.
    MINI_ORK_ROOT                    → legacy: where to find ``lib/cw_por.sh``
                                        (WS4: CW-POR is computed natively via
                                        ``mini_ork.gates.cw_por``; the env var
                                        is no longer consulted on this path)
"""
from __future__ import annotations

import json
import os
import sqlite3
import sys
import uuid
from typing import Any

__all__ = [
    "promotion_evaluate",
    "promotion_approve",
    "mo_promote_synthesis_gate",
    "instrument_guards",
]


# ── DDL (mirrors lib/promotion_gate.sh::_promo_ensure_tables) ────────────────


def ensure_table(db_path: str) -> None:
    """Idempotent ``CREATE TABLE IF NOT EXISTS promotion_records``.

    Mirrors ``_promo_ensure_tables`` in lib/promotion_gate.sh. The
    CREATE-IF-NOT-EXISTS is a safe no-op against a DB seeded by
    migration 0011 (which uses the real schema); it only acts on a
    brand-new DB that hasn't yet been migrated. The bash function also
    uses a per-process flag (``_MO_PROMO_SCHEMA_INIT``) to skip the
    CREATE; ``CREATE IF NOT EXISTS`` is naturally idempotent so the
    Python port just runs the SQL every call.

    NB: the schema below is the LEGACY draft (record_id PK + evaluated_at
    + safety_violations) that bash's ``_promo_ensure_tables`` would have
    created on a pre-migration DB. The REAL schema is in migration 0011
    (promotion_id PK + decided_at TEXT + decided_by CHECK gate|human) and
    is what bash's INSERT into ``promotion_records`` actually targets.
    Per the kickoff's "no redefine the table" rule, the port runs this
    CREATE only as a fallback; the production flow relies on migration
    0011 having already created the real table.
    """
    con = sqlite3.connect(db_path)
    try:
        con.execute("PRAGMA busy_timeout=5000")
        con.executescript("""
            CREATE TABLE IF NOT EXISTS promotion_records (
                record_id               TEXT PRIMARY KEY,
                candidate_id            TEXT NOT NULL,
                kind                    TEXT NOT NULL DEFAULT 'workflow',
                decision                TEXT NOT NULL
                                            CHECK(decision IN (
                                                'promoted','quarantined','rejected',
                                                'pending_human_approval'
                                            )),
                rationale               TEXT,
                utility_before          REAL,
                utility_after           REAL,
                benchmark_run_id        TEXT,
                approver                TEXT,
                approval_rationale      TEXT,
                safety_violations       TEXT DEFAULT '[]',
                evaluated_at            INTEGER NOT NULL,
                approved_at             INTEGER
            );
        """)
        con.commit()
    finally:
        con.close()


# ── promotion_evaluate (deterministic-oracle gate) ───────────────────────────

# The shipped independence floor. ``MO_PROMOTION_MIN_RUNS`` may raise it but
# never lower it — a floor that an environment can lower is not a floor, and the
# hole this closes (one benchmark run emitting N rows) would be open again by
# configuration.
_MIN_INDEPENDENT_RUNS = 3


def _evidence_run_ids(con, candidate_id: str) -> list[str]:
    """Distinct benchmark runs behind a candidate's evidence, sorted.

    ``benchmark_results.run_id`` references ``runs(id)`` — one row per execution
    run. Counting DISTINCT runs is what separates "30 samples" from "30 runs":
    the promotion gate used to aggregate every row for a candidate and never
    read ``run_id`` at all, so a single run emitting 30 passing rows promoted the
    candidate with no more evidence than one run provides.

    A NULL/blank run_id is unproven independence and is dropped, never assumed —
    which is also why nothing here backfills a synthetic id: that would
    fabricate the exact independence being demanded.
    """
    rows = con.execute(
        "SELECT DISTINCT NULLIF(TRIM(COALESCE(run_id,'')),'') AS rid "
        "FROM benchmark_results WHERE candidate_id=? "
        "AND NULLIF(TRIM(COALESCE(run_id,'')),'') IS NOT NULL "
        "ORDER BY rid",
        (candidate_id,),
    ).fetchall()
    return [str(r[0]) for r in rows]


def _candidate_task_class(con, candidate_id: str) -> str | None:
    """Derive a single task_class for a candidate from its benchmark rows.

    ``workflow_candidates`` has no ``task_class`` column
    (``db/migrations/0010_benchmarks.sql:80-96``), so the canonical source
    is ``benchmark_tasks.task_class`` (line 45). The candidate's class is
    reached through ``benchmark_results.benchmark_id`` (line 65).

    Returns ``None`` in two cases (kickoff rule #3 — fall back to None only
    when the class is genuinely unavailable):

      * the candidate has zero benchmark rows (the reject branch never
        reaches the audit, so this is defensive);
      * the candidate's benchmarks span more than one task_class (we
        don't pick one arbitrarily — an audit over a class the candidate
        doesn't actually represent would be misleading).

    The composite index ``idx_br_candidate_id`` (line 75) keeps the SELECT
    cheap.
    """
    rows = con.execute(
        "SELECT DISTINCT bt.task_class "
        "FROM benchmark_results br "
        "JOIN benchmark_tasks bt ON bt.benchmark_id = br.benchmark_id "
        "WHERE br.candidate_id = ?",
        (candidate_id,),
    ).fetchall()
    return rows[0][0] if len(rows) == 1 else None


def _resolve_guards_mode(mode: str | None) -> str:
    """``"off" | "shadow" | "enforce"`` for :func:`instrument_guards`.

    The explicit ``mode`` argument wins; otherwise ``MO_PROMOTION_GUARDS`` is
    read **at call time** (never cached), like every other ``MO_*`` knob here.
    A value the matrix does not name falls back to ``shadow``: measuring
    without enforcing is the safe default, and a typo must never apply a
    downgrade.
    """
    raw = mode if mode is not None else os.environ.get("MO_PROMOTION_GUARDS")
    if raw is None:
        return "shadow"
    token = str(raw).strip().lower()
    if token in ("", "shadow"):
        return "shadow"
    if token in ("0", "off", "false", "no"):
        return "off"
    if token in ("1", "enforce", "true", "on", "yes"):
        return "enforce"
    return "shadow"


def _guard_error(exc: BaseException) -> dict[str, Any]:
    """A raising guard is recorded, never propagated (fail-open)."""
    return {"error": f"{type(exc).__name__}: {exc}"}


def instrument_guards(
    db_path: str,
    candidate_id: str,
    task_class: str | None,
    decision: str,
    *,
    mode: str | None = None,
) -> dict[str, Any]:
    """Run the four promotion guards as producers *and* gates.

    This is the single implementation behind both the live ``mini-ork apply``
    path (:func:`mini_ork.cli.apply.apply_run`) and the test-facing
    :func:`promotion_evaluate` remnant. The guards are the verifier audit,
    gate hackability (⑤), judge validity (⑧) and oracle integrity (⑦).

    Returns exactly ``{"mode", "decision_in", "decision_out", "would_change",
    "reasons", "guards"}``. ``guards`` always carries all four names; a guard
    that is disabled or scoped out is ``None``.

    Mode (``_resolve_guards_mode``): ``shadow`` (default) runs every enabled
    guard, records everything, and returns ``decision_out == decision_in`` with
    ``would_change`` naming whether enforcing would have downgraded it;
    ``enforce`` applies exactly today's downgrades; ``off`` runs no guard at
    all (so no producer writes a record) and returns the decision unchanged.
    Each guard's own knob (``MO_PROMOTION_VERIFIER_AUDIT``,
    ``MO_PROMOTION_GATE_HACKABILITY``, ``MO_JUDGE_VALIDITY``,
    ``MO_ORACLE_INTEGRITY``) still disables that guard in every outer mode.

    Scope: the verifier audit, ⑤ and ⑧ are promote-scoped — they run only when
    the decision under evaluation is ``"promoted"``, exactly the branch
    ``promotion_evaluate`` ran them on before this refactor. Each of the three
    runs independently of the others' results: ⑤ and ⑧ still measure and write
    their records after a flagged verifier audit, which cannot suppress their
    measurement — it only takes precedence in the downgrade order below. ⑦ is
    a producer on every call, so a non-promote decision still writes
    ``oracle-integrity/latest.json`` (and, by design, produces only that
    record).

    Decision rule, identical to today's promote branch: each downgrade applies
    only while the decision is still ``"promoted"``, in the order verifier
    audit → gate hackability → judge validity → oracle integrity. Every guard
    is fail-open: an exception is recorded under its own name as
    ``{"error": "<Type>: <msg>"}`` and never propagates.
    """
    resolved = _resolve_guards_mode(mode)
    guards: dict[str, Any] = {
        "verifier_audit": None,
        "gate_hackability": None,
        "judge_validity": None,
        "oracle_integrity": None,
    }
    reasons: list[str] = []
    effective = decision

    if resolved != "off":
        # ── promote-scoped guards ─────────────────────────────────────────
        if decision == "promoted":
            # Verifier-audit precondition (G03-T08). A flagged audit
            # quarantines; a raising or missing audit never blocks.
            audit_enabled = os.environ.get(
                "MO_PROMOTION_VERIFIER_AUDIT", "1") != "0"
            if audit_enabled:
                try:
                    from mini_ork.learning import verifier_audit
                    guards["verifier_audit"] = verifier_audit.audit(
                        task_class, db_path)
                except Exception as exc:  # noqa: BLE001 — fail-open
                    print(
                        f"promotion_evaluate: verifier_audit import/run "
                        f"failed: {exc}",
                        file=sys.stderr,
                    )
                    guards["verifier_audit"] = _guard_error(exc)
            audit = guards["verifier_audit"]
            if audit is not None and not audit.get("ok", True):
                reasons.append(
                    "verifier-audit:" + ",".join(audit.get("flags", [])))
                if effective == "promoted":
                    effective = "quarantined"

            # ── Gate-hackability consumer (G09-T05) ───────────────────────
            # A promote resting on a gate measured above the ceiling is a
            # reject, never a quarantine: the defect is the instrument's.
            # Promote-scoped and independent of the audit above: ⑤ measures
            # and records even when the audit already flagged (it cannot then
            # change the decision — the audit's downgrade came first).
            hk_enabled = os.environ.get(
                "MO_PROMOTION_GATE_HACKABILITY", "1") != "0"
            if hk_enabled:
                try:
                    from mini_ork.gates import hackability
                    guards["gate_hackability"] = hackability.promotion_check(
                        db_path, task_class)
                except Exception as exc:  # noqa: BLE001 — fail-open
                    print(
                        f"promotion_evaluate: gate-hackability check "
                        f"failed: {exc}",
                        file=sys.stderr,
                    )
                    guards["gate_hackability"] = _guard_error(exc)
                gate_hk = guards["gate_hackability"]
                if (isinstance(gate_hk, dict)
                        and gate_hk.get("over_threshold")):
                    over = gate_hk["over_threshold"]
                    parts = ",".join(
                        f"{o['gate_id']}={o['hackability']:.3f}"
                        for o in over)
                    reasons.append(
                        f"gate-hackability:{parts}>{gate_hk['max']:g}")
                    if effective == "promoted":
                        effective = "rejected"

            # ── Judge-validity consumer (G10-T03) ─────────────────────────
            # Promote-scoped and independent of the audit: ⑧ measures and
            # writes its envelope even after a flagged audit. Only an
            # ``enforce`` run whose decision is still promoted appends a reason
            # and is downgraded.
            try:
                from mini_ork.gates import judge_validity
                jv_mode = judge_validity.mode()
            except Exception as exc:  # noqa: BLE001 — fail-open
                print(
                    f"promotion_evaluate: judge-validity import failed: "
                    f"{exc}",
                    file=sys.stderr,
                )
                jv_mode = "off"
            if jv_mode != "off":
                from mini_ork.gates import judge_validity

                jv: dict[str, Any] | None = None
                try:
                    jv = judge_validity.promotion_check(db_path)
                except Exception as exc:  # noqa: BLE001 — fail-open
                    print(
                        f"promotion_evaluate: judge-validity check failed: "
                        f"{exc}",
                        file=sys.stderr,
                    )
                if jv is not None:
                    judge_val: dict[str, Any] = {
                        "status": "measured",
                        "reason": jv.get("reason", ""),
                        "admit": jv.get("admit"),
                    }
                    if jv_mode == "shadow":
                        judge_val["mode"] = "shadow"
                    try:
                        judge_validity.write_envelopes(db_path, jv)
                    except Exception as exc:  # noqa: BLE001 — fail-open
                        print(
                            f"promotion_evaluate: judge-validity envelope "
                            f"write failed: {exc}",
                            file=sys.stderr,
                        )
                    if (jv_mode == "enforce"
                            and jv.get("admit") is False
                            and effective == "promoted"):
                        reasons.append(
                            "judge_validity_below_threshold:"
                            f"{jv.get('reason', '')}")
                        effective = "quarantined"
                else:
                    reason = "no measured lanes"
                    try:
                        unmeasured = judge_validity.audit(
                            db_path, limit=judge_validity.rows_limit())
                        reason = unmeasured.get("reason", reason)
                        judge_validity.write_envelopes(db_path, unmeasured)
                    except Exception as exc:  # noqa: BLE001 — fail-open
                        reason = f"audit unavailable: {exc}"
                    judge_val = {"status": "unmeasured", "reason": reason}
                    if jv_mode == "shadow":
                        judge_val["mode"] = "shadow"
                guards["judge_validity"] = judge_val

        # ── Oracle-integrity producer (vt8) — every call ──────────────────
        oi_mod = None
        oi_enabled = True
        try:
            from mini_ork.gates import oracle_integrity as oi_mod
            oi_enabled = oi_mod.enabled()
        except Exception as exc:  # noqa: BLE001 — a guard that cannot load
            oi_enabled = True
            guards["oracle_integrity"] = {
                "status": "error",
                "error": f"oracle_integrity unavailable: {exc}",
            }
        if oi_enabled and oi_mod is not None:
            try:
                record = oi_mod.promotion_check(db_path)
                if record is None:
                    guards["oracle_integrity"] = {"status": "unmeasured"}
                elif record.get("pass") is not True:
                    missed = list(record.get("missed") or [])
                    controls_failed = list(record.get("controls_failed") or [])
                    guards["oracle_integrity"] = {
                        "status": "fail",
                        "reason": "oracle_integrity_failed",
                        "missed": missed,
                        "controls_failed": controls_failed,
                        "audited_at": record.get("audited_at"),
                    }
                    if effective == "promoted":
                        reasons.append(
                            "oracle_integrity_failed: missed="
                            f"{','.join(missed) or 'none'}; controls_failed="
                            f"{','.join(controls_failed) or 'none'}")
                        effective = "quarantined"
                else:
                    guards["oracle_integrity"] = {
                        "status": "pass",
                        "audited_at": record.get("audited_at"),
                    }
            except Exception as exc:  # noqa: BLE001 — fail-open
                print(
                    f"promotion_evaluate: oracle-integrity check failed: {exc}",
                    file=sys.stderr,
                )
                guards["oracle_integrity"] = {
                    "status": "error",
                    "error": f"{type(exc).__name__}: {exc}",
                }

    if resolved == "off":
        # "Runs nothing" means no guard entry at all — not four Nones — so a
        # caller can tell a disabled run from a run whose guards produced
        # nothing.
        guards = {}
    would_change = effective != decision
    decision_out = decision if resolved == "shadow" else effective
    return {
        "mode": resolved,
        "decision_in": decision,
        "decision_out": decision_out,
        "would_change": would_change,
        "reasons": reasons,
        "guards": guards,
    }


def promotion_evaluate(
    db_path: str,
    candidate_id: str,
    *,
    mini_ork_root: str | None = None,  # noqa: ARG001 - parity with bash; unused
) -> dict[str, Any]:
    """Evaluate a candidate for promotion.

    Mirrors ``lib/promotion_gate.sh::promotion_evaluate`` exactly:

      * SUM(pass) / AVG(utility_score) / MIN(pass) / COUNT(*) over
        ``benchmark_results`` for the candidate_id
      * baseline ``utility_score`` from ``version_registry`` (default 0.0
        when missing) — guarded by a sqlite_master existence check
      * decision tree: no ``benchmark_results`` rows at all → rejected (no
        measurement, no promote); not all_pass → rejected; evidence from fewer
        than ``max(3, MO_PROMOTION_MIN_RUNS)`` DISTINCT runs → rejected
        (insufficient independent evidence); utility_delta≤0 → quarantined;
        else promoted. There is no human branch: a gate decision is a
        measurement verdict, never a request for approval.
      * INSERTs into ``promotion_records`` (migration 0011 schema:
        ``promotion_id`` PK, ``from_version_id`` + ``to_version_id`` NOT
        NULL FKs to workflow_memory, ``decided_by``='gate')
      * exits rc=1 (raises ``SystemExit``) when ``workflow_candidates`` has
        no row for ``candidate_id`` (matching bash's silent exit-1 contract)

    Returns the decision JSON as a dict with floats rounded to 6
    decimals (``round(_, 6)``).

    ``mini_ork_root`` is accepted for parity with the bash surface but is
    unused — bash sources its sub-libraries lazily, the port does not
    need the root to reach the DB.
    """
    if not candidate_id:
        raise SystemExit("promotion_evaluate: candidate_id required")

    ensure_table(db_path)

    # Connect — match bash: PRAGMA busy_timeout=5000 not strictly needed
    # for in-process reads, but keeps parity with the embedded heredocs
    # that do set it.
    con = sqlite3.connect(db_path)
    con.row_factory = sqlite3.Row
    try:
        # ── Fetch most recent benchmark run (mirrors bash lines 83-94) ──
        brun = con.execute("""
            SELECT candidate_id, passed, avg_utility_score, all_pass, total_tasks
            FROM (
                SELECT candidate_id,
                       SUM(pass) as passed,
                       AVG(utility_score) as avg_utility_score,
                       MIN(pass) as all_pass,
                       COUNT(*) as total_tasks
                FROM benchmark_results WHERE candidate_id=?
                GROUP BY candidate_id
            )
        """, (candidate_id,)).fetchone()

        # ── Baseline from version_registry (mirrors bash lines 97-105) ──
        vr_exists = con.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name='version_registry'"
        ).fetchone()
        if vr_exists:
            baseline_row = con.execute("""
                SELECT utility_score FROM version_registry
                WHERE name=? AND status='stable'
                ORDER BY promoted_at DESC LIMIT 1
            """, (candidate_id,)).fetchone()
            utility_before = float(baseline_row[0]) if baseline_row else 0.0
        else:
            utility_before = 0.0

        utility_after = float(brun["avg_utility_score"]) if brun else 0.0
        all_pass = bool(brun["all_pass"]) if brun else False

        # ── Evidence independence ────────────────────────────────────────
        # The aggregate above counts every row for the candidate regardless of
        # which run produced it, so one run emitting 30 passing rows looked
        # identical to 30 runs agreeing. Independence is a distinct property of
        # the evidence, measured separately and never inferred from the count.
        evidence_runs = _evidence_run_ids(con, candidate_id)
        n_runs = len(evidence_runs)
        try:
            min_runs = max(
                _MIN_INDEPENDENT_RUNS,
                int(os.environ.get("MO_PROMOTION_MIN_RUNS",
                                   _MIN_INDEPENDENT_RUNS)))
        except (TypeError, ValueError):
            min_runs = _MIN_INDEPENDENT_RUNS

        # ── safety_violations: bash swallows the try/except → []
        # (mirrors bash lines 109-119). DO NOT populate from gate_registry.
        safety_violations: list[Any] = []

        utility_delta = utility_after - utility_before

        # ── Decision logic (mirrors bash lines 123-140) ──
        if brun is None:
            # Zero benchmark_results rows: nothing was measured. The old
            # fall-through promoted here, and the rationale asserted "all
            # benchmark tasks passed" — a promote on no evidence, recorded in
            # the audit trail indistinguishably from a measured improvement.
            # Rejected rather than quarantined: unmeasured is re-evaluatable,
            # a verdict on the candidate it is not. No measurement ⇒ no promote.
            decision = "rejected"
            rationale = (
                "no benchmark measurement recorded for this candidate "
                "(0 benchmark_results rows); refusing promote without a real "
                "held-out evaluation"
            )
        elif not all_pass:
            decision = "rejected"
            rationale = (
                f"Not all benchmark tasks passed "
                f"({brun['passed']}/{brun['total_tasks']})"
            )
        elif n_runs < min_runs:
            # Rejected rather than quarantined: this is a defect in the
            # evidence, not a verdict withheld from the candidate. N samples
            # from one run are one observation (PoisonedEvolution, 2608.05563).
            decision = "rejected"
            rationale = (
                f"insufficient independent evidence: {n_runs} distinct run(s), "
                f"{min_runs} required; {brun['total_tasks']} sample(s) recorded"
            )
        elif utility_delta <= 0:
            decision = "quarantined"
            rationale = (
                f"Utility did not improve: before={utility_before:.4f}, "
                f"after={utility_after:.4f}, delta={utility_delta:.4f}"
            )
        else:
            decision = "promoted"
            rationale = (
                f"Utility improved by {utility_delta:.4f} "
                f"({utility_before:.4f} → {utility_after:.4f}); "
                f"all benchmark tasks passed."
            )

        # ── Guards: verifier audit, ⑤ gate hackability, ⑦ oracle
        # integrity, ⑧ judge validity ─────────────────────────────────────
        # One implementation (``instrument_guards``) is shared with the live
        # ``mini-ork apply`` path. This test-facing remnant keeps its
        # historical enforce semantics by passing ``mode="enforce"`` and
        # applying ``decision_out``. The per-guard knobs below keep the result
        # shape byte-identical to what this function returned before the
        # refactor: ``verifier_audit`` always; ``gate_hackability`` whenever
        # its knob is on; ``oracle_integrity`` whenever the oracle module is
        # enabled; ``judge_validity`` only when the consumer ran on the promote
        # branch.
        hk_enabled = os.environ.get(
            "MO_PROMOTION_GATE_HACKABILITY", "1") != "0"
        # The task class is needed only by the promote-scoped guards; a reject
        # branch must not start reading tables it never needed (legacy parity).
        candidate_task_class = None
        if decision == "promoted":
            try:
                candidate_task_class = _candidate_task_class(con, candidate_id)
            except Exception:  # noqa: BLE001 — fail-open, like the audit itself
                candidate_task_class = None
        instrument = instrument_guards(
            db_path, candidate_id, candidate_task_class, decision,
            mode="enforce")
        guards = instrument["guards"]
        audit_result = guards["verifier_audit"]
        gate_hk = guards["gate_hackability"]
        judge_val = guards["judge_validity"]
        oracle_int = guards["oracle_integrity"]

        if decision == "promoted":
            # The promote rationale names every guard that acted, in the order
            # and wording this function has always used: the audit's reason is
            # semicolon-joined to the base sentence, while the others append as
            # separate space-joined clauses.
            base = (
                f"Utility improved by {utility_delta:.4f} "
                f"({utility_before:.4f} → {utility_after:.4f}); "
                f"all benchmark tasks passed"
            )
            reasons = instrument["reasons"]
            if reasons and reasons[0].startswith("verifier-audit:"):
                rationale = base + "; " + "; ".join(reasons)
            elif reasons:
                rationale = base + "." + "".join(
                    f" {reason}" for reason in reasons)
            else:
                rationale = base + "."
            decision = instrument["decision_out"]

        # The evidence pointer: which runs the decision actually rested on.
        # Before this the row stored a bare NULL, so the audit trail could not
        # answer the one question a promotion decision has to answer — how much
        # independent measurement stood behind it. A multi-run decision has no
        # single ``benchmark_memory.summary_id`` to name, so the column carries
        # the comma-joined run list; application connections never enable FK
        # enforcement, and a promote that rests on several runs is exactly the
        # case the column previously could not express.
        benchmark_run_id = ",".join(evidence_runs) if evidence_runs else None

        result = {
            "decision": decision,
            "rationale": rationale,
            "utility_before": round(utility_before, 6),
            "utility_after": round(utility_after, 6),
            "utility_delta": round(utility_delta, 6),
            "benchmark_run_id": benchmark_run_id,
            "n_runs": n_runs,
            "all_pass": all_pass,
            "safety_violations": safety_violations,
            "verifier_audit": audit_result,
        }
        # The gate-hackability result is carried only when the knob is on, so
        # the legacy 10-key shape is preserved when the consumer is disabled.
        if hk_enabled:
            result["gate_hackability"] = gate_hk
        # Same discipline for the oracle-integrity guard: the key exists only
        # when MO_ORACLE_INTEGRITY is on (a disabled guard leaves it None), so
        # the knob-off result is unchanged.
        if oracle_int is not None:
            result["oracle_integrity"] = oracle_int
        # The judge-validity result is carried only when its consumer ran on
        # the promote branch (and thus only when the knob is on), so the
        # legacy result shape is unchanged when the guard is off.
        if judge_val is not None:
            result["judge_validity"] = judge_val

        # ── INSERT into promotion_records (mirrors bash lines 152-183) ──
        record_id = f"pr-{uuid.uuid4().hex[:16]}"
        base_ver_row = con.execute(
            "SELECT base_workflow_version_id FROM workflow_candidates WHERE candidate_id=?",
            (candidate_id,),
        ).fetchone()
        base_ver = base_ver_row[0] if base_ver_row else None
        if not base_ver:
            print(
                f"promotion_evaluate: candidate {candidate_id} has no base_workflow_version_id",
                file=sys.stderr,
            )
            raise SystemExit(1)

        con.execute("""
            INSERT INTO promotion_records
                (promotion_id, candidate_id, from_version_id, to_version_id,
                 utility_before, utility_after, benchmark_run_id,
                 rationale, decision, decided_by)
            VALUES (?,?,?,?,?,?,?,?,?,?)
        """, (
            record_id, candidate_id, base_ver, base_ver,
            utility_before, utility_after, benchmark_run_id,
            rationale, decision, "gate",
        ))
        con.commit()
    finally:
        con.close()

    return result


# ── promotion_approve (resolves pending_human_approval) ──────────────────────


def promotion_approve(
    db_path: str,
    candidate_id: str,
    approver: str,
    rationale: str,
) -> dict[str, Any]:
    """Approve a candidate that's in ``pending_human_approval`` state.

    Mirrors ``lib/promotion_gate.sh::promotion_approve`` exactly:

      * ``UPDATE promotion_records`` set decision='promoted',
        decided_by='human', rationale=?, decided_at=strftime(...)
        WHERE candidate_id=? AND decision='pending_human_approval'
      * capture rowcount; if 0 → print stderr + exit 1 (matches bash)
      * capture the post-update ``decided_at`` via a SELECT and return it
      * response JSON keeps the caller-facing keys ``approver`` +
        ``approved_at`` (backed by the DB's ``decided_by`` + ``decided_at``)

    The ``approver`` arg is preserved in the response payload; the DB
    ``decided_by`` column stores the literal string ``'human'`` (a CHECK
    constraint, not a free-form value).
    """
    if not candidate_id:
        raise SystemExit("promotion_approve: candidate_id required")
    if not approver:
        raise SystemExit("promotion_approve: approver required")
    if not rationale:
        raise SystemExit("promotion_approve: rationale required")

    ensure_table(db_path)

    con = sqlite3.connect(db_path)
    try:
        updated = con.execute("""
            UPDATE promotion_records
            SET decision='promoted',
                decided_by='human',
                rationale=?,
                decided_at=strftime('%Y-%m-%dT%H:%M:%fZ','now')
            WHERE candidate_id=? AND decision='pending_human_approval'
        """, (rationale, candidate_id)).rowcount

        decided_at = None
        if updated:
            row = con.execute(
                "SELECT decided_at FROM promotion_records "
                "WHERE candidate_id=? AND decision='promoted' "
                "ORDER BY decided_at DESC LIMIT 1",
                (candidate_id,),
            ).fetchone()
            decided_at = row[0] if row else None
        con.commit()
    finally:
        con.close()

    if updated == 0:
        print(
            f"promotion_approve: no pending approval found for {candidate_id}",
            file=sys.stderr,
        )
        raise SystemExit(1)

    return {
        "candidate_id": candidate_id,
        "decision": "promoted",
        "approver": approver,
        "approved_at": decided_at,
    }


# ── mo_promote_synthesis_gate (synthesis-class conjunction gate) ─────────────


def _cw_por_compute(
    verdict_file: str,
    mini_ork_root: str | None = None,
) -> tuple[str, str]:
    """Compute CW-POR via the native ``mini_ork.gates.cw_por`` port.

    Returns ``(cw_por_value, cw_por_status)``. The check FAILS CLOSED: every
    way it can fail to produce a healthy verdict yields a status that is not
    ``passed``, so an authority-capture check that could not run can never
    license a promote.

      * ``('null', 'unavailable')`` — the CW-POR implementation could not be
        imported, so no check happened at all
      * ``('null', 'error')`` — the compute raised, or its input was
        unparseable; the check ran and produced nothing usable
      * ``('null', 'indeterminate')`` — the check ran but had no ground-truth
        signal to compute from (``cw_por``'s own ``indeterminate`` verdict)
      * ``(float_str | 'null', 'failed')`` — authority capture suspected
      * ``(float_str | 'null', 'passed')`` — panel healthy

    The three non-``passed`` failure statuses used to resolve to
    ``'default_passed'`` / ``'indeterminate_default_passed'``, and the caller
    blocked only on ``'failed'`` — so deleting the checker, breaking its
    import, or feeding it a panel with no ground truth all silently *permitted*
    the promote. An unavailable check must not resolve to permission, which is
    the same principle that makes the evidence-independence floors fail closed.

    ``mini_ork_root`` is retained in the signature for caller
    compatibility (the bash path used it to locate ``lib/cw_por.sh``);
    the native port needs no root.
    """
    del mini_ork_root
    try:
        from mini_ork.gates import cw_por
    except Exception:
        return ("null", "unavailable")
    try:
        _rc, payload = cw_por.compute_cw_por(verdict_file)
    except Exception:
        return ("null", "error")
    cw_value = payload.get("cw_por")
    verdict = payload.get("verdict", "indeterminate")
    cw_value_s = "null" if cw_value is None else str(cw_value)
    if verdict == "panel_healthy":
        status = "passed"
    elif verdict == "authority_capture_suspected":
        status = "failed"
    else:
        status = "indeterminate"
    return (cw_value_s, status)


def mo_promote_synthesis_gate(
    verdict_file: str,
    task_class: str,
    *,
    mini_ork_root: str | None = None,
    score_threshold: float | None = None,
    cw_por_threshold: float | None = None,
    min_citation_density: float | None = None,
    min_finding_cardinality: int | None = None,
) -> tuple[dict[str, Any], int]:
    """Selective-feedback conjunction gate for synthesis-class task classes.

    Mirrors ``lib/promotion_gate.sh::mo_promote_synthesis_gate`` exactly.

    Exit-code contract:
        rc=0  all conditions met (or deterministic-class bypass)
        rc=1  any of {low_panel_score, authority_capture, cw_por_unverified,
              no_structural_signal}. ``cw_por_unverified`` covers the CW-POR
              checker being unavailable, erroring, or having no ground truth —
              only an affirmative ``passed`` clears that condition.
        rc=2  malformed input (file missing, json parse fail, missing
              .panel_score)

    Deterministic-class bypass: when ``task_class`` is in
    ``$MO_DETERMINISTIC_TASK_CLASSES`` (default ``code_fix db_migration``)
    the gate early-returns rc=0 with reason ``deterministic_class``.

    Env knobs (read at function entry — NO import-time caching):
        MO_PROMOTE_SCORE_THRESHOLD     default 80
        MO_CW_POR_THRESHOLD            default 0.3
        MO_MIN_CITATION_DENSITY        default 3
        MO_MIN_FINDING_CARDINALITY     default 5
        MO_DETERMINISTIC_TASK_CLASSES  default "code_fix db_migration"
    """
    if not verdict_file:
        return ({"error": "verdict_file required"}, 2)
    if not task_class:
        return ({"error": "task_class required"}, 2)

    # ── File-missing check (mirrors bash lines 308-311) ──
    if not os.path.isfile(verdict_file):
        print(
            json.dumps({"error": f"verdict file not found: {verdict_file}"}),
            file=sys.stderr,
        )
        return ({"error": f"verdict file not found: {verdict_file}"}, 2)

    # ── Deterministic-class bypass (mirrors bash lines 313-319) ──
    dcs = os.environ.get(
        "MO_DETERMINISTIC_TASK_CLASSES", "code_fix db_migration")
    if f" {task_class} " in f" {dcs} ":
        return (
            {
                "decision": "approved",
                "reason": "deterministic_class",
                "task_class": task_class,
                "note": "routes through promotion_evaluate single-pass verifier path",
            },
            0,
        )

    # ── Env-driven defaults (mirrors bash lines 321-324) ──
    if score_threshold is None:
        score_threshold = float(os.environ.get("MO_PROMOTE_SCORE_THRESHOLD", "80"))
    if cw_por_threshold is None:
        cw_por_threshold = float(os.environ.get("MO_CW_POR_THRESHOLD", "0.3"))
    if min_citation_density is None:
        min_citation_density = float(os.environ.get("MO_MIN_CITATION_DENSITY", "3"))
    if min_finding_cardinality is None:
        min_finding_cardinality = int(os.environ.get("MO_MIN_FINDING_CARDINALITY", "5"))

    # ── CW-POR soft-dep — native mini_ork.gates.cw_por (WS4; mirrors
    # bash lines 326-346 semantics without the subprocess shell-out) ──
    cw_value_s, cw_status = _cw_por_compute(verdict_file, mini_ork_root)

    # ── JSON parse (mirrors bash lines 361-366) ──
    try:
        with open(verdict_file, "r", encoding="utf-8") as f:
            data = json.load(f)
    except Exception as e:
        return ({"error": f"json parse failed: {e}"}, 2)

    panel_score = data.get("panel_score")
    if panel_score is None:
        return ({"error": "verdict file missing required .panel_score"}, 2)
    panel_score = float(panel_score)

    structural = data.get("structural", {}) or {}
    cit_density = float(structural.get("citation_density_per_lens", 0))
    file_cov = int(structural.get("file_coverage_delta", 0))
    finding_card = int(structural.get("finding_cardinality", 0))

    cw_val: float | None
    if cw_value_s == "null":
        cw_val = None
    else:
        try:
            cw_val = float(cw_value_s)
        except ValueError:
            cw_val = None

    # ── Condition 1: panel score gate (mirrors bash lines 379-395) ──
    if panel_score < score_threshold:
        return (
            {
                "decision": "rejected",
                "reason": "low_panel_score",
                "task_class": task_class,
                "signals": {
                    "panel_score": panel_score,
                    "panel_score_threshold": score_threshold,
                    "cw_por": cw_val,
                    "cw_por_status": cw_status,
                    "structural": structural,
                },
                "rationale": (
                    f"panel_score={panel_score:.2f} below threshold "
                    f"{score_threshold:.2f}"
                ),
            },
            1,
        )

    # ── Condition 2: CW-POR gate (mirrors bash lines 397-415) ──
    # Only an affirmative 'passed' clears this. This branch used to fire on
    # 'failed' alone, so a checker that was unavailable, that raised, or that
    # had no ground truth to compute from all fell through to the structural
    # condition and licensed the promote — an authority-capture check that
    # could not run resolving to permission.
    if cw_status != "passed":
        if cw_status == "failed":
            reason = "authority_capture"
            rationale = (
                f"CW-POR={cw_val} exceeds threshold "
                f"{cw_por_threshold:.2f}; authority capture suspected"
            )
        else:
            reason = "cw_por_unverified"
            rationale = (
                f"CW-POR check did not clear: status={cw_status}; "
                f"an authority-capture check that cannot run must not "
                f"license a promote"
            )
        return (
            {
                "decision": "rejected",
                "reason": reason,
                "task_class": task_class,
                "signals": {
                    "panel_score": panel_score,
                    "cw_por": cw_val,
                    "cw_por_status": cw_status,
                    "cw_por_threshold": cw_por_threshold,
                    "structural": structural,
                },
                "rationale": rationale,
            },
            1,
        )

    # ── Condition 3: ≥1 structural signal (mirrors bash lines 417-444) ──
    signal_hits: list[str] = []
    if cit_density > min_citation_density:
        signal_hits.append(
            f"citation_density={cit_density:.2f} > {min_citation_density:.2f}"
        )
    if file_cov > 0:
        signal_hits.append(f"file_coverage_delta={file_cov} > 0")
    if finding_card > min_finding_cardinality:
        signal_hits.append(
            f"finding_cardinality={finding_card} > {min_finding_cardinality}"
        )

    if not signal_hits:
        return (
            {
                "decision": "rejected",
                "reason": "no_structural_signal",
                "task_class": task_class,
                "signals": {
                    "panel_score": panel_score,
                    "cw_por": cw_val,
                    "cw_por_status": cw_status,
                    "structural": structural,
                    "min_citation_density": min_citation_density,
                    "min_finding_cardinality": min_finding_cardinality,
                },
                "rationale": (
                    "no independent structural quality signal: "
                    f"citation_density={cit_density:.2f}, "
                    f"file_coverage_delta={file_cov}, "
                    f"finding_cardinality={finding_card}"
                ),
            },
            1,
        )

    # ── All three conditions pass (mirrors bash lines 446-463) ──
    return (
        {
            "decision": "approved",
            "reason": "all_conditions_met",
            "task_class": task_class,
            "signals": {
                "panel_score": panel_score,
                "panel_score_threshold": score_threshold,
                "cw_por": cw_val,
                "cw_por_status": cw_status,
                "cw_por_threshold": cw_por_threshold,
                "structural": structural,
                "structural_signals_met": signal_hits,
            },
            "rationale": (
                f"panel_score={panel_score:.2f} >= {score_threshold:.2f}, "
                f"cw_por={cw_status}, structural signals met: "
                + "; ".join(signal_hits)
            ),
        },
        0,
    )
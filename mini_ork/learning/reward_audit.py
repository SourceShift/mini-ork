"""Pair GRPO rewards with independent verifier evidence.

``write_grpo_advantages`` learns from every trace whose ``validity`` says the
agent controlled the outcome. That says nothing about whether the run actually
*passed* anything: a ``status='success'`` trace can carry an approving reviewer
verdict while the run's ``verifier_results`` rows are all failures. Learning
from that row trains the loop on the claim instead of the measurement.

This module is the measurement half:

* :func:`classify_run` reads ``verifier_results`` for one run id and returns
  ``"backed"`` (at least one backing pass), ``"contradicted"`` (rows exist, but
  none is a backing pass and not every row is a non-backing pass), or
  ``"unmeasured"`` (no rows, a database that predates migration 0025, or only
  non-backing passes — hazard scanners saying "found nothing"). Only
  ``"contradicted"`` is evidence of disagreement; absence of evidence is never
  treated as evidence of failure.
* :func:`pair` applies that rule to a reward: a positive reward
  (``>= DEFAULT_POSITIVE``) with contradicted evidence is dropped (``None``);
  everything else passes through unchanged.
* :func:`audit` reports the same classification over recent traces.
* :func:`enqueue_divergences` surfaces drops to the operator through
  ``mo_inbox_gates`` under ``gate_id='reward_evidence_divergence'`` — a column
  equality query, no prose parsing. Enqueueing is idempotent per
  ``(feature, phase)``: a divergence the operator already saw — in any status —
  is never written twice.
* :func:`dedupe_divergence_rows` collapses duplicates that earlier writebacks
  already wrote, keeping the smallest ``inbox_id`` per ``(feature, phase)`` and
  never touching a resolved row or another gate's rows.

All queries are read-only. Run ids are opaque TEXT keys — never int-cast.
"""
from __future__ import annotations

import os
import sqlite3
from typing import Any

__all__ = [
    "DEFAULT_POSITIVE",
    "UNMEASURED",
    "BACKED",
    "CONTRADICTED",
    "CONTRADICTED_REASON",
    "DIVERGENCE_GATE_ID",
    "DEFAULT_ENQUEUE_LIMIT",
    "NON_BACKING_VERIFIERS",
    "VACUOUS_RECORDING_SINCE",
    "VACUOUS_CAPABLE_VERIFIERS",
    "pre_vacuous_pass",
    "pre_vacuous_pass_sql",
    "classify_run",
    "pair",
    "audit",
    "enqueue_divergences",
    "dedupe_divergence_rows",
]

#: Rewards at or above this are positive and need evidence of success.
DEFAULT_POSITIVE = 0.5

UNMEASURED = "unmeasured"
BACKED = "backed"
CONTRADICTED = "contradicted"

#: Verifiers whose ``pass`` says "I found no hazard / had nothing to check",
#: never "the change works". A row from one of these is not independent
#: evidence for a reward. ``MO_REWARD_NON_BACKING_VERIFIERS`` — a comma list —
#: replaces this set when present (an empty string means "back everything").
NON_BACKING_VERIFIERS = {
    "hypothesis",
    "deception",
    "security_oracle",
    "security",
    "dep_guard",
    "fallback_guard",
    "kickoff-contract",
}

_ENV_NON_BACKING = "MO_REWARD_NON_BACKING_VERIFIERS"

#: Before this epoch a verifier that declared ``vacuous`` was still recorded in
#: ``verifier_results`` as ``verdict='pass'``. Commit 8ec15d6f (epoch
#: 1796031016, 2026-11-30 09:30:16 UTC) fixed the recorder, so only rows
#: *strictly* older than the fix can be such a mis-recorded pass. The live DB
#: holds 15 of them; no back-fill rewrites them, they are excluded at read time
#: by :func:`pre_vacuous_pass` / :func:`pre_vacuous_pass_sql`.
VACUOUS_RECORDING_SINCE = 1796031016

#: Verifiers that could ever publish a vacuous envelope — the ones whose
#: pre-cutoff ``pass`` rows may be a "judged nothing" record. A verdict from any
#: other verifier is a real measurement and is never excluded.
VACUOUS_CAPABLE_VERIFIERS = frozenset({
    "hypothesis",
    "deception",
    "security_oracle",
})


def _non_backing_verifiers() -> set[str]:
    """The non-backing verifier names in force for this call.

    Read at call time — never at import time — so an operator can change the
    classification between runs without reimporting the module. When the env
    var is present it replaces the default set entirely; ``""`` yields the
    empty set (every genuine pass backs again).
    """
    raw = os.environ.get(_ENV_NON_BACKING)
    if raw is None:
        return set(NON_BACKING_VERIFIERS)
    return {name.strip() for name in raw.split(",") if name.strip()}


def _normalise_verifier_name(verifier_name) -> str:
    """A verifier ref reduced to its bare stem.

    ``verifier_results.verifier_name`` holds the ``verifier_ref`` basename
    (``verifiers/hypothesis.py``), while the set above names the stems
    (``hypothesis``). Strip a leading ``verifiers/`` and one trailing
    ``.py``/``.sh``. A missing name normalises to the empty string, which is
    in no set.
    """
    name = "" if verifier_name is None else str(verifier_name)
    if name.startswith("verifiers/"):
        name = name[len("verifiers/"):]
    for suffix in (".py", ".sh"):
        if name.endswith(suffix):
            return name[: -len(suffix)]
    return name


def pre_vacuous_pass(verifier_name, verdict, created_at) -> bool:
    """True for a pre-cutoff ``pass`` a vacuous-capable verifier mis-recorded.

    Before :data:`VACUOUS_RECORDING_SINCE` (commit 8ec15d6f) a verifier that
    declared ``vacuous`` was recorded as ``verdict='pass'``. Such a row says
    the verifier *judged nothing*, not that the change works. True only when
    the normalised name is in :data:`VACUOUS_CAPABLE_VERIFIERS`, the verdict is
    exactly ``pass``, and ``created_at`` is a number strictly below the cutoff.

    ``created_at`` that is ``NULL``, absent or non-numeric is **not**
    pre-vacuous — the row keeps counting, so a database that never stores a
    timestamp is never silently emptied. :func:`pre_vacuous_pass_sql` is the
    branch-for-branch SQL twin of this predicate.
    """
    if _normalise_verifier_name(verifier_name) not in VACUOUS_CAPABLE_VERIFIERS:
        return False
    if verdict is None or str(verdict) != "pass":
        return False
    if not isinstance(created_at, (int, float)):
        return False
    return created_at < VACUOUS_RECORDING_SINCE


def _normalised_name_sql(column: str) -> str:
    """SQL mirror of :func:`_normalise_verifier_name` for ``column``.

    ``GLOB`` rather than ``LIKE``: LIKE is ASCII-case-insensitive, while
    ``str.startswith`` is case-sensitive, and the two must agree row for row.
    """
    stem = (
        f"(CASE WHEN {column} GLOB 'verifiers/*' "
        f"THEN substr({column}, {len('verifiers/') + 1}) ELSE {column} END)"
    )
    return (
        f"(CASE WHEN {stem} GLOB '*.py' OR {stem} GLOB '*.sh' "
        f"THEN substr({stem}, 1, length({stem}) - 3) ELSE {stem} END)"
    )


def pre_vacuous_pass_sql(alias: str = "") -> str:
    """The SQL ``NOT (...)`` predicate equivalent to :func:`pre_vacuous_pass`.

    A row survives the WHERE clause with this fragment exactly when
    :func:`pre_vacuous_pass` returns False for it: a pre-cutoff pass from a
    vacuous-capable verifier is dropped; a post-cutoff pass, a non-pass and any
    other verifier's row are kept. ``alias`` names the table when the query
    joins one (``pre_vacuous_pass_sql("vr")`` → ``vr.verifier_name``).

    Built only from :data:`VACUOUS_CAPABLE_VERIFIERS` and
    :data:`VACUOUS_RECORDING_SINCE` — never from caller input. ``COALESCE``
    keeps a NULL name, verdict or timestamp on the *kept* side, matching the
    Python predicate instead of letting SQL's NULL logic drop the row.
    """
    prefix = f"{alias}." if alias else ""
    name = _normalised_name_sql(f"COALESCE({prefix}verifier_name, '')")
    names = ", ".join(
        f"'{n}'" for n in sorted(VACUOUS_CAPABLE_VERIFIERS)
    )
    return (
        "NOT ("
        f"{name} IN ({names}) "
        f"AND COALESCE({prefix}verdict, '') = 'pass' "
        f"AND {prefix}created_at IS NOT NULL "
        f"AND {prefix}created_at < {VACUOUS_RECORDING_SINCE}"
        ")"
    )

#: Why a run classified as contradicted.
CONTRADICTED_REASON = "run has verifier rows and none is a pass"

#: ``mo_inbox_gates.gate_id`` for an evidence divergence — queryable by equality.
DIVERGENCE_GATE_ID = "reward_evidence_divergence"

#: Per-call cap, overridable with ``MO_REWARD_DIVERGENCE_ENQUEUE_LIMIT``.
DEFAULT_ENQUEUE_LIMIT = 50


def classify_run(con: sqlite3.Connection, run_id: Any) -> str:
    """Classify one run's independent verifier evidence.

    ``"backed"`` — at least one *backing* pass: ``verdict='pass'``,
    ``is_false_positive=0``, and ``verifier_name`` not in
    :data:`NON_BACKING_VERIFIERS` (or its env override). A hazard scanner's
    "found nothing" pass is not evidence the change works.
    ``"contradicted"`` — rows exist for the run, but none is a backing pass and
    not every row is a non-backing pass (a fail, an indeterminate, a vacuous,
    a flagged row, or any mix).
    ``"unmeasured"`` — no rows for the run, no ``verifier_results`` table
    (legacy DBs predate migration 0025), or the run's only rows are non-backing
    passes: nothing measured anything, so there is no disagreement to record.
    This never raises: a writeback running against a pre-0025 database must
    keep working.

    Rows :func:`pre_vacuous_pass_sql` excludes never reach that judgement: a
    pre-cutoff pass from a vacuous-capable verifier recorded a verifier that
    judged nothing, so it is not evidence either way.

    Read-only. The caller owns ``con``; this function neither commits nor
    closes it.
    """
    if run_id is None:
        return UNMEASURED
    key = str(run_id)
    if not key:
        return UNMEASURED
    non_backing = _non_backing_verifiers()
    try:
        rows = con.execute(
            "SELECT verdict, is_false_positive, verifier_name "
            "FROM verifier_results WHERE run_id=? "
            f"AND {pre_vacuous_pass_sql()}",
            (key,),
        ).fetchall()
    except sqlite3.OperationalError:
        return UNMEASURED
    if not rows:
        return UNMEASURED
    backing = 0
    only_non_backing_passes = True
    for verdict, is_false_positive, verifier_name in rows:
        genuine_pass = (
            str(verdict) == "pass" and int(is_false_positive or 0) == 0
        )
        if not genuine_pass:
            only_non_backing_passes = False
            continue
        if str(verifier_name) in non_backing:
            continue
        backing += 1
    if backing > 0:
        return BACKED
    if only_non_backing_passes:
        return UNMEASURED
    return CONTRADICTED


def pair(reward: float | None, evidence: str) -> tuple[float | None, str]:
    """Return ``(reward, evidence)`` after the evidence filter.

    ``reward is None`` is passed through untouched. A reward below
    ``DEFAULT_POSITIVE`` needs no evidence of success, so it is never dropped —
    the threshold is inclusive, so exactly ``0.5`` is positive. A positive
    reward with ``"contradicted"`` evidence becomes ``None`` (the row is
    dropped); ``"backed"`` and ``"unmeasured"`` keep the reward.
    """
    if reward is None:
        return None, evidence
    if reward < DEFAULT_POSITIVE:
        return reward, evidence
    if evidence == CONTRADICTED:
        return None, evidence
    return reward, evidence


def audit(db_path: str, *, limit: int = 500) -> dict:
    """Classify recent run-carrying traces and summarize the result.

    Reads up to ``limit`` ``execution_traces`` rows that carry a non-empty
    ``run_id``, newest first (``created_at DESC``), and classifies each distinct
    run. Returns::

        {"checked": int, "backed": int, "contradicted": int,
         "unmeasured": int,
         "divergences": [{"run_id", "trace_id", "status",
                          "reviewer_verdict", "reason"}, ...]}

    Read-only.
    """
    report = {
        "checked": 0,
        "backed": 0,
        "contradicted": 0,
        "unmeasured": 0,
        "divergences": [],
    }
    con = sqlite3.connect(db_path, timeout=5.0)
    con.row_factory = sqlite3.Row
    try:
        try:
            rows = con.execute(
                "SELECT trace_id, run_id, status, reviewer_verdict "
                "FROM execution_traces "
                "WHERE run_id IS NOT NULL AND TRIM(run_id) <> '' "
                "ORDER BY created_at DESC LIMIT ?",
                (max(0, int(limit)),),
            ).fetchall()
        except sqlite3.OperationalError:
            return report
        for row in rows:
            report["checked"] += 1
            evidence = classify_run(con, row["run_id"])
            report[evidence] += 1
            if evidence == CONTRADICTED:
                report["divergences"].append(
                    {
                        "run_id": row["run_id"],
                        "trace_id": row["trace_id"],
                        "status": row["status"],
                        "reviewer_verdict": row["reviewer_verdict"],
                        "reason": CONTRADICTED_REASON,
                    }
                )
    finally:
        con.close()
    return report


def _enqueue_limit() -> int:
    raw = os.environ.get(
        "MO_REWARD_DIVERGENCE_ENQUEUE_LIMIT", str(DEFAULT_ENQUEUE_LIMIT)
    )
    try:
        return max(0, int(str(raw).strip()))
    except (TypeError, ValueError):
        return DEFAULT_ENQUEUE_LIMIT


def _divergence_row_exists(db_path: str, feature: str, phase: str) -> bool:
    """Whether a divergence row already exists for ``(feature, phase)``.

    Matches ``gate_id``, ``feature`` and ``phase`` in **any** status, so a
    divergence the operator already approved or rejected never comes back. A
    missing ``mo_inbox_gates`` table means the inbox has never been written
    here: there is no row. Read failures propagate; the caller falls back to
    the old enqueue-always behaviour for that entry.
    """
    con = sqlite3.connect(db_path, timeout=5.0)
    try:
        try:
            row = con.execute(
                "SELECT 1 FROM mo_inbox_gates WHERE gate_id = ? "
                "AND feature = ? AND COALESCE(phase, '') = ? LIMIT 1",
                (DIVERGENCE_GATE_ID, feature, phase),
            ).fetchone()
        except sqlite3.OperationalError:
            return False
        return row is not None
    finally:
        con.close()


def enqueue_divergences(db_path: str, divergences) -> int:
    """Surface contradicted-run divergences to the operator inbox.

    One ``mo_inbox_gates`` row per distinct ``(feature, phase)`` with
    ``gate_id='reward_evidence_divergence'``. The run id names the row
    (``feature``), the trace id rides in ``phase``, and the reason is kept in
    ``context_json``.

    Enqueueing is idempotent: an entry whose row already exists in **any**
    status — or whose ``(feature, phase)`` key already appeared earlier in this
    call — is skipped and neither counted nor charged against the per-call cap.
    If the existence check itself fails, the entry falls back to being
    enqueued, exactly as before the check existed.

    Malformed entries are skipped, never raised on. A per-entry enqueue failure
    is swallowed for the same reason: oversight is a side channel and must
    never break the learning write that produced the entries. Returns the
    number of rows actually accepted, capped at
    ``MO_REWARD_DIVERGENCE_ENQUEUE_LIMIT`` (default 50) per call.
    """
    if not divergences:
        return 0
    # Imported lazily so this module stays stdlib-only at import time; the
    # dependency is one-way (learning -> gates.oversight_inbox).
    from mini_ork.gates import oversight_inbox

    cap = _enqueue_limit()
    accepted = 0
    seen: set[tuple[str, str]] = set()
    for entry in divergences:
        if not isinstance(entry, dict):
            continue
        run_id = entry.get("run_id")
        if not isinstance(run_id, str) or not run_id.strip():
            continue
        trace_id = entry.get("trace_id")
        feature = f"reward/evidence divergence: {run_id}"
        phase = str(trace_id) if trace_id else ""
        key = (feature, phase)
        if key in seen:
            continue
        seen.add(key)
        try:
            if _divergence_row_exists(db_path, feature, phase):
                continue
        except Exception:
            # Fail open: oversight must never be lost to a flaky read. The
            # entry falls through to the pre-idempotent enqueue path.
            pass
        if accepted >= cap:
            break
        reason = entry.get("reason")
        if not isinstance(reason, str) or not reason.strip():
            reason = CONTRADICTED_REASON
        context = {
            "run_id": run_id,
            "trace_id": trace_id,
            "status": entry.get("status"),
            "reviewer_verdict": entry.get("reviewer_verdict"),
            "reason": reason,
        }
        try:
            oversight_inbox.enqueue(
                gate_id=DIVERGENCE_GATE_ID,
                feature=feature,
                phase=phase,
                context=context,
                db_path=db_path,
            )
        except Exception:
            continue
        accepted += 1
    return accepted


#: Smallest ``inbox_id`` per ``(feature, phase)`` group within one gate.
_DEDUPE_KEEPER_SQL = (
    "SELECT MIN(inbox_id) FROM mo_inbox_gates "
    "WHERE gate_id = ? GROUP BY feature, phase"
)

_DEDUPE_COUNT_SQL = (
    "SELECT COUNT(*) FROM mo_inbox_gates "
    "WHERE gate_id = ? AND status = 'pending' "
    f"AND inbox_id NOT IN ({_DEDUPE_KEEPER_SQL})"
)

_DEDUPE_DELETE_SQL = (
    "DELETE FROM mo_inbox_gates "
    "WHERE gate_id = ? AND status = 'pending' "
    f"AND inbox_id NOT IN ({_DEDUPE_KEEPER_SQL})"
)


def _dedupe_divergence_rows(db_path: str, *, dry_run: bool) -> int:
    try:
        con = sqlite3.connect(db_path, timeout=5.0)
    except sqlite3.OperationalError:
        # An unopenable path holds no rows to dedupe.
        return 0
    try:
        try:
            if dry_run:
                row = con.execute(
                    _DEDUPE_COUNT_SQL,
                    (DIVERGENCE_GATE_ID, DIVERGENCE_GATE_ID),
                ).fetchone()
                return int(row[0] or 0) if row else 0
            cur = con.execute(
                _DEDUPE_DELETE_SQL,
                (DIVERGENCE_GATE_ID, DIVERGENCE_GATE_ID),
            )
        except sqlite3.OperationalError:
            # No mo_inbox_gates table: nothing has ever been enqueued.
            return 0
        con.commit()
        return int(cur.rowcount or 0)
    finally:
        con.close()


def dedupe_divergence_rows(db_path: str) -> int:
    """Collapse duplicate divergence rows already written to the inbox.

    Within ``gate_id = DIVERGENCE_GATE_ID`` only, each ``(feature, phase)``
    group keeps the row with the smallest ``inbox_id``; every other row in the
    group whose ``status = 'pending'`` is deleted. Resolved rows
    (``approved``/``rejected``) are never deleted, and no other gate's rows are
    touched. Returns the number of rows deleted.
    """
    return _dedupe_divergence_rows(db_path, dry_run=False)


def main(argv=None) -> int:
    """Module CLI: ``dedupe [--db PATH] [--dry-run]``.

    ``--db`` defaults to ``MINI_ORK_DB``, then ``.mini-ork/state.db``. Prints
    the number of duplicate divergence rows deleted (or, with ``--dry-run``,
    that would be deleted, without deleting).
    """
    import argparse

    parser = argparse.ArgumentParser(
        prog="python -m mini_ork.learning.reward_audit",
        description="Reward/evidence audit utilities.",
    )
    sub = parser.add_subparsers(dest="command")
    dedupe_parser = sub.add_parser(
        "dedupe", help="delete duplicate reward/evidence divergence rows"
    )
    dedupe_parser.add_argument(
        "--db", default=None, help="state DB path (default: MINI_ORK_DB or "
        ".mini-ork/state.db)"
    )
    dedupe_parser.add_argument(
        "--dry-run",
        action="store_true",
        help="report how many rows would be deleted without deleting them",
    )
    args = parser.parse_args(argv)
    if args.command != "dedupe":
        parser.print_help()
        return 2
    db_path = args.db or os.environ.get("MINI_ORK_DB") or ".mini-ork/state.db"
    deleted = _dedupe_divergence_rows(db_path, dry_run=bool(args.dry_run))
    print(deleted)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

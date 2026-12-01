"""judge_validity — measure a judge lane against execution-grounded evidence.

The learning loop trusts an LLM reviewer's approve/reject as a reward, but a
reviewer is itself an instrument and can drift. This module compares each
reviewer *lane family* against what actually executed (``verifier_results``,
never the reviewer's own verdict), emits a per-lane agreement envelope, and is
consumed by :func:`mini_ork.gates.promotion_gate.promotion_evaluate` on the
promote branch.

Disciplines (mirroring the sibling guards):

  * **Unmeasured never blocks.** Missing history tables, rows without verifier
    evidence, or a lane below the overlap floor all resolve to ``admit=True``.
  * **Per lane, not global.** Wilson lower bounds are computed per lane family;
    a strong lane cannot mask a weak one.
  * **Execution side is independent.** A run "passed" only when *every*
    backing ``verifier_results`` row says ``verdict='pass'`` and none is
    operator-marked ``is_false_positive`` — one ``fail`` (or flagged pass)
    fails the run, and no pass elsewhere masks it. ``vacuous``/``indeterminate``
    rows neither pass nor fail. The judge's own verdict is the *other* half of
    the pair, never the ground truth.
  * **Tighten-only floor.** ``MO_JUDGE_VALIDITY_MIN`` may raise the 0.80 floor,
    never lower it.

Env knobs (read at call time, never cached at import):

  ``MO_JUDGE_VALIDITY``       ``shadow`` by default: the promotion consumer runs
                              and records envelopes but never quarantines.
                              ``"0"``/``"off"``/``"false"``/``"no"`` disable it
                              outright; ``"enforce"``/``"1"`` enables the
                              quarantine path; an unrecognised token resolves
                              to the ``shadow`` default (never ``enforce``).
                              The audit's *inputs* come from
                              the runtime (``execution_traces`` and
                              ``verifier_results`` are written whether or not
                              this runs); the knob only decides when the
                              measurement is reported. Defaulting it to
                              ``shadow`` is what makes that measurement part of
                              every promotion result instead of a number an
                              operator had to already know to ask for.
  ``MO_JUDGE_VALIDITY_ROWS``  usable judge/execution *pairs* in one audit
                              window. :func:`audit` defaults to 200; when the
                              knob is unset, :func:`promotion_check` instead
                              sweeps :data:`ADMISSION_WINDOWS` (200/400/2000)
                              and admits only when every window admits.
                              Setting it explicitly restricts promotion to
                              that single window. The audit filters
                              ``execution_traces`` in SQL and pages
                              newest-first until that many pairs are
                              collected, so unusable-but-newer rows cannot
                              starve the window.
  ``MO_JUDGE_VALIDITY_MIN``   agreement floor; values below 0.80 clamp up.

Public surface is stdlib-only at import time (json/math/os/sqlite3/tempfile/
time) so the promotion gate can import it without side effects.
"""

from __future__ import annotations

import json
import math
import os
import sqlite3
import tempfile
import time

DEFAULT_MIN_AGREEMENT = 0.80
DEFAULT_MIN_OVERLAP = 30
DEFAULT_ROWS = 200

#: Row windows a lane must clear to be admitted. A lane that clears 0.80 at
#: 400 rows but not at 200 (the 2026-11-30 re-audit's glm case) is not stable,
#: so :func:`promotion_check` admits only when every window agrees. The 400-row
#: result is the one reported (its keys are unchanged); the rest are folded
#: into ``windows`` and ``admit``.
ADMISSION_WINDOWS = (200, 400, 2000)

# Rows fetched per SQL page while scanning for usable pairs.
_SCAN_PAGE = 500
# Floor on the candidate-row scan bound: ``max(10 * limit, _MIN_SCAN)``.
_MIN_SCAN = 5000
# The ASCII whitespace ``str.strip()`` removes, as a SQLite trim() character set.
_SQL_WHITESPACE = "' ' || char(9) || char(10) || char(11) || char(12) || char(13)"

_APPROVE_TOKENS = frozenset(
    {"approve", "approved", "pass", "success", "ok"}
)
_REJECT_TOKENS = frozenset(
    {
        "reject",
        "rejected",
        "fail",
        "failed",
        "request_changes",
        "needs_revision",
        "escalate",
    }
)

# Mirrors ``mini_ork/learning/writeback.py:_lane_family`` (copied here rather
# than importing a private helper). The kickoff adds ``deepseek`` and ``codex``
# to the family vocabulary.
_FAMILY_TOKENS = ("opus", "glm", "minimax", "deepseek", "kimi", "codex")

# ── env knobs ────────────────────────────────────────────────────────────────


def mode() -> str:
    """``"off" | "shadow" | "enforce"`` from ``MO_JUDGE_VALIDITY``.

    ``shadow`` is the **default** (unset): the audit runs and records envelopes
    on every promotion, but never quarantines — it measures before anyone
    enforces. An ``off`` default does not withhold the underlying rows (the
    runtime writes them regardless), it withholds the *report*, so a lane with
    enough history to be measured still shows up as nothing until someone
    decides to ask. ``enforce`` (``"1"``, ``"true"``, ``"enforce"``, …) keeps
    today's quarantine path. ``off`` covers
    ``""``/``"0"``/``"false"``/``"no"``/``"off"``.

    Delegates to :func:`mini_ork.verify.knobs.mode` with ``empty="off"``, so an
    unset knob is ``shadow``, an empty string is ``off``, and an unrecognised
    token falls back to the ``shadow`` default (never ``enforce``) with a
    one-time warning instead of being silently applied as a downgrade.
    """
    from mini_ork.verify import knobs  # noqa: PLC0415 — keep import-time stdlib-only

    return knobs.mode(
        "MO_JUDGE_VALIDITY", os.environ.get("MO_JUDGE_VALIDITY"), "shadow", empty="off"
    )


def enabled() -> bool:
    """True when ``MO_JUDGE_VALIDITY`` asks the promotion consumer to run.

    True by default (``shadow``). ``MO_JUDGE_VALIDITY=0`` (or ``off``/``false``/
    ``no``/empty) restores the pre-guard behaviour: no audit, no envelopes, and
    a promotion result dict byte-identical to the shape before the guard.
    """
    return mode() != "off"


def rows_limit() -> int:
    """Usable judge/execution pairs to audit (``MO_JUDGE_VALIDITY_ROWS``).

    Default 200. ``limit`` counts *pairs* the audit could actually measure, not
    raw ``execution_traces`` rows: the audit filters unusable verdicts in SQL
    and pages newest-first, so a burst of non-reviewer traces cannot starve the
    window and report "no history" while older usable pairs exist.
    """
    raw = os.environ.get("MO_JUDGE_VALIDITY_ROWS")
    try:
        value = int(raw) if raw is not None and str(raw).strip() else DEFAULT_ROWS
    except (TypeError, ValueError):
        return DEFAULT_ROWS
    return value if value > 0 else DEFAULT_ROWS


def min_agreement() -> float:
    """The agreement floor; ``MO_JUDGE_VALIDITY_MIN`` is tighten-only.

    A value below ``DEFAULT_MIN_AGREEMENT`` is clamped *up* to the default: a
    safety floor is not a setting, so configuration can never loosen it.
    """
    raw = os.environ.get("MO_JUDGE_VALIDITY_MIN")
    if raw is None:
        return DEFAULT_MIN_AGREEMENT
    try:
        value = float(raw)
    except (TypeError, ValueError):
        return DEFAULT_MIN_AGREEMENT
    if math.isnan(value):
        return DEFAULT_MIN_AGREEMENT
    return max(DEFAULT_MIN_AGREEMENT, value)


# ── statistics ───────────────────────────────────────────────────────────────


def wilson_lower(successes: int, n: int, z: float = 1.96) -> float:
    """Wilson score interval lower bound for a binomial proportion.

    ``n == 0`` and ``successes == 0`` both return ``0.0``. The lower bound is
    the admission statistic: it shrinks toward 0 as the sample gets small, so a
    handful of lucky agreements can never clear a high floor.
    """
    if n <= 0:
        return 0.0
    successes = max(0, min(int(successes), int(n)))
    if successes == 0:
        return 0.0
    p = successes / n
    denom = 1.0 + (z * z) / n
    center = p + (z * z) / (2.0 * n)
    margin = z * math.sqrt((p * (1.0 - p) / n) + (z * z) / (4.0 * n * n))
    lower = (center - margin) / denom
    return max(0.0, min(1.0, lower))


def agreement(
    rows: list[tuple[bool, bool]],
    *,
    min_overlap: int = DEFAULT_MIN_OVERLAP,
) -> dict:
    """Agreement envelope for ``(judge_approve, execution_pass)`` pairs.

    Below ``min_overlap`` the lane is *unmeasured*: ``accuracy`` and friends are
    ``None`` and ``admit`` is ``True``. Measured lanes admit when the Wilson
    lower bound clears the (tighten-only) agreement floor.
    """
    n = len(rows)
    if n < min_overlap:
        return {
            "measured": False,
            "n": n,
            "accuracy": None,
            "false_approve": None,
            "false_reject": None,
            "accuracy_lower": None,
            "min_overlap": min_overlap,
            "admit": True,
            "reason": f"insufficient overlap (n={n})",
        }

    agree = sum(1 for judge_approve, execution_pass in rows
                if judge_approve == execution_pass)
    false_approve = sum(
        1 for judge_approve, execution_pass in rows
        if judge_approve and not execution_pass
    )
    false_reject = sum(
        1 for judge_approve, execution_pass in rows
        if not judge_approve and execution_pass
    )
    accuracy = agree / n
    lower = wilson_lower(agree, n)
    floor = min_agreement()
    admit = lower >= floor
    if admit:
        reason = (
            f"accuracy_lower={lower:.3f} >= min_agreement={floor:.2f} (n={n})"
        )
    else:
        reason = (
            f"accuracy_lower={lower:.3f} < min_agreement={floor:.2f} "
            f"(accuracy={accuracy:.3f}, n={n})"
        )
    return {
        "measured": True,
        "n": n,
        "accuracy": accuracy,
        "false_approve": false_approve / n,
        "false_reject": false_reject / n,
        "accuracy_lower": lower,
        "min_overlap": min_overlap,
        "admit": admit,
        "reason": reason,
    }


# ── audit ────────────────────────────────────────────────────────────────────


def _lane_family(agent_version_id: object) -> str:
    """Family token for a lane, mirroring writeback's helper.

    No token (or no agent version) lands in ``"_unknown"`` so those rows are
    still measured as a lane rather than silently dropped.
    """
    if not agent_version_id:
        return "_unknown"
    av = str(agent_version_id).lower()
    for token in _FAMILY_TOKENS:
        if token in av:
            return token
    return "_unknown"


def _judge_side(verdict: object) -> bool | None:
    """Map ``reviewer_verdict`` to approve (True) / reject (False) / skip."""
    if verdict is None:
        return None
    token = str(verdict).strip().lower()
    if token in _APPROVE_TOKENS:
        return True
    if token in _REJECT_TOKENS:
        return False
    return None


def _execution_side(con: sqlite3.Connection, run_id: object) -> bool | None:
    """Ground truth for a run: the reading of its *evidence* rows.

    Rows that measured nothing are dropped instead of counting as a failure:
    ``vacuous`` (the verifier examined nothing) and ``indeterminate`` (a
    toolchain abstention) carry no evidence either way, and a ``pass`` from a
    non-backing verifier (a hazard scanner's "found nothing") is not evidence
    the change works. That set is read at call time from
    :func:`mini_ork.learning.reward_audit._non_backing_verifiers`, so an
    operator's ``MO_REWARD_NON_BACKING_VERIFIERS`` override applies here too.
    A pre-cutoff ``pass`` from a vacuous-capable verifier is dropped in SQL by
    :func:`mini_ork.learning.reward_audit.pre_vacuous_pass_sql` — the one
    shared predicate for rows recorded before a vacuous envelope was recorded
    as ``vacuous``.

    Of the rows that remain: any ``fail`` row, or any ``pass`` with
    ``is_false_positive=1`` (an operator-rejected pass), makes the run fail
    (``False``) — one failing backing verifier is enough, no pass elsewhere
    can mask it. Otherwise at least one backing ``pass`` makes the run pass
    (``True``). No rows at all, or no *evidence* rows, means the run is
    unmeasured (``None``), and the audit skips it rather than scoring the
    reviewer against a failure that never happened.
    """
    # Lazy import at call time: reward_audit lives in the learning layer this
    # module must not pull in at import, and the env override selects the set,
    # so the answer can change between runs.
    from mini_ork.learning.reward_audit import (
        _non_backing_verifiers,
        pre_vacuous_pass_sql,
    )

    try:
        rows = con.execute(
            "SELECT verdict, is_false_positive, verifier_name FROM verifier_results "
            f"WHERE run_id = ? AND {pre_vacuous_pass_sql()}",
            (run_id,),
        ).fetchall()
    except sqlite3.OperationalError:
        # A minimal or legacy table without ``verifier_name`` or ``created_at``:
        # read it the way the audit did before the non-backing filter existed —
        # no row is then treated as a hazard scanner's pass or a pre-vacuous one.
        rows = con.execute(
            "SELECT verdict, is_false_positive, NULL FROM verifier_results "
            "WHERE run_id = ?",
            (run_id,),
        ).fetchall()
    if not rows:
        return None

    non_backing = _non_backing_verifiers()
    failed = False
    backing_pass = False
    for verdict, is_false_positive, verifier_name in rows:
        token = str(verdict or "").strip().lower()
        if token in ("vacuous", "indeterminate"):
            continue
        if token != "pass":
            # Any failing verifier fails the run; a pass elsewhere cannot
            # mask it (the pre-2026-11-30 rule stopped at the first pass).
            failed = True
            continue
        try:
            flagged = int(is_false_positive or 0)
        except (TypeError, ValueError):
            flagged = 0
        if flagged:
            # An operator rejected this pass — for a hazard scanner that means
            # it missed a real hazard. That is ground truth against the run
            # whichever verifier wrote it (reward_audit reads it the same way).
            failed = True
            continue
        if str(verifier_name) in non_backing:
            continue
        backing_pass = True
    if failed:
        return False
    return True if backing_pass else None


def _usable_verdict_sql() -> tuple[str, tuple[str, ...]]:
    """SQL predicate + params mirroring :func:`_judge_side` normalization.

    The prefilter is deliberately the same token set and the same
    lower-and-trim normalization as the Python stage, so it can only
    *narrow* the scan, never decide a pair on its own: every candidate it
    returns is re-checked by :func:`_judge_side`, and if the two ever drift the
    difference shows up in ``skipped_no_verdict`` instead of vanishing.

    SQLite's one-argument ``trim()`` strips spaces only, while ``str.strip()``
    also strips tabs and line breaks, so a verdict stored as ``"approve\\n"``
    would pass Python and never reach it. The SQL side therefore trims the same
    ASCII whitespace set explicitly.
    """
    tokens = tuple(sorted(_APPROVE_TOKENS | _REJECT_TOKENS))
    placeholders = ", ".join("?" for _ in tokens)
    predicate = (
        "reviewer_verdict IS NOT NULL "
        f"AND lower(trim(reviewer_verdict, {_SQL_WHITESPACE})) IN ({placeholders}) "
        f"AND run_id IS NOT NULL AND trim(run_id, {_SQL_WHITESPACE}) != ''"
    )
    return predicate, tokens


def _no_history(
    *,
    scanned: int = 0,
    skipped_no_verdict: int = 0,
    skipped_no_evidence: int = 0,
) -> dict:
    """Result for "no measured lane", carrying the scan counters.

    The counters are what distinguish an empty history from a *starved
    window* — a scan that read candidates and found none usable. A starved
    window passes the real counts here so it is visible instead of looking
    like a fresh DB.
    """
    return {
        "rows": 0,
        "lanes": {},
        "admit": True,
        "reason": "no history",
        "scanned": scanned,
        "skipped_no_verdict": skipped_no_verdict,
        "skipped_no_evidence": skipped_no_evidence,
    }


def audit(db_path: str, *, limit: int = DEFAULT_ROWS) -> dict:
    """Audit stored history, one agreement envelope per judge lane family.

    Judge rows come from ``execution_traces.reviewer_verdict``; the execution
    side comes from ``verifier_results`` for the same ``run_id``. Unknown
    verdicts and runs with no verifier rows are skipped, never guessed.

    ``limit`` counts usable *pairs*, not raw rows. Cheap verdict filtering is
    pushed into SQL and the filtered rows are paged newest-first
    (``created_at DESC, rowid DESC``) until ``limit`` pairs are collected, the
    table is exhausted, or ``max(10 * limit, 5000)`` candidate rows have been
    read — so a wall of non-reviewer traces cannot starve the window, and a
    huge table cannot make a promotion slow. The result reports ``scanned``
    (candidates actually read), ``skipped_no_verdict`` (candidates the Python
    stage dropped — the SQL/Python drift alarm) and ``skipped_no_evidence``
    (candidates whose run has no ``verifier_results``). The audit never writes.

    Each ``(lane, run_id)`` contributes at most one pair — the reviewer verdict
    recorded last for that run on that lane — so a run with several revise
    rounds is not counted several times. The overlap count, agreement and
    Wilson bound are computed over the deduplicated pairs; ``rows`` stays the
    raw usable-pair count the window collected, and each lane reports the raw
    trace count it was deduplicated from as ``pairs_deduped_from``.
    """
    try:
        limit = int(limit)
    except (TypeError, ValueError):
        limit = DEFAULT_ROWS
    if limit <= 0:
        return _no_history()

    con = sqlite3.connect(db_path)
    try:
        present = {
            row[0]
            for row in con.execute(
                "SELECT name FROM sqlite_master WHERE type='table' "
                "AND name IN ('execution_traces', 'verifier_results')"
            )
        }
        if not {"execution_traces", "verifier_results"} <= present:
            return _no_history()

        predicate, tokens = _usable_verdict_sql()
        # Keyset pagination on (created_at, rowid): each page resumes strictly
        # after the last row read, so a trace inserted or pruned between pages
        # cannot shift the window and skip or repeat a row the way OFFSET does.
        # ifnull(created_at, -1) keeps NULL timestamps last in DESC order (as
        # plain ORDER BY does) while staying comparable in the cursor.
        select_sql = (
            "SELECT run_id, reviewer_verdict, agent_version_id, "
            "ifnull(created_at, -1), rowid "
            "FROM execution_traces "
            f"WHERE {predicate} "
            "{cursor}"
            "ORDER BY ifnull(created_at, -1) DESC, rowid DESC "
            "LIMIT ?"
        )
        first_page = select_sql.format(cursor="")
        next_page = select_sql.format(
            cursor="AND (ifnull(created_at, -1) < ? "
                   "OR (ifnull(created_at, -1) = ? AND rowid < ?)) "
        )
        max_scan = max(10 * limit, _MIN_SCAN)

        # lane -> run_id -> pair. One pair per (lane, run_id): the scan is
        # newest-first, so the first verdict seen for a run is the last one
        # recorded for it; later (older) traces for the same run are folded in
        # as duplicate evidence and only counted in ``pairs_deduped_from``.
        by_lane: dict[str, dict[object, tuple[bool, bool]]] = {}
        raw_pairs: dict[str, int] = {}
        rows = 0
        scanned = 0
        skipped_no_verdict = 0
        skipped_no_evidence = 0
        # Several revise-round traces share a run_id; the execution side is a
        # property of the run, not the trace, so resolve it once per run.
        execution_cache: dict[object, bool | None] = {}
        cursor: tuple | None = None
        exhausted = False
        while scanned < max_scan and rows < limit and not exhausted:
            fetch = min(_SCAN_PAGE, max_scan - scanned)
            if cursor is None:
                page = con.execute(first_page, (*tokens, fetch)).fetchall()
            else:
                last_created, last_rowid = cursor
                page = con.execute(
                    next_page,
                    (*tokens, last_created, last_created, last_rowid, fetch),
                ).fetchall()
            if not page:
                break
            cursor = (page[-1][3], page[-1][4])
            if len(page) < fetch:
                exhausted = True  # no filtered rows beyond this page
            for run_id, verdict, agent_version_id, *_cursor_cols in page:
                scanned += 1
                judge_approve = _judge_side(verdict)
                if judge_approve is None:
                    skipped_no_verdict += 1  # SQL/Python drift alarm
                    continue
                if run_id in execution_cache:
                    execution_pass = execution_cache[run_id]
                else:
                    execution_pass = _execution_side(con, run_id)
                    execution_cache[run_id] = execution_pass
                if execution_pass is None:
                    skipped_no_evidence += 1
                    continue
                lane_name = _lane_family(agent_version_id)
                bucket = by_lane.setdefault(lane_name, {})
                raw_pairs[lane_name] = raw_pairs.get(lane_name, 0) + 1
                # Newest-first scan: ``setdefault`` keeps the last recorded
                # verdict for this (lane, run_id) and drops older revise-round
                # traces for the same run.
                bucket.setdefault(run_id, (judge_approve, execution_pass))
                rows += 1
                if rows >= limit:
                    break
    finally:
        con.close()

    if not by_lane:
        return _no_history(
            scanned=scanned,
            skipped_no_verdict=skipped_no_verdict,
            skipped_no_evidence=skipped_no_evidence,
        )

    lanes: dict[str, dict] = {}
    for lane_name in sorted(by_lane):
        pairs = list(by_lane[lane_name].values())
        envelope = agreement(pairs)
        envelope["pairs_deduped_from"] = raw_pairs[lane_name]
        if not envelope["measured"]:
            # The lane stays UNMEASURED for admission (measured=False,
            # accuracy_lower=None, admit=True) — but the raw observed rates are
            # still reported, so an operator can see *why* a lane has not
            # accumulated evidence. No envelope is written for an unmeasured
            # lane (write_envelopes filters on "measured").
            n = len(pairs)
            agree = sum(1 for judge_approve, execution_pass in pairs
                        if judge_approve == execution_pass)
            envelope["accuracy"] = agree / n if n else None
            envelope["false_approve"] = (
                sum(1 for judge_approve, execution_pass in pairs
                    if judge_approve and not execution_pass) / n
                if n else None
            )
            envelope["false_reject"] = (
                sum(1 for judge_approve, execution_pass in pairs
                    if not judge_approve and execution_pass) / n
                if n else None
            )
        lanes[lane_name] = envelope
    failing = [
        lane for lane in sorted(lanes)
        if lanes[lane]["measured"] and not lanes[lane]["admit"]
    ]
    floor = min_agreement()
    if failing:
        first = failing[0]
        lane = lanes[first]
        admit = False
        reason = (
            f"lane {first}: accuracy_lower={lane['accuracy_lower']:.3f} < "
            f"min_agreement={floor:.2f} "
            f"(accuracy={lane['accuracy']:.3f}, n={lane['n']})"
        )
    else:
        admit = True
        measured = [lane for lane in sorted(lanes) if lanes[lane]["measured"]]
        if measured:
            reason = (
                f"all {len(measured)} measured lane(s) meet "
                f"min_agreement={floor:.2f}"
            )
        else:
            reason = "no measured lanes (insufficient overlap)"

    return {
        "rows": rows,
        "lanes": lanes,
        "admit": admit,
        "reason": reason,
        "audited_at": int(time.time()),
        "scanned": scanned,
        "skipped_no_verdict": skipped_no_verdict,
        "skipped_no_evidence": skipped_no_evidence,
    }


# ── envelopes ────────────────────────────────────────────────────────────────


def write_envelopes(db_path: str, result: dict) -> list[str]:
    """Write one ``<lane>.json`` sidecar per measured lane, atomically.

    Unmeasured lanes never get an envelope: a sidecar is evidence, and a fake
    or partial one would be trusted by later readers. Returns the written
    paths (empty when nothing was measured).
    """
    lanes = result.get("lanes") or {}
    measured = {
        name: envelope
        for name, envelope in lanes.items()
        if envelope.get("measured")
    }
    if not measured:
        return []

    out_dir = os.path.join(
        os.path.dirname(os.path.abspath(db_path)), "judge-validity"
    )
    os.makedirs(out_dir, exist_ok=True)
    audited_at = result.get("audited_at")
    if not isinstance(audited_at, int):
        audited_at = int(time.time())

    paths: list[str] = []
    for name in sorted(measured):
        payload = {"lane": name}
        payload.update(measured[name])
        payload["audited_at"] = audited_at
        final_path = os.path.join(out_dir, f"{name}.json")
        fd, tmp_path = tempfile.mkstemp(
            prefix=f".{name}.", suffix=".json", dir=out_dir
        )
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                json.dump(payload, fh, sort_keys=True)
                fh.flush()
                os.fsync(fh.fileno())
            os.replace(tmp_path, final_path)
        except BaseException:
            try:
                os.unlink(tmp_path)
            except OSError:
                pass
            raise
        paths.append(final_path)
    return paths


# ── promotion consumer ───────────────────────────────────────────────────────


def _rows_knob_is_explicit() -> bool:
    """True when ``MO_JUDGE_VALIDITY_ROWS`` names a window on purpose.

    An explicitly set knob means the operator chose one window; the audit then
    runs only at that size and no cross-window folding happens. Unset (or an
    empty value, which :func:`rows_limit` also treats as unset) selects the
    :data:`ADMISSION_WINDOWS` sweep.
    """
    raw = os.environ.get("MO_JUDGE_VALIDITY_ROWS")
    return raw is not None and str(raw).strip() != ""


def promotion_check(db_path: str) -> dict | None:
    """Run the audit for the promotion gate across the admission windows.

    Returns ``None`` when the guard is off or no window measured a lane;
    otherwise returns the 400-row audit dict (its keys are unchanged) with
    ``windows`` and a top-level ``admit`` that is the AND over every window in
    :data:`ADMISSION_WINDOWS`. Each lane gains ``admit_all_windows``: it is
    admitted only if it is **measured** in every window *and* admitted there —
    fewer than ``min_overlap`` pairs is not evidence, so a lane that clears the
    floor at 400 rows but has too few pairs at 200 is not stably admitted. A
    lane measured in no window is non-blocking. Any lane measured somewhere
    but not admitted in every window folds the top-level ``admit`` to False
    and is named (with its per-window state) in ``reason``.

    When ``MO_JUDGE_VALIDITY_ROWS`` is set explicitly the operator chose one
    window: run only that one and record ``"windows": {"<n>": <admit>}``. This
    is the production producer — the audit runs here, not only in tests.
    """
    if not enabled():
        return None

    explicit = _rows_knob_is_explicit()
    windows = (rows_limit(),) if explicit else ADMISSION_WINDOWS
    by_window = {window: audit(db_path, limit=window) for window in windows}

    if not any(
        lane.get("measured")
        for result in by_window.values()
        for lane in result.get("lanes", {}).values()
    ):
        return None

    # Report the 400-row window (the documented default), or the sole explicit
    # window when the operator chose one.
    base_window = 400 if 400 in by_window else windows[0]
    result = by_window[base_window]
    window_admits = {
        str(window): bool(by_window[window].get("admit")) for window in windows
    }
    result["windows"] = window_admits

    # A lane is admitted in a window only if it is *measured* there (fewer
    # than ``min_overlap`` pairs is not evidence) and admitted there. A lane
    # measured in no window is non-blocking; a lane measured somewhere but not
    # admitted in every window folds the top-level admit to False.
    measured_anywhere: set[str] = set()
    for window in windows:
        for lane_name, envelope in by_window[window].get("lanes", {}).items():
            if envelope.get("measured"):
                measured_anywhere.add(lane_name)

    failing_lanes: list[str] = []
    for lane_name in sorted(measured_anywhere):
        admitted_everywhere = True
        for window in windows:
            envelope = by_window[window].get("lanes", {}).get(lane_name, {})
            if not envelope.get("measured") or not envelope.get("admit"):
                admitted_everywhere = False
                break
        if lane_name in result.get("lanes", {}):
            result["lanes"][lane_name]["admit_all_windows"] = admitted_everywhere
        if not admitted_everywhere:
            failing_lanes.append(lane_name)
    # Lanes the base window reports but no window measured stay non-blocking.
    for envelope in result.get("lanes", {}).values():
        envelope.setdefault("admit_all_windows", True)

    result["admit"] = all(window_admits.values()) and not failing_lanes

    if not result["admit"]:
        # Replace the base window's "all measured lanes meet the floor" text:
        # when a different window (or a lane unmeasured there) is what folded
        # the decision, the reason must name it.
        segments: list[str] = []
        failing_windows = [
            window for window in windows if not window_admits[str(window)]
        ]
        if failing_windows:
            segments.append(
                "window(s) "
                + ", ".join(str(window) for window in failing_windows)
                + " below threshold"
            )
        for lane_name in failing_lanes:
            marks = []
            for window in windows:
                envelope = by_window[window].get("lanes", {}).get(lane_name, {})
                if not envelope.get("measured"):
                    marks.append(f"{window}=unmeasured")
                elif not envelope.get("admit"):
                    marks.append(f"{window}=fail")
                else:
                    marks.append(f"{window}=ok")
            segments.append(f"lane {lane_name} [{', '.join(marks)}]")
        if segments:
            result["reason"] = "; ".join(segments)
    return result

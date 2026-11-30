"""Where each verification instrument leaves a trace on disk or in ``state.db``.

Companion to :mod:`mini_ork.verify.instrument_registry`. The registry records
where an instrument is *wired*; this module records where it *writes*, so
``mini-ork instruments status`` can tell a default-on instrument that fires from
one that has never fired. Report-only: nothing here changes a verdict or a gate.

Every probe below cites the ``file:function`` that writes its artifact. An
instrument with no grounded production writer is recorded in
:data:`UNTRACEABLE` with the reason; it is never given a guessed path.

The module is stdlib-only at import time. ``mini_ork.*`` imports are
function-local so the probe table can be inspected without pulling in the
runtime.

Read-only contract: every DB probe goes through
:func:`mini_ork.sqlite_read.connect_readonly` (a ``mode=ro`` URI with a
WAL-safe ``PRAGMA query_only`` fallback) and no probe writes a file.
"""
from __future__ import annotations

import json
import sqlite3
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

from mini_ork.verify import instrument_registry as _registry

#: At most this many newest run dirs are scanned for a ``RunFile`` probe.
#: "Newest" is :func:`_probe_key` descending, with the name as a tiebreak: run
#: ids are not uniformly timestamp-prefixed (``run-<epoch>-<pid>``,
#: ``vr-<slug>-<date>``, ``self-improve-iter-…``, ``hk-<uuid>``, …), so sorting
#: by name would drop a fresh run behind an alphabetically-later old one.
MAX_RUN_DIRS = 500

#: Files whose mtime falls within this much of ``since_epoch`` still count, so
#: a fixture that sets both to the same ``time.time()`` is not a boundary miss.
_EPSILON_S = 1e-6


@dataclass(frozen=True)
class HomeFile:
    """Files under ``<MINI_ORK_HOME>`` matching ``glob``; one trace per file."""

    glob: str


@dataclass(frozen=True)
class RunFile:
    """``<MINI_ORK_HOME>/runs/*/<name>``; dated by mtime.

    With ``key``, only a file whose top-level JSON object carries that key
    counts (an unparseable or non-object file never carries it). ``match``
    holds ``(field, value)`` pairs that must equal the JSON's top-level values,
    so a record the producer wrote but did not actually run does not count.
    """

    name: str
    key: str | None = None
    match: tuple[tuple[str, object], ...] = ()


@dataclass(frozen=True)
class DbRows:
    """A read-only query returning ``(count, newest_epoch_or_iso)``.

    ``sql`` is bound with ``params`` followed by ``since_epoch`` as the final
    positional parameter, so each query owns its own window filter.

    ``exclude_pre_vacuous`` appends
    :func:`mini_ork.learning.reward_audit.pre_vacuous_pass_sql` to the WHERE
    clause — the one shared predicate for rows a verifier recorded as ``pass``
    before a vacuous envelope was recorded as ``vacuous``. The import is
    resolved at query time so this module stays stdlib-only at import.
    """

    sql: str
    params: tuple = ()
    exclude_pre_vacuous: bool = False


#: Where each registry instrument leaves a trace, keyed by its registry key.
#:
#: The keys here must match :data:`mini_ork.verify.instrument_registry.INSTRUMENTS`
#: exactly; ``tests/unit/test_instrument_traces_py.py`` enforces that every
#: registry key is either here or in :data:`UNTRACEABLE`.
TRACES: dict[str, tuple[HomeFile | RunFile | DbRows, ...]] = {
    # ① Metamorphic relations / ② differential check — the code-fix test
    # verifier records both shadow terms here:
    # recipes/code-fix/verifiers/test.py::_record_certify → CERTIFY_REPORT.
    # That writer also writes a `skipped`/`error` record when neither term
    # ran, so only `status: "ran"` is a firing (garden.py::
    # _check_shadow_certify makes the same distinction).
    "①": (RunFile("certify_terms.json", match=(("status", "ran"),)),),
    "②": (RunFile("certify_terms.json", match=(("status", "ran"),)),),
    # ③ Mutation-based suite adequacy — the code-fix test verifier's envelope:
    # recipes/code-fix/verifiers/test.py::emit writes payload["suite_adequacy"].
    "③": (RunFile("verifier_test.json", key="suite_adequacy"),),
    # ④ Non-nested level vector — mini_ork/verify/levels.py::write_summary,
    # called from mini_ork/cli/publisher.py::publisher_node (and execute.py).
    "④": (RunFile("summary.md"),),
    # ⑤ Gate hackability audit — mini_ork/gates/hackability.py::write_record
    # writes records_dir(db)/<gate_id>.json. With the default DB
    # ($MINI_ORK_HOME/state.db) that directory is under the home; the probe is
    # home-relative for that reason (and the state is n/a, so a non-default
    # MINI_ORK_DB cannot turn this row into a false "dormant").
    "⑤": (HomeFile("gate-hackability/*.json"),),
    # ⑦ Oracle integrity — mini_ork/gates/oracle_integrity.py::write_latest
    # writes records_dir(db)/latest.json, produced by
    # `mini-ork instruments oracle-integrity` (see mini_ork/cli/instruments.py).
    "⑦": (HomeFile("oracle-integrity/*.json"),),
    # ⑧ Judge validity — mini_ork/gates/judge_validity.py::write_envelopes
    # writes dirname(db)/judge-validity/<lane>.json.
    "⑧": (HomeFile("judge-validity/*.json"),),
    # ⑨ Reward↔evidence pairing — mini_ork/learning/reward_audit.py::
    # enqueue_divergences (called by write_grpo_advantages) writes one
    # mo_inbox_gates row per contradiction, gate_id = DIVERGENCE_GATE_ID.
    "⑨": (
        DbRows(
            "SELECT COUNT(*), MAX(enqueued_at) FROM mo_inbox_gates "
            "WHERE gate_id = ? AND enqueued_at >= ?",
            ("reward_evidence_divergence",),
        ),
    ),
    # ⑩ Verifier mutation — mini_ork/gates/verifier_mutation.py::write_score
    # writes <MINI_ORK_HOME>/verifier-mutation/<id>.json (sidecar_path).
    "⑩": (HomeFile("verifier-mutation/*.json"),),
    # ⑮ Certify terms in code-fix — recipes/code-fix/verifiers/test.py::emit
    # carries payload["certify"], the same record written to certify_terms.json.
    "⑮": (RunFile("verifier_test.json", key="certify"),),
    # ⑯ Suite strengthening — recipes/code-fix/verifiers/test.py::emit carries
    # payload["suite_strengthening"].
    "⑯": (RunFile("verifier_test.json", key="suite_strengthening"),),
    # sec:* — each code-fix verifier node records one verifier_results row.
    # verifier_name is the verifier_ref basename (execute_handlers.py::
    # _verifier_result_name), not the node id or the registry key. A vacuous
    # row examined nothing, and an indeterminate row records that the
    # verifier's toolchain could not run (execute_handlers.py::
    # _record_verifier_result); neither is a firing. ``exclude_pre_vacuous``
    # drops the rows recorded before the vacuous recorder fix: a ``pass`` from
    # a vacuous-capable verifier that actually judged nothing.
    "sec:G06-T05": (
        DbRows(
            "SELECT COUNT(*), MAX(created_at) FROM verifier_results "
            "WHERE verifier_name = ? AND verdict NOT IN ('vacuous', 'indeterminate') "
            "AND created_at >= ?",
            ("security",),
            exclude_pre_vacuous=True,
        ),
    ),
    "sec:G01-T03": (
        DbRows(
            "SELECT COUNT(*), MAX(created_at) FROM verifier_results "
            "WHERE verifier_name = ? AND verdict NOT IN ('vacuous', 'indeterminate') "
            "AND created_at >= ?",
            ("dep_guard",),
            exclude_pre_vacuous=True,
        ),
    ),
    "sec:G07-T01": (
        DbRows(
            "SELECT COUNT(*), MAX(created_at) FROM verifier_results "
            "WHERE verifier_name = ? AND verdict NOT IN ('vacuous', 'indeterminate') "
            "AND created_at >= ?",
            ("security_oracle",),
            exclude_pre_vacuous=True,
        ),
    ),
    "sec:G07-T03": (
        DbRows(
            "SELECT COUNT(*), MAX(created_at) FROM verifier_results "
            "WHERE verifier_name = ? AND verdict NOT IN ('vacuous', 'indeterminate') "
            "AND created_at >= ?",
            ("deception",),
            exclude_pre_vacuous=True,
        ),
    ),
    "sec:G05-T02": (
        DbRows(
            "SELECT COUNT(*), MAX(created_at) FROM verifier_results "
            "WHERE verifier_name = ? AND verdict NOT IN ('vacuous', 'indeterminate') "
            "AND created_at >= ?",
            ("hypothesis",),
            exclude_pre_vacuous=True,
        ),
    ),
}

#: Registry keys whose trace cannot be grounded in a writer, with the reason.
UNTRACEABLE: dict[str, str] = {
    "⑥": "reached only when a recipe's observable declares an equivalence "
         "operator; no shipped recipe opts in and no production artifact "
         "records a comparison.",
    "⑪": "removed by 669c181c with no writer; no run can produce a trace.",
    "⑫": "reached only through mini-ork certify, which consumes the "
         "discrimination score in-process and writes no per-instrument "
         "artifact.",
    "⑬": "reached only when an observable declares a recompute block; no "
         "shipped recipe does, and no artifact is written.",
    "⑭": "certify writes no per-instrument artifact; in code-fix it runs "
         "only with a kickoff-supplied independent check and is recorded "
         "inside certify_terms.json's hidden_checks slot, which no probe reads "
         "yet.",
    "sec:G07-T02": "state `orphan`: no production importer, so no run reaches "
                   "it and nothing writes a trace.",
    "sec:G02-T10": "state `orphan`: no production importer, so no run reaches "
                   "it and nothing writes a trace.",
    "orphan:krippendorff-alpha": "state `orphan`: no production importer, so "
                                 "no run reaches it and nothing writes a trace.",
    "orphan:citation-verifier-mechanical": "state `orphan`: no production "
                                           "importer, so no run reaches it and "
                                           "nothing writes a trace.",
    "orphan:honest-ci": "state `orphan`: no production importer, so no run "
                        "reaches it and nothing writes a trace.",
    "orphan:committee-vote": "state `orphan`: no production importer, so no "
                             "run reaches it and nothing writes a trace.",
    "orphan:reward": "state `orphan`: no production importer, so no run "
                     "reaches it and nothing writes a trace.",
}

# A ``host-uncalled`` registry row records a host FUNCTION (a remnant whose
# guards now run elsewhere), not an instrument; it writes no artifact of its
# own. Derived from the registry so no host function is named here — naming it
# would count as a production reference in the wiring checker.
for _inst in _registry.INSTRUMENTS:
    if _inst.state == "host-uncalled":
        UNTRACEABLE.setdefault(
            _inst.key,
            "a host function, not an instrument: its guards run at their "
            "production caller and are traced under those instruments' keys.",
        )

#: States that are reported but never judged for dormancy.
NA_STATES = frozenset({
    "opt-in", "certify-only", "manual-cli", "host-uncalled", "orphan", "removed",
})

#: States whose zero-trace instruments are called dormant.
JUDGED_STATES = frozenset({"live", "shadow", "starved"})


def assessment(key: str, state: str, traces: int) -> str:
    """One of ``firing``, ``dormant``, ``n/a`` or ``untraceable``.

    ``n/a`` outranks ``untraceable``: an opt-in or host-uncalled instrument is
    reported, never judged, even when no writer can be grounded for it.
    """
    if state in NA_STATES or state not in JUDGED_STATES:
        return "n/a"
    if key in UNTRACEABLE:
        return "untraceable"
    if traces > 0:
        return "firing"
    return "dormant"


def _to_epoch(value) -> float | None:
    """A numeric epoch from an int, a float, a digit string, or an ISO string."""
    if value is None:
        return None
    if isinstance(value, (int, float)):
        return float(value)
    text = str(value).strip()
    if not text:
        return None
    try:
        return float(text)
    except ValueError:
        pass
    try:
        return datetime.fromisoformat(text.replace("Z", "+00:00")).timestamp()
    except ValueError:
        return None


def _in_window(mtime: float, since_epoch: float) -> bool:
    return mtime >= since_epoch - _EPSILON_S


def _run_homefile(probe: HomeFile, home, since_epoch: float):
    count = 0
    newest = None
    try:
        matches = list(Path(home).glob(probe.glob))
    except OSError as exc:
        return 0, None, f"cannot scan {home}: {exc}"
    for path in matches:
        try:
            if not path.is_file():
                continue
            mtime = path.stat().st_mtime
        except OSError:
            continue
        if _in_window(mtime, since_epoch):
            count += 1
            if newest is None or mtime > newest:
                newest = mtime
    return count, newest, None


def _dir_mtime(path) -> float:
    """A directory's mtime, or ``-inf`` when it cannot be stat'ed."""
    try:
        return path.stat().st_mtime
    except OSError:
        return float("-inf")


def _probe_key(run, name: str) -> float:
    """A run dir's recency: its own artifact's mtime when that file exists.

    The directory mtime is bumped by *every* write under it, including this
    probe's own artifact — and by anything a later step drops in. Once a run
    dir has been touched, its directory mtime says "touched", not "this
    instrument fired", which would rank a long-dead run above a live one. Use
    the artifact's mtime when the probe file is present and fall back to the
    directory only when it is not.
    """
    path = run / name
    try:
        if path.is_file():
            return path.stat().st_mtime
    except OSError:
        pass
    return _dir_mtime(run)


def _run_runfile(probe: RunFile, home, since_epoch: float):
    runs = Path(home) / "runs"
    try:
        run_dirs = [p for p in runs.iterdir() if p.is_dir()]
    except OSError:
        return 0, None, f"no readable runs directory under {home}"
    # Newest first by artifact recency; the name breaks ties deterministically.
    run_dirs.sort(key=lambda p: (_probe_key(p, probe.name), p.name), reverse=True)
    count = 0
    newest = None
    for run in run_dirs[:MAX_RUN_DIRS]:
        path = run / probe.name
        try:
            if not path.is_file():
                continue
            mtime = path.stat().st_mtime
        except OSError:
            continue
        if probe.key is not None or probe.match:
            try:
                doc = json.loads(path.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                continue
            if not isinstance(doc, dict):
                continue
            if probe.key is not None and probe.key not in doc:
                continue
            if any(doc.get(field) != value for field, value in probe.match):
                continue
        if _in_window(mtime, since_epoch):
            count += 1
            if newest is None or mtime > newest:
                newest = mtime
    return count, newest, None


def _run_dbrows(probe: DbRows, db, since_epoch: float):
    try:
        from mini_ork.sqlite_read import connect_readonly  # noqa: PLC0415

        con = connect_readonly(db, timeout=2.0)
    except (OSError, sqlite3.Error) as exc:
        return 0, None, f"{type(exc).__name__}: {exc}"
    sql = probe.sql
    if probe.exclude_pre_vacuous:
        # Function-local import: see the DbRows docstring.
        from mini_ork.learning.reward_audit import pre_vacuous_pass_sql  # noqa: PLC0415

        sql = f"{sql} AND {pre_vacuous_pass_sql()}"
    try:
        row = con.execute(sql, (*probe.params, since_epoch)).fetchone()
    except sqlite3.Error as exc:
        return 0, None, f"query failed: {exc}"
    finally:
        con.close()
    if not row:
        return 0, None, "query returned no row"
    count = int(row[0] or 0)
    newest = _to_epoch(row[1]) if len(row) > 1 else None
    return count, newest, None


def collect(key: str, home, db, *, since_epoch: float) -> dict:
    """Count the traces ``key`` left since ``since_epoch``; never raises.

    Returns ``{"traces": int, "newest": epoch | None, "probes": [...]}``. A
    missing table, file or database counts zero and is noted per probe in
    ``probes``, so an empty result never masquerades as "no probes configured".
    """
    probe_notes: list[dict] = []
    traces = 0
    newest = None
    # Read the module global on every call: tests and embedders replace TRACES
    # to point an instrument at a fixture, and a copied reference would miss it.
    for probe in TRACES.get(key, ()):
        try:
            if isinstance(probe, HomeFile):
                count, when, note = _run_homefile(probe, home, since_epoch)
            elif isinstance(probe, RunFile):
                count, when, note = _run_runfile(probe, home, since_epoch)
            elif isinstance(probe, DbRows):
                count, when, note = _run_dbrows(probe, db, since_epoch)
            else:  # pragma: no cover — every probe in TRACES is one of the three
                count, when, note = 0, None, f"unknown probe {type(probe).__name__}"
        except Exception as exc:  # noqa: BLE001 — collect() must never raise
            count, when, note = 0, None, f"{type(exc).__name__}: {exc}"
        probe_notes.append({
            "type": type(probe).__name__, "traces": count,
            "newest": when, "note": note,
        })
        traces += count
        if when is not None and (newest is None or when > newest):
            newest = when
    return {"traces": traces, "newest": newest, "probes": probe_notes}


def report(home, db, *, since_epoch: float) -> list[dict]:
    """One row per registry instrument, in registry order.

    ``newest`` is an epoch float or ``None``; the CLI formats it for display.
    """
    from mini_ork.verify import instrument_registry  # noqa: PLC0415

    rows: list[dict] = []
    for inst in instrument_registry.INSTRUMENTS:
        result = collect(inst.key, home, db, since_epoch=since_epoch)
        rows.append({
            "key": inst.key,
            "state": inst.state,
            "traces": result["traces"],
            "newest": result["newest"],
            "assessment": assessment(inst.key, inst.state, result["traces"]),
        })
    return rows

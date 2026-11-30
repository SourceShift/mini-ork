"""``mini-ork instruments`` — produce the verification instruments' records.

Three instruments in ``docs/architecture/verification-stack.md`` are consumed
but had no producer: ⑦ oracle integrity ("nothing writes it"), ⑩ verifier
mutation ("nothing writes scores"), and ⑧ judge validity (off, with no way to
measure before enforcing). This verb supplies the missing producers for ⑦ and
⑩; ⑧'s ``shadow`` value is a knob, not a subcommand.

    mini-ork instruments oracle-integrity [--db PATH] [--json]
    mini-ork instruments verifier-mutation --observable FILE [--card FILE] [--json]
    mini-ork instruments sweep [--db PATH] [--task-class NAME] [--json]

``sweep`` runs the four promotion guards (verifier audit, ⑤ gate hackability,
⑧ judge validity, ⑦ oracle integrity) against a resolved DB *without* going
through ``mini-ork apply``. It always passes ``mode="shadow"``, so it measures
and records but never enforces or changes a decision; its exit code is ``0``
when the sweep ran, ``2`` when it could not (a missing DB, an unreadable
``task_runs``, or a record that could not be written).

Each verb fails closed. An instrument that could not measure exits ``2`` and
never writes a record that would read as a pass:

- ``oracle-integrity`` — ``0`` the audit passed, ``1`` it failed a real
  measurement, ``2`` it could not run (the real judge or ``ExecOutcome`` was
  unavailable, or the record could not be written). A could-not-run audit
  writes nothing. A failing record *is* written, and the promotion gate's
  consumer reads it, so the verb warns on stderr that every would-be promotion
  now quarantines until a passing record replaces it — running a diagnostic
  must not silently stop promotions.
- ``verifier-mutation`` — ``0`` measured and admitted, ``1`` measured and below
  the floor, ``2`` not measured (baseline not PROVEN) or the observable was
  unreadable/invalid. An unmeasured card gets no sidecar: writing one would
  overwrite an earlier real measurement with a null score, and ``read_score``
  would then report "unmeasured" for a card that once measured badly. Also, a
  sidecar that could not be written is exit ``2``, never a silent success.

``--db`` defaults exactly as :meth:`mini_ork.context.RunContext.db_or_default`
resolves it — ``MINI_ORK_DB``, else ``$MINI_ORK_HOME/state.db``, else the
process-default home. There is no third fallback.

Import discipline: stdlib only at module scope; ``mini_ork.*`` is imported
function-locally, matching ``mini_ork/gates/oracle_integrity.py``.
"""
from __future__ import annotations

import json
import os
import sqlite3
import sys
import time
from datetime import datetime, timezone


def _usage() -> str:
    return (
        "Usage: mini-ork instruments <subcommand> [options]\n"
        "\n"
        "  status [--days N] [--json] [--strict]\n"
        "      Report which verification instruments actually fired in the\n"
        "      last N days (default 30). One row per registry entry: firing /\n"
        "      dormant / n-a / untraceable. --strict exits 1 when any live,\n"
        "      shadow or starved instrument is dormant. --json prints one\n"
        "      object with a `rows` list.\n"
        "\n"
        "  oracle-integrity [--db PATH] [--json]\n"
        "      Audit the real verdict judge against scripted defective evidence\n"
        "      (hermetic: no network, no model, no sandbox) and write\n"
        "      <dirname(db)>/oracle-integrity/latest.json. Exit 0 pass,\n"
        "      1 fail, 2 could not run (nothing written).\n"
        "\n"
        "  verifier-mutation --observable FILE [--card FILE] [--json]\n"
        "      Score an observable's verifier by its mutation kill rate. With\n"
        "      --card, write <MINI_ORK_HOME>/verifier-mutation/<id>.json. Exit 0\n"
        "      measured+admitted, 1 measured+below floor, 2 not measured (no\n"
        "      sidecar written).\n"
        "\n"
        "  sweep [--db PATH] [--task-class NAME] [--json]\n"
        "      Run the four promotion guards in shadow against the DB and write\n"
        "      <MINI_ORK_HOME>/instrument-sweeps/<UTC timestamp>.json. Every\n"
        "      distinct task_class run in the last 30 days is swept, plus one\n"
        "      task_class=None sweep; --task-class sweeps one class only. Always\n"
        "      shadow, never enforce, never apply. Exit 0 when the sweep ran,\n"
        "      2 when it could not (missing DB, unreadable task_runs, no record).\n"
        "\n"
        "--db defaults to $MINI_ORK_DB, else $MINI_ORK_HOME/state.db, else\n"
        ".mini-ork/state.db relative to the current directory.\n"
        "\n"
        "Options:\n"
        "  --json    Emit the record as the only stdout\n"
        "  --help    This message\n"
    )


def _display_newest(value) -> str:
    """An ISO date (UTC) for a numeric epoch, or ``-`` for no trace.

    UTC keeps the value comparable across hosts: a local-time date would shift
    with the machine's timezone.
    """
    if value is None:
        return "-"
    try:
        return datetime.fromtimestamp(float(value), tz=timezone.utc).date().isoformat()
    except (TypeError, ValueError, OSError, OverflowError):
        return str(value)


def _display_row(row: dict) -> dict:
    return {
        "key": row["key"],
        "state": row["state"],
        "traces": int(row["traces"]),
        "newest": _display_newest(row["newest"]),
        "assessment": row["assessment"],
    }


def _status(argv: list[str]) -> int:
    days = 30
    json_flag = False
    strict = False
    i = 0
    while i < len(argv):
        arg = argv[i]
        if arg in ("--help", "-h"):
            sys.stdout.write(_usage())
            return 0
        if arg == "--json":
            json_flag = True
        elif arg == "--strict":
            strict = True
        elif arg == "--days" or arg.startswith("--days="):
            if arg == "--days":
                if i + 1 >= len(argv):
                    sys.stderr.write(
                        "instruments status: --days requires a number\n")
                    return 2
                i += 1
                raw = argv[i]
            else:
                raw = arg.split("=", 1)[1]
            try:
                days = int(raw)
            except ValueError:
                sys.stderr.write(
                    f"instruments status: --days must be an integer: {raw}\n")
                return 2
            if days < 0:
                sys.stderr.write("instruments status: --days must be >= 0\n")
                return 2
        elif arg.startswith("-"):
            sys.stderr.write(f"instruments status: unknown flag: {arg}\n")
            return 2
        else:
            sys.stderr.write(
                f"instruments status: unexpected argument: {arg}\n")
            return 2
        i += 1

    from mini_ork.context import RunContext  # noqa: PLC0415
    from mini_ork.verify import instrument_traces  # noqa: PLC0415

    ctx = RunContext.from_env()
    home = ctx.home or ".mini-ork"
    since_epoch = time.time() - days * 86400
    rows = instrument_traces.report(
        home, ctx.db_or_default(), since_epoch=since_epoch)

    if json_flag:
        payload = {"rows": [_display_row(row) for row in rows]}
        sys.stdout.write(json.dumps(payload, ensure_ascii=False) + "\n")
    else:
        sys.stdout.write("key\tstate\ttraces\tnewest\tassessment\n")
        for row in rows:
            shown = _display_row(row)
            sys.stdout.write(
                f"{shown['key']}\t{shown['state']}\t{shown['traces']}\t"
                f"{shown['newest']}\t{shown['assessment']}\n")

    dormant = [row for row in rows if row["assessment"] == "dormant"]
    return 1 if strict and dormant else 0


def _oracle_integrity(argv: list[str]) -> int:
    db_path = None
    json_flag = False
    i = 0
    while i < len(argv):
        arg = argv[i]
        if arg in ("--help", "-h"):
            sys.stdout.write(_usage())
            return 0
        if arg == "--json":
            json_flag = True
        elif arg == "--db" or arg.startswith("--db="):
            if arg == "--db":
                if i + 1 >= len(argv):
                    sys.stderr.write(
                        "instruments oracle-integrity: --db requires a path\n"
                    )
                    return 2
                i += 1
                db_path = argv[i]
            else:
                db_path = arg.split("=", 1)[1]
            if not db_path:
                sys.stderr.write(
                    "instruments oracle-integrity: --db requires a path\n"
                )
                return 2
        elif arg.startswith("-"):
            sys.stderr.write(
                f"instruments oracle-integrity: unknown flag: {arg}\n"
            )
            return 2
        else:
            sys.stderr.write(
                f"instruments oracle-integrity: unexpected argument: {arg}\n"
            )
            return 2
        i += 1

    from mini_ork.context import RunContext
    from mini_ork.gates import oracle_integrity

    resolved = db_path or RunContext.from_env().db_or_default()

    try:
        result = oracle_integrity.run_default_audit()
    except Exception as exc:  # noqa: BLE001 — could-not-run is 2, never a stub pass
        # A traceback would exit 1, which means "a real measurement failed".
        # An audit that could not run is not that, and it wrote nothing.
        sys.stderr.write(
            "instruments oracle-integrity: audit could not run "
            f"(no record written): {exc}\n"
        )
        return 2

    try:
        path = oracle_integrity.write_latest(resolved, result)
    except OSError as exc:
        sys.stderr.write(
            "instruments oracle-integrity: cannot write the record for db "
            f"{resolved} (no record written): {exc}\n"
        )
        return 2

    passed = result.get("pass") is True
    missed = list(result.get("missed") or [])
    controls_failed = list(result.get("controls_failed") or [])

    # This verb is a diagnostic, but the judge it measures also gates promotion:
    # the promotion gate runs this same audit itself before a promote. So a
    # failing result here is a preview of what every would-be promotion will see
    # — they quarantine with oracle_integrity_failed until the judge passes. The
    # file written above is the evidence, not the input; deleting it changes
    # nothing. Use the module's own predicate rather than a second copy of the
    # knob, so the warning can never disagree with what the gate will do. Say it
    # out loud: running a check must never be the silent reason promotions
    # stopped landing.
    if not passed and oracle_integrity.enabled():
        sys.stderr.write(
            "instruments oracle-integrity: FAILING audit, record written to "
            f"{path}. The promotion gate re-runs this audit for every would-be "
            "promotion, so each one now quarantines with "
            "oracle_integrity_failed until the judge passes; removing the "
            "record, and pointing --db somewhere else, do not lift that. Set "
            "MO_ORACLE_INTEGRITY=0 to keep promoting while you fix the "
            f"judge. Missed: "
            f"{', '.join(missed) if missed else '(none)'}"
            f"; controls failed: "
            f"{', '.join(controls_failed) if controls_failed else '(none)'}\n"
        )

    if json_flag:
        payload = dict(result)
        payload["path"] = path
        sys.stdout.write(json.dumps(payload, indent=2, sort_keys=True) + "\n")
    else:
        sys.stdout.write(
            f"pass: {str(passed).lower()}\n"
            f"missed: {', '.join(missed) if missed else '(none)'}\n"
            "controls_failed: "
            f"{', '.join(controls_failed) if controls_failed else '(none)'}\n"
            f"path: {path}\n"
        )
    return 0 if passed else 1


def _fmt_score(value) -> str:
    if value is None:
        return "-"
    if isinstance(value, float):
        return format(value, ".3f")
    return str(value)


def _verifier_mutation(argv: list[str]) -> int:
    observable_path = None
    card_path = None
    json_flag = False
    i = 0
    while i < len(argv):
        arg = argv[i]
        if arg in ("--help", "-h"):
            sys.stdout.write(_usage())
            return 0
        if arg == "--json":
            json_flag = True
            i += 1
            continue
        matched = False
        for flag, name in (("--observable", "observable"), ("--card", "card")):
            if arg == flag or arg.startswith(flag + "="):
                if arg == flag:
                    if i + 1 >= len(argv):
                        sys.stderr.write(
                            f"instruments verifier-mutation: {flag} requires a path\n"
                        )
                        return 2
                    i += 1
                    value = argv[i]
                else:
                    value = arg.split("=", 1)[1]
                if not value:
                    sys.stderr.write(
                        f"instruments verifier-mutation: {flag} requires a path\n"
                    )
                    return 2
                if name == "observable":
                    observable_path = value
                else:
                    card_path = value
                matched = True
                break
        if not matched:
            if arg.startswith("-"):
                sys.stderr.write(
                    f"instruments verifier-mutation: unknown flag: {arg}\n"
                )
            else:
                sys.stderr.write(
                    f"instruments verifier-mutation: unexpected argument: {arg}\n"
                )
            return 2
        i += 1

    if observable_path is None:
        sys.stderr.write(
            "instruments verifier-mutation: --observable FILE is required\n"
        )
        return 2

    from mini_ork.gates import verifier_mutation

    try:
        with open(observable_path, encoding="utf-8") as fh:
            observable = json.load(fh)
    except OSError as exc:
        sys.stderr.write(
            f"instruments verifier-mutation: cannot read {observable_path}: {exc}\n"
        )
        return 2
    except ValueError as exc:  # JSONDecodeError, and a BOM/unhashable edge
        sys.stderr.write(
            f"instruments verifier-mutation: {observable_path} is not valid "
            f"JSON: {exc}\n"
        )
        return 2

    if not isinstance(observable, dict):
        sys.stderr.write(
            "instruments verifier-mutation: "
            f"{observable_path} must contain a JSON object\n"
        )
        return 2

    try:
        result = verifier_mutation.score(observable)
    except Exception as exc:  # noqa: BLE001 — could-not-measure is 2
        sys.stderr.write(
            f"instruments verifier-mutation: scoring failed: {exc}\n"
        )
        return 2

    # ``measured`` is the gate's word for "the scoring loop ran"; a real
    # measurement needs a number, so require both. ``score`` reports
    # ``measured: False`` for an empty denominator, but the belt-and-braces
    # ``kill_score is not None`` also covers any caller that hands back a
    # truthy ``measured`` with a null score — ``admit(None)`` is True, so
    # trusting the flag alone would print "admitted" for a card never scored.
    kill_score = result.get("kill_score")
    measured = result.get("measured") is True and kill_score is not None
    admitted = verifier_mutation.admit(kill_score) if measured else None
    if not measured and not result.get("reason"):
        result = dict(result)
        drawn = int(result.get("total") or 0)
        if drawn == 0:
            result["reason"] = (
                "no mutation applied to this observable — it carries none of "
                "the fields the mutations corrupt (body/expect_status), so "
                "there is no kill score to report"
            )
        else:
            # Mutants were built and run, they just never returned a decisive
            # verdict. Saying "no mutation applied" here would be a different
            # (and false) claim about why there is no number.
            result["reason"] = (
                f"the verifier returned no decisive verdict on any of the "
                f"{drawn} mutant(s) (all abstained), so there is no kill score "
                "to report"
            )

    sidecar = None
    if card_path is not None and measured:
        try:
            sidecar = verifier_mutation.write_score(card_path, result)
        except OSError as exc:
            sys.stderr.write(
                "instruments verifier-mutation: cannot write the sidecar for "
                f"{card_path}: {exc}\n"
            )
            return 2
        if not sidecar:
            # ``write_score`` returns "" when no MINI_ORK_HOME resolves. The
            # measurement is real but unrecorded; a card that could not be
            # written is exit 2, never a silent success.
            sys.stderr.write(
                "instruments verifier-mutation: no sidecar written for "
                f"{card_path}: no MINI_ORK_HOME resolved\n"
            )
            return 2
    elif card_path is not None:
        sys.stderr.write(
            "instruments verifier-mutation: no sidecar written for "
            f"{card_path}: the verifier was not measured, and a null score "
            "must not replace a real one\n"
        )

    if json_flag:
        payload = dict(result)
        payload["admitted"] = admitted
        if sidecar:
            payload["card"] = sidecar
        sys.stdout.write(json.dumps(payload, indent=2, sort_keys=True) + "\n")
    else:
        lines = [
            f"measured: {str(measured).lower()}",
            f"kill_score: {_fmt_score(result.get('kill_score'))}",
            "killed: "
            f"{result.get('killed', 0)} survived: {result.get('survived', 0)} "
            f"abstained: {result.get('abstained', 0)}",
        ]
        if measured:
            lines.append(f"admitted: {str(admitted).lower()}")
        elif result.get("reason"):
            lines.append(f"reason: {result['reason']}")
        if sidecar:
            lines.append(f"card: {sidecar}")
        sys.stdout.write("\n".join(lines) + "\n")

    if not measured:
        return 2
    return 0 if admitted else 1


# ── sweep ────────────────────────────────────────────────────────────────────

_SWEEP_WINDOW_DAYS = 30
_SWEEP_GUARD_NAMES = (
    "verifier_audit",
    "gate_hackability",
    "judge_validity",
    "oracle_integrity",
)


def _recent_task_classes(db_path: str) -> list[str | None]:
    """Distinct non-empty task classes run in the window, then ``None``.

    ``task_runs.created_at`` is an INTEGER unix timestamp
    (``db/migrations/0013_task_runs.sql``), so the window is an epoch-seconds
    comparison. Sorted for a deterministic record, and the ``None`` entry (the
    all-active-gates case) is last.
    """
    since = int(time.time()) - _SWEEP_WINDOW_DAYS * 86400
    con = sqlite3.connect(db_path)
    try:
        # ``sweep`` is a reader here: it must not touch the DB it measures.
        con.execute("PRAGMA query_only = ON")
        rows = con.execute(
            "SELECT DISTINCT task_class FROM task_runs "
            "WHERE COALESCE(task_class, '') <> '' AND created_at >= ? "
            "ORDER BY task_class",
            (since,),
        ).fetchall()
    finally:
        con.close()
    return [str(row[0]) for row in rows] + [None]


def _sweep_record_path(home: str) -> str:
    """A fresh ``<home>/instrument-sweeps/<UTC>.json`` path.

    Microsecond resolution plus a numeric suffix when that name already exists:
    two sweeps must never overwrite each other's record.
    """
    directory = os.path.join(home, "instrument-sweeps")
    os.makedirs(directory, exist_ok=True)
    stamp = datetime.now(tz=timezone.utc).strftime("%Y%m%dT%H%M%S%fZ")
    path = os.path.join(directory, f"{stamp}.json")
    n = 1
    while os.path.exists(path):
        path = os.path.join(directory, f"{stamp}-{n}.json")
        n += 1
    return path


def _write_sweep_record(home: str, record: dict) -> str:
    path = _sweep_record_path(home)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(record, fh, indent=2, sort_keys=True)
        fh.write("\n")
    os.replace(tmp, path)
    return path


def _guard_status(entry) -> str:
    """A one-word status for one guard's entry in ``instrument_guards``."""
    if entry is None:
        return "n/a (disabled or scoped out)"
    if isinstance(entry, dict):
        if entry.get("error"):
            return f"error: {entry['error']}"
        if entry.get("ok") is False:
            return "flagged"
    return "ran"


def _sweep(argv: list[str]) -> int:
    db_path = None
    only_class = None
    json_flag = False
    i = 0
    while i < len(argv):
        arg = argv[i]
        if arg in ("--help", "-h"):
            sys.stdout.write(_usage())
            return 0
        if arg == "--json":
            json_flag = True
        elif arg == "--db" or arg.startswith("--db="):
            if arg == "--db":
                if i + 1 >= len(argv):
                    sys.stderr.write(
                        "instruments sweep: --db requires a path\n")
                    return 2
                i += 1
                db_path = argv[i]
            else:
                db_path = arg.split("=", 1)[1]
            if not db_path:
                sys.stderr.write("instruments sweep: --db requires a path\n")
                return 2
        elif arg == "--task-class" or arg.startswith("--task-class="):
            if arg == "--task-class":
                if i + 1 >= len(argv):
                    sys.stderr.write(
                        "instruments sweep: --task-class requires a name\n")
                    return 2
                i += 1
                only_class = argv[i]
            else:
                only_class = arg.split("=", 1)[1]
            if not only_class:
                sys.stderr.write(
                    "instruments sweep: --task-class requires a name\n")
                return 2
        elif arg.startswith("-"):
            sys.stderr.write(f"instruments sweep: unknown flag: {arg}\n")
            return 2
        else:
            sys.stderr.write(
                f"instruments sweep: unexpected argument: {arg}\n")
            return 2
        i += 1

    from mini_ork.context import RunContext

    ctx = RunContext.from_env()
    resolved = db_path or ctx.db_or_default()
    # Fail closed: an absent DB must never read as an empty sweep. This covers
    # every source of the path (--db, MINI_ORK_DB, <home>/state.db), because the
    # check runs on the resolved path.
    if not os.path.exists(resolved):
        sys.stderr.write(
            "instruments sweep: database not found: "
            f"{resolved} (pass --db or set MINI_ORK_DB; an empty sweep is "
            "not a measurement)\n"
        )
        return 2

    if only_class is not None:
        classes: list[str | None] = [only_class]
    else:
        try:
            classes = _recent_task_classes(resolved)
        except sqlite3.Error as exc:
            sys.stderr.write(
                "instruments sweep: cannot read task classes from "
                f"{resolved}: {exc}\n"
            )
            return 2

    # Function-local import so a test (and the module's import discipline) can
    # substitute the guard implementation without the CLI holding a stale copy.
    from mini_ork.gates.promotion_gate import instrument_guards

    entries = []
    for task_class in classes:
        candidate_id = "sweep:" + (task_class if task_class else "all")
        try:
            # ``mode="shadow"`` is hardcoded: ``MO_PROMOTION_GUARDS=enforce``
            # must never turn a measurement into a gate. The sweep is a
            # producer only — no apply, no promotion row, no decision change.
            result = instrument_guards(
                resolved,
                candidate_id=candidate_id,
                task_class=task_class,
                decision="promoted",
                mode="shadow",
            )
        except Exception as exc:  # noqa: BLE001 — could-not-run is 2
            sys.stderr.write(
                "instruments sweep: guard run failed for class "
                f"{task_class or '(all)'}: {exc}\n"
            )
            return 2
        entries.append(
            {
                "task_class": task_class,
                "candidate_id": candidate_id,
                "result": result,
            }
        )

    record = {
        "swept_at": datetime.now(tz=timezone.utc).isoformat(),
        "db": resolved,
        "classes": entries,
    }
    home = ctx.home or ".mini-ork"
    try:
        path = _write_sweep_record(home, record)
    except OSError as exc:
        sys.stderr.write(
            "instruments sweep: cannot write the sweep record under "
            f"{os.path.join(home, 'instrument-sweeps')}: {exc}\n"
        )
        return 2

    if json_flag:
        sys.stdout.write(json.dumps(record, indent=2, sort_keys=True) + "\n")
    else:
        for entry in entries:
            result = entry["result"]
            if not isinstance(result, dict):
                result = {}
            label = entry["task_class"]
            shown = label if label is not None else "(all classes)"
            sys.stdout.write(
                f"{shown} ({entry['candidate_id']}): "
                f"would_change={str(bool(result.get('would_change'))).lower()} "
                f"decision={result.get('decision_in')}->"
                f"{result.get('decision_out')}\n"
            )
            guards = result.get("guards") or {}
            if not isinstance(guards, dict):
                guards = {}
            for name in _SWEEP_GUARD_NAMES:
                sys.stdout.write(f"  {name}: {_guard_status(guards.get(name))}\n")
        sys.stdout.write(f"record: {path}\n")

    # Shadow measurement, not a gate: a guard that would downgrade still ran.
    return 0


def main(argv=None) -> int:
    if argv is None:
        argv = sys.argv[1:]
    if not argv:
        sys.stderr.write("instruments: a subcommand is required\n")
        sys.stdout.write(_usage())
        return 2
    sub = argv[0]
    if sub in ("--help", "-h", "help"):
        sys.stdout.write(_usage())
        return 0
    if sub == "status":
        return _status(argv[1:])
    if sub == "oracle-integrity":
        return _oracle_integrity(argv[1:])
    if sub == "verifier-mutation":
        return _verifier_mutation(argv[1:])
    if sub == "sweep":
        return _sweep(argv[1:])
    sys.stderr.write(f"instruments: unknown subcommand: {sub}\n")
    sys.stdout.write(_usage())
    return 2


if __name__ == "__main__":
    sys.exit(main())

"""Acceptance criteria as a dependency graph, plus plan <-> AC coverage.

Deterministic, standard-library-only: parse a kickoff's acceptance criteria
(ACs) and the prerequisites each declares, derive each AC's *effective* status
from the run's evidence-ledger rows (its own verdict AND every prerequisite's),
and check a ``plan.json`` against the ACs it is supposed to satisfy.

Kickoff AC syntax
-----------------

An AC is a list item or a plain line in the kickoff's Acceptance / Done-when
section whose text starts with an AC id matching
:data:`mini_ork.kickoff_lint._AC_ID_RE` (``AC1``, ``AC-1``, ``ac 1``; any case,
normalised to ``AC<n>``).  The section is found with
:func:`mini_ork.kickoff_lint._section_body` and the kickoff's heading synonyms,
so an ``AC1`` mentioned outside that section is not an AC.  For example::

    ## Acceptance criteria

    - AC1: the module parses the kickoff [P0]
    - AC2: the module derives effective status (after AC1)
    - AC3: the module checks plan coverage (depends on AC2)
    - AC4: the CLI prints JSON [after: AC1]

Prerequisites are declared on the AC's own line as ``(after AC1, AC3)``,
``(depends on AC1)`` or ``[after: AC1]`` (case-insensitive); ids normalise the
same way.  A line may carry ``[P0]``, ``[P1]`` or ``[P2]`` anywhere; the default
priority is ``P1``.  A repeated id keeps its first occurrence for status and
coverage, and is reported by :func:`lint_graph` (the CLI lints the full
document-order list, so a duplicated ``AC1`` exits non-zero).

Verdicts
--------

An AC's ``own`` status comes from evidence-ledger rows whose ``ac_id`` is that
AC id (``AC-1`` and ``ac 1`` normalise to ``AC1``; an id that is not an AC id,
such as ``verifier:tier1-compile-typecheck``, is ignored): ``REFUTED`` if any
row's ``verdict`` is a failure
(``fail``/``failed``/``refuted``/``false``), else ``PROVEN`` if at least one row
passes (``pass``/``passed``/``proven``/``true``), else ``UNVERIFIED``.  Its
``effective`` status is ``REFUTED`` when ``own`` is ``REFUTED``; otherwise
``UNVERIFIED`` when ``own`` is not ``PROVEN`` or any prerequisite is not
effectively ``PROVEN`` (the blocking ids are named in ``blocked_by``); else
``PROVEN``.  Every AC on a dependency cycle is ``UNVERIFIED`` with reason
``cycle``.

CLI
---

``python -m mini_ork.verify.ac_graph --kickoff K [--ledger L] [--plan P]
[--json]`` prints ``{"acs", "lint", "status", "coverage"}`` (plus ``priority``
when a ledger is given) and exits ``0`` when lint is clean and, if given, every
AC is effectively ``PROVEN`` and coverage is true; ``1`` on any lint finding,
any effective ``REFUTED`` or coverage false; ``3`` when the only shortfall is
``UNVERIFIED`` / null coverage; ``2`` on a usage error.  A P2-only shortfall is
recorded as ``debt`` and still exits ``0``.
"""

from __future__ import annotations

import argparse
import json
import re
import sys
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any, Iterable

from mini_ork.kickoff_lint import (
    _ACCEPTANCE_SYNONYMS,
    _AC_ID_RE,
    _section_body,
)

PROVEN, REFUTED, UNVERIFIED = "PROVEN", "REFUTED", "UNVERIFIED"

__all__ = [
    "AC",
    "PROVEN",
    "REFUTED",
    "UNVERIFIED",
    "effective_status",
    "lint_graph",
    "parse_acs",
    "plan_coverage",
    "priority_decision",
]

_FAILURE_VERDICTS = frozenset({"fail", "failed", "refuted", "false"})
_PASS_VERDICTS = frozenset({"pass", "passed", "proven", "true"})
_PRIORITY_RE = re.compile(r"\[\s*(P[0-2])\s*\]", re.IGNORECASE)
_BULLET_RE = re.compile(r"^[-*+]\s+")
_NUMBERED_RE = re.compile(r"^\d+[.)]\s+")
_PREREQ_RES = (
    re.compile(r"\(\s*after\b\s*:?\s*([^)]*)\)", re.IGNORECASE),
    re.compile(r"\(\s*depends\s+on\b\s+([^)]+)\)", re.IGNORECASE),
    re.compile(r"\[\s*after\b\s*:\s*([^\]]*)\]", re.IGNORECASE),
)


@dataclass(frozen=True)
class AC:
    """One acceptance criterion and the ids it declares as prerequisites."""

    id: str  # "AC1"
    text: str
    after: tuple[str, ...]  # normalised prerequisite ids
    priority: str = "P1"


def _normalise_id(token: str) -> str:
    """``AC-2`` / ``ac 2`` / ``AC2`` -> ``AC<n>``; non-ids pass through unchanged.

    Only a token that *is* an AC id (matching :data:`_AC_ID_RE` in full) is
    normalised, so an unrelated evidence-ledger ``ac_id`` such as
    ``verifier:tier1-compile-typecheck`` is never folded onto ``AC1``.
    """
    text = token.strip()
    m = _AC_ID_RE.fullmatch(text)
    if m is None:
        return text
    return "AC%d" % int(re.search(r"\d+", m.group(0)).group(0))


def _strip_bullet(line: str) -> str:
    """Drop a leading list marker (``-``, ``*``, ``+``, ``1.``, ``1)``)."""
    s = line.strip()
    s = _BULLET_RE.sub("", s)
    s = _NUMBERED_RE.sub("", s)
    return s.strip()


def _prerequisites(line: str) -> tuple[str, ...]:
    """The normalised prerequisite ids declared on an AC line, in order."""
    found: list[str] = []
    for rx in _PREREQ_RES:
        for m in rx.finditer(line):
            for token in _AC_ID_RE.findall(m.group(1)):
                ac_id = _normalise_id(token)
                if ac_id not in found:
                    found.append(ac_id)
    return tuple(found)


def _priority(line: str) -> str:
    """``[P0]`` / ``[P1]`` / ``[P2]`` anywhere on the line; default ``P1``."""
    m = _PRIORITY_RE.search(line)
    return m.group(1).upper() if m else "P1"


def _parse_all(kickoff_text: str) -> list[AC]:
    """Every AC line in the acceptance section, duplicates included, in order."""
    acs: list[AC] = []
    for raw in _section_body(kickoff_text or "", _ACCEPTANCE_SYNONYMS):
        line = _strip_bullet(raw)
        m = _AC_ID_RE.match(line)
        if m is None:
            continue
        acs.append(
            AC(
                id=_normalise_id(m.group(0)),
                text=line,
                after=_prerequisites(line),
                priority=_priority(line),
            )
        )
    return acs


def _dedupe(acs: Iterable[AC]) -> list[AC]:
    """Keep the first occurrence of each id, in document order."""
    seen: set[str] = set()
    kept: list[AC] = []
    for ac in acs:
        if ac.id in seen:
            continue
        seen.add(ac.id)
        kept.append(ac)
    return kept


def parse_acs(kickoff_text: str) -> list[AC]:
    """Parse ACs from the kickoff's Acceptance / Done-when section, in order.

    Only lines under a heading whose title is one of the kickoff's acceptance
    synonyms are considered.  A duplicate id keeps its first occurrence; the
    duplicate itself is still reported by :func:`lint_graph` when it is handed
    the full document-order list (the CLI lints ``_parse_all``, not this).
    """
    return _dedupe(_parse_all(kickoff_text))


def _graph(acs: Iterable[AC]) -> dict[str, list[str]]:
    """``id -> prerequisite ids`` for the first occurrence of each AC."""
    by_id: dict[str, AC] = {}
    for ac in acs:
        by_id.setdefault(ac.id, ac)
    return {ac_id: [p for p in ac.after] for ac_id, ac in by_id.items()}


def _find_cycles(graph: dict[str, list[str]]) -> list[list[str]]:
    """Every distinct simple dependency cycle, as a list of ids in walk order.

    Each cycle is enumerated once, starting from its lowest-indexed node: a
    DFS may only step onto nodes at least that late, so the same loop is never
    rediscovered from another entry point.  Enumerating all simple cycles (not
    just DFS back edges) is what marks *every* node on a loop as being on a
    cycle — a back edge alone can miss a node reachable along a second branch.
    """
    nodes = list(graph)
    order = {node: i for i, node in enumerate(nodes)}
    cycles: list[list[str]] = []
    seen: set[tuple[str, ...]] = set()

    for start in nodes:
        path: list[str] = [start]
        on_path = {start}

        def visit(node: str) -> None:
            for dep in graph.get(node, []):
                if dep == node or dep not in order:
                    continue
                if dep == start:
                    key = tuple(path)
                    if key not in seen:
                        seen.add(key)
                        cycles.append(list(path))
                elif order[dep] >= order[start] and dep not in on_path:
                    path.append(dep)
                    on_path.add(dep)
                    visit(dep)
                    on_path.discard(dep)
                    path.pop()

        visit(start)
    return cycles


def lint_graph(acs: Iterable[AC]) -> list[dict]:
    """Structural findings: ``unknown-prerequisite``, ``self-dependency``,
    ``cycle`` (the cycle's ids named in order) and ``duplicate-id``."""
    acs = list(acs)
    by_id: dict[str, AC] = {}
    duplicates: list[str] = []
    for ac in acs:
        if ac.id in by_id:
            duplicates.append(ac.id)
        else:
            by_id[ac.id] = ac

    findings: list[dict] = []
    for ac in acs:
        if ac.id in duplicates and by_id.get(ac.id) is not ac:
            findings.append(
                {
                    "rule": "duplicate-id",
                    "ac": ac.id,
                    "detail": "%s is declared more than once; the first is kept" % ac.id,
                }
            )
            continue
        for dep in ac.after:
            if dep == ac.id:
                findings.append(
                    {
                        "rule": "self-dependency",
                        "ac": ac.id,
                        "detail": "%s declares itself as a prerequisite" % ac.id,
                    }
                )
            elif dep not in by_id:
                findings.append(
                    {
                        "rule": "unknown-prerequisite",
                        "ac": ac.id,
                        "detail": "%s declares unknown prerequisite %s" % (ac.id, dep),
                    }
                )

    for cycle in _find_cycles(_graph(by_id.values())):
        findings.append(
            {
                "rule": "cycle",
                "ac": cycle[0],
                "detail": " -> ".join(cycle + [cycle[0]]),
            }
        )
    return findings


def _own_status(rows: list[dict]) -> str:
    """``REFUTED`` on any failure row, else ``PROVEN`` on any pass, else
    ``UNVERIFIED``."""
    verdicts = [str(r.get("verdict", "")).strip().lower() for r in rows]
    if any(v in _FAILURE_VERDICTS for v in verdicts):
        return REFUTED
    if any(v in _PASS_VERDICTS for v in verdicts):
        return PROVEN
    return UNVERIFIED


def effective_status(acs: Iterable[AC], ledger_rows: Iterable[dict]) -> dict[str, dict]:
    """Per-AC ``own`` / ``effective`` status with prerequisite propagation.

    Each value is ``{"own", "effective", "blocked_by": [...], "rows": n}``;
    ACs on a cycle also carry ``"reason": "cycle"``.
    """
    acs = list(acs)
    by_id: dict[str, AC] = {}
    for ac in acs:
        by_id.setdefault(ac.id, ac)

    counted: dict[str, list[dict]] = {ac.id: [] for ac in by_id.values()}
    for row in ledger_rows:
        raw = row.get("ac_id") if isinstance(row, dict) else None
        if not raw:
            continue
        token = str(raw).strip()
        # Only a row whose ac_id *is* an AC id may prove or refute one.  The
        # runtime also writes rows like "verifier:tier1-compile-typecheck";
        # normalising those by their embedded digit would credit verifier
        # output to AC1 and hide an unproven criterion behind exit 0.
        if _AC_ID_RE.fullmatch(token) is None:
            continue
        ac_id = _normalise_id(token)
        if ac_id in counted:
            counted[ac_id].append(row)

    own = {ac_id: _own_status(rows) for ac_id, rows in counted.items()}
    cycle_nodes = {
        node for cycle in _find_cycles(_graph(by_id.values())) for node in cycle
    }
    memo: dict[str, tuple[str, list[str]]] = {}

    def _effective(ac_id: str) -> tuple[str, list[str]]:
        if ac_id in memo:
            return memo[ac_id]
        ac = by_id.get(ac_id)
        if ac is None:
            result = (UNVERIFIED, [])
        elif ac_id in cycle_nodes:
            result = (UNVERIFIED, [])
        elif own.get(ac_id) == REFUTED:
            result = (REFUTED, [])
        else:
            blocked = [
                dep
                for dep in ac.after
                if dep == ac_id or _effective(dep)[0] != PROVEN
            ]
            if own.get(ac_id) != PROVEN or blocked:
                result = (UNVERIFIED, blocked)
            else:
                result = (PROVEN, [])
        memo[ac_id] = result
        return result

    status: dict[str, dict] = {}
    for ac in acs:
        effective, blocked = _effective(ac.id)
        entry: dict[str, Any] = {
            "own": own.get(ac.id, UNVERIFIED),
            "effective": effective,
            "blocked_by": blocked,
            "rows": len(counted.get(ac.id, [])),
        }
        if ac.id in cycle_nodes:
            entry["reason"] = "cycle"
        status[ac.id] = entry
    return status


_STEP_TEXT_FIELDS = ("description", "action", "title", "name")


def _step_fields(step: dict, index: int) -> tuple[str, str]:
    """``(step_id, text)`` for one plan step in either supported shape.

    Plans are not shaped alike: a framework-edit plan uses ``{"id",
    "description"}`` while a code-fix plan uses ``{"step", "action"}``.
    ``step_id`` is the first non-empty of ``id``, ``step`` (stringified), else
    ``step-<index + 1>`` — never an empty string.  ``text`` joins the non-empty
    ``description`` / ``action`` / ``title`` / ``name`` values with a newline,
    so an AC id mentioned in any of them counts.
    """
    step_id = ""
    for field in ("id", "step"):
        value = step.get(field)
        if value is not None and str(value).strip():
            step_id = str(value).strip()
            break
    if not step_id:
        step_id = "step-%d" % (index + 1)

    parts = []
    for field in _STEP_TEXT_FIELDS:
        value = step.get(field)
        if value is not None and str(value).strip():
            parts.append(str(value).strip())
    return step_id, "\n".join(parts)


def _mentioned_ids(text: str) -> set[str]:
    """The normalised AC ids mentioned anywhere in ``text``."""
    return {_normalise_id(tok) for tok in _AC_ID_RE.findall(text or "")}


def plan_coverage(acs: Iterable[AC], plan: dict) -> dict:
    """ACs no plan step / verifier check names, and steps naming no AC.

    A kickoff that declares no ACs is never reported as covered: the result is
    ``{"covered": None, "reason": "no ACs declared"}``.
    """
    acs = list(acs)
    if not acs:
        return {"covered": None, "reason": "no ACs declared"}

    plan = plan or {}
    decomposition = plan.get("decomposition") or []
    checks = (plan.get("verifier_contract") or {}).get("checks") or []

    step_mentions: set[str] = set()
    unanchored: list[str] = []
    for index, step in enumerate(decomposition):
        if not isinstance(step, dict):
            continue
        step_id, text = _step_fields(step, index)
        mentioned = _mentioned_ids(text)
        if not mentioned:
            unanchored.append(step_id)
        step_mentions |= mentioned

    check_mentions: set[str] = set()
    for index, check in enumerate(checks):
        if not isinstance(check, dict):
            continue
        _check_id, text = _step_fields(check, index)
        check_mentions |= _mentioned_ids(text)

    ac_ids = [ac.id for ac in acs]
    uncovered = [ac_id for ac_id in ac_ids if ac_id not in step_mentions]
    unchecked = [ac_id for ac_id in ac_ids if ac_id not in check_mentions]
    return {
        "uncovered_acs": uncovered,
        "unchecked_acs": unchecked,
        "unanchored_steps": unanchored,
        "covered": not uncovered and not unchecked,
    }


def priority_decision(acs: Iterable[AC], status: dict[str, dict]) -> dict:
    """Priority-weighted gate: ``pass`` / ``debt`` / ``fail`` / ``unverified``."""
    acs = list(acs)
    failing = [
        ac.id
        for ac in acs
        if (status.get(ac.id) or {}).get("effective") == REFUTED
    ]
    if failing:
        return {"decision": "fail", "debt": [], "failing": failing}

    unproven = [
        ac for ac in acs
        if (status.get(ac.id) or {}).get("effective") != PROVEN
    ]
    unverified = [ac.id for ac in unproven if ac.priority in ("P0", "P1")]
    debt = [ac.id for ac in unproven if ac.priority == "P2"]
    if unverified:
        return {"decision": "unverified", "debt": debt, "failing": []}
    if debt:
        return {"decision": "debt", "debt": debt, "failing": []}
    return {"decision": "pass", "debt": [], "failing": []}


def _load_rows(path: str) -> list[dict]:
    """Read a JSONL evidence ledger; malformed or blank lines are skipped."""
    rows: list[dict] = []
    for line in Path(path).read_text(encoding="utf-8", errors="replace").splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            obj = json.loads(line)
        except ValueError:
            continue
        if isinstance(obj, dict):
            rows.append(obj)
    return rows


def _evaluate(kickoff_text: str, ledger: str | None, plan: dict | None) -> dict:
    """Build the CLI payload for parsed inputs.

    ``acs`` / ``status`` / ``coverage`` work off the de-duplicated list, while
    ``lint`` sees the full document-order list so a duplicate id is reported.
    """
    all_acs = _parse_all(kickoff_text)
    acs = _dedupe(all_acs)
    payload: dict[str, Any] = {
        "acs": [asdict(ac) for ac in acs],
        "lint": lint_graph(all_acs),
        "status": None,
        "coverage": None,
    }
    status = None
    if ledger is not None:
        status = effective_status(acs, _load_rows(ledger))
        payload["status"] = status
        payload["priority"] = priority_decision(acs, status)
    if plan is not None:
        payload["coverage"] = plan_coverage(acs, plan)
    return payload


def _exit_code(payload: dict, *, plan_given: bool) -> int:
    """The kickoff's exit contract (0 / 1 / 3; 2 is argparse's usage error)."""
    if payload["lint"]:
        return 1
    status = payload["status"]
    coverage = payload["coverage"]
    if status is not None:
        if any(entry.get("effective") == REFUTED for entry in status.values()):
            return 1
    covered = coverage.get("covered") if isinstance(coverage, dict) else None
    if covered is False:
        return 1

    shortfall = False
    if status is not None:
        decision = payload["priority"]["decision"]
        if decision == "fail":
            return 1
        if decision == "unverified":
            shortfall = True
    if covered is None and plan_given:
        shortfall = True
    return 3 if shortfall else 0


def _print_text(payload: dict) -> None:
    """A short human-readable summary (``--json`` prints the payload instead)."""
    for ac in payload["acs"]:
        print("%s [%s] %s" % (ac["id"], ac["priority"], ac["text"]))
    for finding in payload["lint"]:
        print("lint %s %s: %s" % (finding["rule"], finding["ac"], finding["detail"]))
    if payload["status"] is not None:
        for ac_id, entry in payload["status"].items():
            print("%s own=%s effective=%s" % (ac_id, entry["own"], entry["effective"]))
        print("priority: %s" % payload["priority"]["decision"])
    coverage = payload["coverage"]
    if coverage is not None:
        print("covered: %s" % coverage.get("covered"))


def main(argv: list[str] | None = None) -> int:
    """Parse arguments, evaluate the kickoff, print, and return the exit code."""
    parser = argparse.ArgumentParser(
        prog="python -m mini_ork.verify.ac_graph",
        description="Parse kickoff ACs, derive effective status, check plan coverage.",
    )
    parser.add_argument("--kickoff", required=True, help="kickoff markdown file")
    parser.add_argument("--ledger", help="evidence-ledger.jsonl file")
    parser.add_argument("--plan", help="plan.json file")
    parser.add_argument("--json", action="store_true", help="print a JSON payload")
    args = parser.parse_args(argv)

    try:
        kickoff_text = Path(args.kickoff).read_text(encoding="utf-8")
    except OSError as exc:
        parser.error("cannot read kickoff %s: %s" % (args.kickoff, exc))

    if args.ledger is not None and not Path(args.ledger).is_file():
        parser.error("cannot read ledger file %s" % args.ledger)

    plan: dict | None = None
    if args.plan is not None:
        try:
            raw_plan = Path(args.plan).read_text(encoding="utf-8")
        except OSError as exc:
            parser.error("cannot read plan file %s: %s" % (args.plan, exc))
        try:
            plan = json.loads(raw_plan)
        except ValueError as exc:
            parser.error("cannot parse plan file %s: %s" % (args.plan, exc))
        if not isinstance(plan, dict):
            parser.error("plan file %s must contain a JSON object" % args.plan)

    payload = _evaluate(kickoff_text, args.ledger, plan)
    if args.json:
        print(json.dumps(payload, indent=2))
    else:
        _print_text(payload)
    return _exit_code(payload, plan_given=args.plan is not None)


if __name__ == "__main__":
    sys.exit(main())

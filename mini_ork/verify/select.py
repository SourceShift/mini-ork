"""Execution-first selection among candidate patches (the ranking core).

Every serious open-source coding agent chooses among *several* candidate
patches; mini-ork verifies one. This module is the pure ranking core: given the
evidence each candidate run directory already produces, it drops any candidate
whose level vector contains a ``REFUTED`` level and orders the survivors by
execution evidence first.

The sort key, best first (kickoff VF-K17a):

1. count of required levels that are ``PROVEN`` (more is better);
2. the independent discrimination check: ``pass`` > absent/``unmeasured`` >
   ``fail``;
3. regressions: fewer is better, unknown ranks after every known count;
4. discrimination votes over a pass/fail matrix (more is better);
5. the model's own score (higher is better, unknown last) -- never more than a
   late tie-break;
6. patch size in changed lines (smaller is better, unknown last);
7. candidate id ascending, so the output is deterministic.

Selection never lowers the publish bar: the winner is ``publish`` only when it
has at least one required level and *every* required level is ``PROVEN``.
Otherwise a surviving winner yields ``withhold``, and an all-dropped field
yields ``none`` -- exactly the three-valued shape the publisher expects.

Standard library only; no model is consulted here. The companion CLI reads
candidate directories and emits the result document.
"""

from __future__ import annotations

import argparse
import json
import math
import os
import re
import sys
from dataclasses import dataclass

SCHEMA = "mini-ork.select/v1"
PATCH_FILES = ("framework-edit.diff", "candidate.diff", "review-diff.patch")

PROVEN = "PROVEN"
REFUTED = "REFUTED"
NA = "n/a"

# The phrase ``certify_terms.json`` writes when the discrimination check failed
# on the base and passed on the patch: the one positive form observed in real
# runs. A slot carrying ``state`` was not measured and contributes nothing.
_INDEPENDENT_PASS_REASON = "check fails on base and passes on the patch"

_KEY_LABELS = (
    "proven required levels",
    "independent check",
    "regressions",
    "discrimination votes",
    "model score",
    "patch size",
    "id",
)


@dataclass(frozen=True)
class Candidate:
    """One candidate patch plus the evidence a run directory carries for it.

    ``levels`` maps a level name to its three-valued value; ``levels_required``
    is the declared required set (empty means "derive it from ``levels``").
    ``independent`` is the discrimination check's verdict (``"pass"``,
    ``"fail"``, ``"unmeasured"`` or ``None`` when absent). The numeric fields
    are ``None`` when the run produced no evidence for them.
    """

    id: str
    levels: dict[str, str]
    levels_required: tuple[str, ...]
    independent: str | None
    regressions: int | None
    model_score: float | None
    patch_lines: int | None


# ---------------------------------------------------------------------------
# Tolerant JSON reading
# ---------------------------------------------------------------------------


def read_tolerant_json(path: str) -> dict | None:
    """Read a JSON object from ``path``, tolerating log lines around it.

    Real verifier artifacts (``verifier_test.json``) begin with log lines such
    as ``[test] cmd: …`` followed by one JSON line. A pretty-printed document
    is accepted whole; otherwise the LAST line that parses as a JSON object
    wins, so a run that emits more than one JSON-ish line still reads its final
    result. A missing or unreadable file -- including one that is not valid
    UTF-8, such as a verdict written beside a latin-1 patch -- or a file with no
    JSON object returns ``None``; callers never have to guard against an
    exception here.
    """

    try:
        # ``errors="replace"`` keeps a stray non-UTF-8 byte (a real hazard when
        # a diff touches a latin-1 source file) from aborting the whole read.
        with open(path, "r", encoding="utf-8", errors="replace") as handle:
            text = handle.read()
    except (OSError, ValueError):
        return None

    stripped = text.strip()
    if stripped:
        try:
            whole = json.loads(stripped)
        except ValueError:
            whole = None
        if isinstance(whole, dict):
            return whole

    for line in reversed(text.splitlines()):
        line = line.strip()
        if not line:
            continue
        try:
            parsed = json.loads(line)
        except ValueError:
            continue
        if isinstance(parsed, dict):
            return parsed
    return None


# ---------------------------------------------------------------------------
# Loading a candidate run directory
# ---------------------------------------------------------------------------


def _read_verdict(directory: str) -> tuple[dict[str, str], tuple[str, ...]]:
    """Read levels/levels_required from ``run-verdict.json`` else ``verdict.json``.

    ``run-verdict.json`` wins whenever it exists (even if unreadable); a missing
    or unparseable verdict degrades to empty levels rather than aborting.
    """

    for name in ("run-verdict.json", "verdict.json"):
        path = os.path.join(directory, name)
        if not os.path.isfile(path):
            continue
        document = read_tolerant_json(path)
        if not isinstance(document, dict):
            return {}, ()
        raw_levels = document.get("levels")
        levels = (
            {key: value for key, value in raw_levels.items() if isinstance(key, str) and isinstance(value, str)}
            if isinstance(raw_levels, dict)
            else {}
        )
        raw_required = document.get("levels_required")
        levels_required = (
            tuple(item for item in raw_required if isinstance(item, str))
            if isinstance(raw_required, list)
            else ()
        )
        return levels, levels_required
    return {}, ()


def _read_independent(directory: str) -> str | None:
    """Map the ``discrimination`` slot onto ``pass``/``fail``/``unmeasured``/None."""

    document = read_tolerant_json(os.path.join(directory, "certify_terms.json"))
    if not isinstance(document, dict):
        return None
    slot = document.get("discrimination")
    if not isinstance(slot, dict):
        return None
    if slot.get("verdict") == REFUTED:
        return "fail"
    if (
        slot.get("verdict") is None
        and "state" not in slot
        and slot.get("reason") == _INDEPENDENT_PASS_REASON
    ):
        return "pass"
    if "state" in slot:
        return "unmeasured"
    return None


def _read_regressions(directory: str) -> int | None:
    document = read_tolerant_json(os.path.join(directory, "regressions.json"))
    if not isinstance(document, dict):
        return None
    failures = document.get("new_failures")
    if isinstance(failures, list):
        return len(failures)
    return None


def _finite_score(value) -> float | None:
    """``value`` as a finite float, else ``None`` (NaN/Infinity are no evidence).

    ``json.loads`` accepts the non-standard ``NaN``/``Infinity`` tokens, and a
    NaN in a sort key breaks the total order: ``rank`` would then return a
    different order for shuffled input, and ``json.dumps`` would emit a document
    no strict JSON parser accepts. Treating a non-finite score as unknown keeps
    both properties.
    """

    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    try:
        score = float(value)
    except OverflowError:
        return None
    return score if math.isfinite(score) else None


def _read_model_score(directory: str) -> float | None:
    document = read_tolerant_json(os.path.join(directory, "model-score.json"))
    if not isinstance(document, dict):
        return None
    return _finite_score(document.get("score"))


_HUNK_HEADER = re.compile(r"^@@ -\d+(?:,(\d+))? \+\d+(?:,(\d+))? @@")


def _count_patch_lines(path: str) -> int | None:
    """Count ``+``/``-`` content lines in a unified diff, excluding file headers.

    Header detection cannot be a plain prefix test: inside a hunk a removed
    YAML ``---`` separator renders as ``----``, a removed SQL ``-- comment`` as
    ``--- comment`` and an added ``++i`` as ``+++i``, all of which would be
    dropped as headers and could flip the patch-size tie-break. Hunk line
    counts from each ``@@`` header say when the hunk is over, so ``--- ``/
    ``+++ `` are treated as file headers only outside one.
    """

    try:
        with open(path, "r", encoding="utf-8", errors="replace") as handle:
            lines = handle.read().splitlines()
    except (OSError, ValueError):
        return None
    count = 0
    old_remaining = 0
    new_remaining = 0
    in_hunk = False
    for line in lines:
        if in_hunk and old_remaining <= 0 and new_remaining <= 0:
            in_hunk = False
        if in_hunk:
            if line.startswith("\\"):
                # "\ No newline at end of file" consumes no hunk line.
                continue
            if line.startswith("+"):
                new_remaining -= 1
                count += 1
                continue
            if line.startswith("-"):
                old_remaining -= 1
                count += 1
                continue
            if line.startswith(" "):
                old_remaining -= 1
                new_remaining -= 1
                continue
            # Unexpected line: the declared counts lied; leave the hunk and
            # let the outside-hunk rules below process this same line.
            in_hunk = False
        header = _HUNK_HEADER.match(line)
        if header:
            old_remaining = int(header.group(1)) if header.group(1) is not None else 1
            new_remaining = int(header.group(2)) if header.group(2) is not None else 1
            in_hunk = True
            continue
        if line.startswith("--- ") or line.startswith("+++ "):
            continue
        if line.startswith("+") or line.startswith("-"):
            count += 1
    return count


def _read_patch_lines(directory: str) -> int | None:
    for name in PATCH_FILES:
        path = os.path.join(directory, name)
        if os.path.isfile(path):
            return _count_patch_lines(path)
    return None


def load_candidate(run_dir: str, *, cid: str | None = None) -> Candidate:
    """Build a :class:`Candidate` from one candidate run directory.

    ``cid`` defaults to the directory's basename. Every missing or unreadable
    artifact degrades to its ``None``/empty form; this function never raises on
    a candidate's files.
    """

    directory = os.fspath(run_dir)
    levels, levels_required = _read_verdict(directory)
    candidate_id = cid if cid is not None else os.path.basename(os.path.normpath(directory))
    return Candidate(
        id=candidate_id,
        levels=levels,
        levels_required=levels_required,
        independent=_read_independent(directory),
        regressions=_read_regressions(directory),
        model_score=_read_model_score(directory),
        patch_lines=_read_patch_lines(directory),
    )


# ---------------------------------------------------------------------------
# Ranking
# ---------------------------------------------------------------------------


def required_levels(candidate: Candidate) -> tuple[str, ...]:
    """The declared required levels, or every level that is not ``n/a``."""

    if candidate.levels_required:
        return tuple(candidate.levels_required)
    return tuple(name for name, value in candidate.levels.items() if value != NA)


def _independent_tier(value: str | None) -> int:
    """0 for a passing check, 2 for a failing one, 1 for unknown/unmeasured."""

    if value == "pass":
        return 0
    if value == "fail":
        return 2
    return 1


def _matrix_rows(matrix: dict | None, ids: list[str]) -> list[tuple[str, dict[str, str | None]]]:
    """Tests in deterministic order, each with the status of every candidate id."""

    if not isinstance(matrix, dict):
        return []
    rows: list[tuple[str, dict[str, str | None]]] = []
    for test_id in sorted(matrix, key=str):
        row = matrix[test_id]
        if not isinstance(row, dict):
            continue
        rows.append((str(test_id), {cid: row.get(cid) for cid in ids}))
    return rows


def _discrimination(
    matrix: dict | None, ids: list[str]
) -> tuple[dict[str, int], int]:
    """Vote counts plus the number of discriminating tests.

    A test discriminates when at least one candidate passed and at least one
    failed; only candidates that *passed* such a test earn a vote. Any other
    status makes the test non-discriminating for that candidate.
    """

    votes = {cid: 0 for cid in ids}
    discriminating = 0
    for _test_id, statuses in _matrix_rows(matrix, ids):
        passed = [cid for cid in ids if statuses.get(cid) == "passed"]
        failed = [cid for cid in ids if statuses.get(cid) == "failed"]
        if passed and failed:
            discriminating += 1
            for cid in passed:
                votes[cid] += 1
    return votes, discriminating


def discrimination_votes(matrix: dict[str, dict[str, str]], ids) -> dict[str, int]:
    """Per-candidate count of discriminating tests the candidate passed."""

    return _discrimination(matrix, list(ids))[0]


def _proven_count(candidate: Candidate) -> int:
    return sum(1 for name in required_levels(candidate) if candidate.levels.get(name) == PROVEN)


def _sort_key(candidate: Candidate, votes: dict[str, int]) -> tuple:
    """The full ordering key, best first; every component is comparable."""

    regressions = candidate.regressions
    model_score = _finite_score(candidate.model_score)
    patch_lines = candidate.patch_lines
    return (
        -_proven_count(candidate),
        _independent_tier(candidate.independent),
        (1, 0) if regressions is None else (0, regressions),
        -votes.get(candidate.id, 0),
        (1, 0.0) if model_score is None else (0, -model_score),
        (1, 0) if patch_lines is None else (0, patch_lines),
        candidate.id,
    )


def _display_key(candidate: Candidate, votes: dict[str, int]) -> list:
    """A JSON-friendly rendering of the metrics that produced the ordering."""

    return [
        _proven_count(candidate),
        candidate.independent,
        candidate.regressions,
        votes.get(candidate.id, 0),
        _finite_score(candidate.model_score),
        candidate.patch_lines,
        candidate.id,
    ]


def _why(current: tuple, following: tuple | None) -> str:
    """Name the first key component that separated this candidate from the next."""

    if following is None:
        return "no later candidate to separate from"
    for index, label in enumerate(_KEY_LABELS):
        if current[index] != following[index]:
            if index == len(_KEY_LABELS) - 1:
                return "tie broken by id"
            return f"{label} separates it from the next candidate"
    return "tie broken by id"


def rank(candidates, *, matrix: dict[str, dict[str, str]] | None = None) -> dict:
    """Drop REFUTED candidates, order the rest, and decide publish/withhold/none."""

    ranked_candidates: list[Candidate] = []
    dropped: list[dict[str, str]] = []
    for candidate in candidates:
        refuted = sorted(name for name, value in candidate.levels.items() if value == REFUTED)
        if refuted:
            dropped.append(
                {"id": candidate.id, "reason": f"level {', '.join(refuted)} is REFUTED"}
            )
        else:
            ranked_candidates.append(candidate)
    dropped.sort(key=lambda entry: entry["id"])

    ids = [candidate.id for candidate in ranked_candidates]
    if matrix is None:
        votes = {cid: 0 for cid in ids}
        discriminating_tests = 0
        distinguishability: float | None = None
    else:
        votes, discriminating_tests = _discrimination(matrix, ids)
        total_tests = len(matrix) if isinstance(matrix, dict) else 0
        distinguishability = (discriminating_tests / total_tests) if total_tests else 0.0

    ordered = sorted(ranked_candidates, key=lambda candidate: _sort_key(candidate, votes))
    sort_keys = [_sort_key(candidate, votes) for candidate in ordered]

    ranked: list[dict] = []
    for index, candidate in enumerate(ordered):
        following = sort_keys[index + 1] if index + 1 < len(sort_keys) else None
        ranked.append(
            {
                "id": candidate.id,
                "key": _display_key(candidate, votes),
                "why": _why(sort_keys[index], following),
            }
        )

    winner = ordered[0] if ordered else None
    if winner is None:
        decision = "none"
    else:
        required = required_levels(winner)
        fully_proven = bool(required) and all(
            winner.levels.get(name) == PROVEN for name in required
        )
        decision = "publish" if fully_proven else "withhold"

    return {
        "schema": SCHEMA,
        "decision": decision,
        "winner": winner.id if winner is not None else None,
        "ranked": ranked,
        "dropped": dropped,
        "discriminating_tests": discriminating_tests,
        "distinguishability": distinguishability,
    }


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------

_EXIT_CODES = {"publish": 0, "withhold": 3, "none": 1}


def main(argv: list[str] | None = None) -> int:
    """Entry point for ``python -m mini_ork.verify.select``."""

    parser = argparse.ArgumentParser(
        prog="mini_ork.verify.select",
        description=(
            "Rank candidate patch run directories execution-first, dropping any "
            "candidate with a REFUTED level. Exit 0 publish, 3 withhold, 1 none, "
            "2 usage error."
        ),
    )
    parser.add_argument(
        "--candidate",
        action="append",
        required=True,
        metavar="DIR",
        help="a candidate run directory (repeat for each candidate)",
    )
    parser.add_argument(
        "--matrix",
        metavar="FILE",
        default=None,
        help="JSON pass/fail matrix: {test_id: {candidate_id: status}}",
    )
    parser.add_argument(
        "--out",
        metavar="FILE",
        default=None,
        help="also write the result document to FILE",
    )
    args = parser.parse_args(argv)

    matrix = None
    if args.matrix is not None:
        matrix = read_tolerant_json(args.matrix)
        if not isinstance(matrix, dict):
            parser.error(f"matrix file is not a JSON object: {args.matrix}")

    # A candidate directory that cannot be read is a usage error, not an
    # evidence-less candidate: ranking a typo as empty could let it "win" an
    # all-REFUTED field and turn a should-be-none (exit 1) into withhold
    # (exit 3). Duplicate ids are refused for the same reason -- they collide
    # in the votes and matrix lookup, making the winner ambiguous.
    seen: dict[str, str] = {}
    for directory in args.candidate:
        if not os.path.isdir(directory):
            parser.error(f"--candidate is not a directory: {directory}")
        cid = os.path.basename(os.path.normpath(directory))
        if cid in seen:
            parser.error(
                f"duplicate candidate id {cid!r}: {seen[cid]} and {directory}"
            )
        seen[cid] = directory

    candidates = [load_candidate(directory) for directory in args.candidate]
    result = rank(candidates, matrix=matrix)

    # ``allow_nan=False`` keeps the emitted document valid JSON even if a
    # future field ever carries a non-finite float.
    payload = json.dumps(result, indent=2, allow_nan=False)
    print(payload)
    if args.out:
        try:
            with open(args.out, "w", encoding="utf-8") as handle:
                handle.write(payload + "\n")
        except OSError as exc:
            parser.error(f"cannot write --out file {args.out}: {exc}")

    return _EXIT_CODES[result["decision"]]


if __name__ == "__main__":
    sys.exit(main())

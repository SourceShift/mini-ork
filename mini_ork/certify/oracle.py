"""ASSAY — the solve-time oracle. Does this patch ACTUALLY fix the bug?

Crucible tells you what the code did. Assay tells you what it MEANS.
(The crucible melts the ore; the assay determines what the metal actually is.)

Four terms, each defending an attack the literature documents:

  1. PoC+          a reproduction test that asserts the EXPECTED OUTPUT the reporter
                   stated — and that FAILS ON BASE FOR THE REASON THE ISSUE DESCRIBES.
                   A crash-only PoC passes symptom-suppressing patches: 42.3% false
                   discovery (arXiv 2603.06858). A merely-red test is worse still —
                   ours were red because they were BROKEN (4 of 5 failed on the gold
                   patch too).
  2. DELTA GATE    the probe must go red -> green.                            (PR #170)
  3. METAMORPHIC   the same property must hold across perturbed inputs, so a patch that
     AMPLIFICATION special-cases the reported input is filtered out. A single execution
                   test is an extensional verifier and IS gamed: ~73.6% shortcut rates,
                   worsening with compute (arXiv 2604.15149). THIS IS THE ONLY TERM THAT
                   CAN CATCH A PATCH WHICH PASSES THE TEST AND IS STILL WRONG.
  4. ABSTAIN       if any term cannot be established -> UNVERIFIED. Never "pass".
                   This is what kills false-completion.

EVERY GENERATED TEST IS ITSELF VALIDATED BEFORE IT IS ALLOWED TO JUDGE.
That is the lesson that produced this file. A probe is evidence only if it fails on the
buggy code for the RIGHT REASON; an invariant is evidence only if it is about the bug.
Skip that and you are not measuring the patch — you are measuring your test generator.

Verdicts: PROVEN | REFUTED | UNVERIFIED   (never a bare "pass")

This module also exposes `replay_check` — the verifier-side twin of the oracle's private
delta gate. Same shape on purpose, so a downstream consumer that already understands
"abstain" for the LLM path reads zero new code for the shell-test path. The caller
owns the base worktree; the helper only consumes the path it's given.
"""
from __future__ import annotations

import os
import re
import subprocess
import tempfile
from collections.abc import Callable, Mapping
from pathlib import Path

from mini_ork.certify import differential
from mini_ork.certify import discrimination
from mini_ork.certify import evidence
from mini_ork.certify import hidden_checks
from mini_ork.certify import invariants as mr
from mini_ork.certify import probe as poc_plus
from mini_ork.certify import relations
from mini_ork.certify.context import CodeContext
from mini_ork.certify.test_results import (
    _SUITE_LOAD_FAILURE_SUFFIX,
    augment_for_results,
    detect_runners,
    parse_log_results,
    parse_results_dir,
)
from mini_ork.certify.verdict import (
    PROVEN,
    REFUTED,
    UNVERIFIED,
    Verdict,
)
from mini_ork.runtime import ExecOutcome
from mini_ork.verify.test_env import scrubbed_test_env


# A `runner` exposes the same seam mini_ork.runtime.Crucible does: `.up: bool` and
# `.run_test(src: str, patch: str = "") -> ExecOutcome`. The oracle does NOT construct
# one; the oracle consumes it. That keeps the oracle runtime-agnostic (subprocess,
# prime, mock) and decoupled from any specific backend.
Runner = object

# A `dispatch` is a `Callable[[str], str]` (prompt -> text). The default routes through
# the worker lane via mini_ork.certify.llm.default_dispatch; callers can inject a fake
# to keep the oracle hermetic under unit tests.
DispatchFn = Callable[[str], str]


def _default_dispatch() -> DispatchFn:
    from mini_ork.certify.llm import default_dispatch

    return default_dispatch


# ── Delta-gate replay helper (verifier-side twin of the oracle's delta gate) ──
# Pytest -v output looks like:
#   tests/test_mod.py::test_add PASSED                              [ 50%]
#   ERROR tests/test_mod.py - ImportError: ...                     [100%]
# Match both shapes so a collection error on the base still counts as a
# failure for the overlap test (rather than vanishing into "no overlap").
_TEST_RESULT_RE = re.compile(
    r"(?P<id>(?:\S+::\S+|\S+\.py))\s+(?P<status>PASSED|FAILED|ERROR|SKIPPED)\b"
)

#: Suite-load failure id suffix (imported from test_results.py — the single
#: source of truth). A test id that ends with this failed because its suite
#: could not load — collection/load error, i.e. weak fail-to-pass evidence,
#: not a real failing assertion.


#: pytest's quiet flags, as whole words. `-q` and `-v` are ADDITIVE
#: (`-q` is -1, `-v` is +1), so `pytest -q` plus our injected `-v` still nets
#: to default verbosity and emits the progress line plus the
#: `FAILED <id> - <reason>` short summary — neither matches _TEST_RESULT_RE,
#: which puts the id BEFORE the status.
_PYTEST_QUIET_RE = re.compile(r"(?<!\S)(?:-q+|--quiet)(?!\S)")


def _ensure_pytest_verbose(cmd: str) -> str:
    """Insert `-v --tb=no` into a pytest command, dropping any quiet flags.

    Non-pytest commands are returned unchanged; the caller is responsible
    for skipping the replay when the test runner cannot produce per-test
    output. We auto-augment so most callers don't have to think about it.

    Quiet flags must be removed rather than merely out-voted, because the
    runner's verbosity is the sum of its flags: leaving `-q` in place makes the
    augmentation a no-op, the base side parses to zero tests, and the
    `base_rc != 0 and not (base_pass or base_fail)` guard then reports a
    genuinely red baseline as "could not run" — so no delta is minted and the
    publisher abstains on an unproven `target` level.
    """
    if "pytest" not in cmd:
        return cmd
    cmd = _PYTEST_QUIET_RE.sub("", cmd)
    if re.search(r"(?:^|\s)(?:-v\b|--verbose\b)", cmd):
        return cmd
    return re.sub(r"\bpytest\b", "pytest -v --tb=no", cmd, count=1)


def _tail(text: str, n: int) -> str:
    """Return the last `n` characters of `text`; `""` for non-strings.

    Used to surface the most-specific failure text on a kept invariant
    without bloating the certificate with full pytest tracebacks.
    """
    return text[-n:] if isinstance(text, str) else ""


def _failure_signature(output: str) -> str | None:
    """First pytest `E ` line of `output`, normalised.

    Returns the body of the first line that starts with literal ``E ``
    (E plus a single space — pytest's assertion/exception marker), with the
    leading ``E`` and surrounding whitespace stripped and internal runs of
    whitespace collapsed to a single space. ``None`` when ``output`` has no
    such line — the caller treats a missing signature as "cannot tell" and
    falls back to the conservative broken count.
    """
    if not isinstance(output, str):
        return None
    for line in output.splitlines():
        if not line.startswith("E "):
            continue
        body = line[2:]
        collapsed = re.sub(r"\s+", " ", body).strip()
        return collapsed or None
    return None


# ── opaque replay fallback ───────────────────────────────────────────────────
#
# Not every project runs pytest or jest. A wrapper script (`./test-v2.sh`),
# `make test`, `go test ./...`, `cargo test` — none have a per-test adapter, and
# refusing all of them made the replay instrument unusable outside the two
# adapter runners (the reported defect: a jest wrapper exited 0 on the candidate
# and the replay still said "unverified"). The fallback judges by exit code,
# guarded by two proofs described in :func:`_opaque_delta`.

# Exit codes that mean the process never reached the test runner at all:
# 126 = found but not executable, 127 = command not found, 77 = the jest-guard
# convention for "refused to start under load". A baseline that could not run is
# NOT a red baseline, so no delta may be minted against it.
_UNRUNNABLE_RC = frozenset({"126", "127", "77"})

# Runner-agnostic evidence that tests were actually EXECUTED. Without one of
# these the exit code is unattributable: a stub that exits 0 beats a real red
# base and mints a false PASS.
_RAN_MARKERS = (
    re.compile(r"\bTests:\s"),                            # jest summary
    re.compile(r"\b\d+ (?:passing|pending|failing)\b"),   # mocha/jest
    re.compile(r"\b\d+ passed\b"),                        # pytest/vitest
    re.compile(r"^test result:", re.M),                   # cargo test
    re.compile(r"^(?:ok|FAIL|ok  )\s+\S", re.M),          # go test
    re.compile(r"\bTest Suites:\s"),                      # jest
    re.compile(r"\bRan \d+ test"),                        # django/unittest
)


def _ran_tests(log_path: str) -> bool:
    """True when the log carries a runner-agnostic "tests executed" marker."""
    try:
        text = Path(log_path).read_text(encoding="utf-8", errors="replace")
    except OSError:
        return False
    return any(rx.search(text) for rx in _RAN_MARKERS)


def _opaque_delta(
    *,
    candidate_rc: int,
    base_rc: int,
    candidate_log: str,
    base_log: str,
) -> dict:
    """Judge an adapter-less command by exit code, fail-closed on ambiguity.

    Pass requires ALL of: the candidate exits 0, the base exits non-zero, and
    BOTH logs prove tests actually ran. The both-sides marker requirement is
    load-bearing — the base worktree is a fresh ``git worktree add --detach
    HEAD`` with no ``node_modules``, so a candidate that runs (rc 0) against a
    base that cannot (rc 127) looks exactly like a legitimate delta and would
    mint the very false PASS this instrument exists to prevent.

    A pass carries ``replay["proven_by"] == "exit-code-delta"``: the suite as a
    whole flipped red→green, which is the strongest statement an adapter-less
    runner allows. The level vector reads that key to mark ``target`` PROVEN
    (there is no per-test ``overlap`` list to key on).
    """
    for side, rc in (("candidate", candidate_rc), ("baseline", base_rc)):
        if str(rc) in _UNRUNNABLE_RC:
            return {
                "passed": False,
                "reason": f"{side} could not run (rc={rc}); cannot establish delta",
                "unverified": True, "replay": None, "applicable": True,
            }
    if not (_ran_tests(candidate_log) and _ran_tests(base_log)):
        return {
            "passed": False,
            "reason": "replay supports pytest, jest, vitest, or a results file; "
                      "none produced for this command, and its output carries no "
                      "test-run marker — cannot confirm tests executed",
            "unverified": True, "replay": None, "applicable": False,
        }

    info = {"runner": "opaque", "candidate_rc": candidate_rc, "base_rc": base_rc}
    if candidate_rc == 0 and base_rc != 0:
        return {
            "passed": True,
            "reason": "opaque command: candidate exit 0, base exit non-zero, "
                      "tests ran on both sides",
            "unverified": False, "applicable": True,
            "replay": {**info, "proven_by": "exit-code-delta"},
        }
    return {
        "passed": False,
        "reason": (f"opaque command: no candidate-pass/base-fail delta "
                   f"(candidate rc={candidate_rc}, base rc={base_rc})"),
        "unverified": False, "replay": info, "applicable": True,
    }


FLAKY_ABSTAIN_ENV = "MO_REPLAY_FLAKY_ABSTAIN"


def _flaky_abstain_enabled(environ=None) -> bool:
    """On unless the knob is 0/off/false/no (case-insensitive)."""
    env = os.environ if environ is None else environ
    value = env.get(FLAKY_ABSTAIN_ENV)
    if value is None:
        return True
    return value.strip().lower() not in ("0", "off", "false", "no")


def replay_check(
    cmd: str,
    *,
    base_cwd: str,
    candidate_cwd: str | None = None,
    candidate_log: str | None = None,
    base_log: str | None = None,
) -> dict:
    """Replay `cmd` on a clean base and demand overlap with the candidate.

    Returns a dict::

        {
          "passed":     bool,   # True iff at least one test passed on candidate
                                # AND failed on base
          "reason":     str,    # human-readable
          "unverified": bool,   # True if base state could not be evaluated;
                                # the caller should abstain rather than
                                # pass/fail
          "weak":       bool,   # True when the overlap is weak-only: every
                                # overlapping test failed on base with a
                                # collection/load error, not a real assertion
          "applicable": bool | None,  # False when the replay instrument does
                                      # not apply to this command (no command,
                                      # or a runner with no adapter and no
                                      # results file)
          "replay":     dict | None,
        }

    Where ``replay`` carries ``{candidate_passed, base_failed, overlap,
    weak_overlap, strong_overlap, flaky}`` as sorted lists — the audit trail a
    downstream consumer needs to decide whether to override the verdict. For
    jest/vitest/results-file runs it also carries ``runner``.

    ``weak_overlap`` is the subset of ``overlap`` whose base failure was a
    collection/load error (pytest ``ERROR`` status, or a jest/vitest
    ``<file>::<suite load failure>`` id); ``strong_overlap`` is the rest
    (a real failing assertion). ``flaky`` is the subset of the first-run
    overlap that dropped out of the flake re-run (see below).

    Flake re-run: when the overlap is non-empty and ``MO_REPLAY_FLAKE_RERUN``
    is not ``"0"`` (default on), both sides are run once more with the same
    command. The final overlap is ``(cand_pass₁ ∩ cand_pass₂) ∩
    (base_fail₁ ∩ base_fail₂)``; ids that dropped out land in ``flaky``. If
    the final overlap is empty, the measurement could not settle: the result
    abstains (``unverified=True, flaky_only=True``) rather than refuting the
    patch. An unstable overlap proved nothing — abstention withholds the
    publish and keeps the tree. Set ``MO_REPLAY_FLAKY_ABSTAIN=0`` to restore
    the old ``tests-do-not-exercise-change`` refutation naming the flaky ids.
    There is no re-run when the overlap is empty, so the
    failure path costs nothing extra.

    Outcomes (mapped to the kickoff):

      base-fails / candidate-passes (overlap non-empty)
            → ``passed=True, reason="tests exercise the change (delta-gate overlap)"``
              (``weak=True`` when the overlap is weak-only)

      candidate-passes / nothing-fails-on-base
            → ``passed=False, reason="tests-do-not-exercise-change"``

      base state cannot be evaluated (rc==-1, base uncollectable, no tests
      collected anywhere, or no results file written for a runner with no
      adapter)
            → ``unverified=True`` (the caller abstains, not passes/fails)

    CALLER OWNS THE BASE WORKTREE — this helper only consumes the path it
    is given. Constructing the base (typically `git worktree add --detach
    HEAD <tmp>`) is the caller's responsibility because the caller's repo
    state, branch, and stash hygiene are not ours to manage.
    """
    if not cmd or not cmd.strip():
        return {"passed": False, "reason": "no command", "unverified": True,
                "replay": None, "applicable": False}
    if "pytest" in cmd:
        if not base_cwd or not os.path.isdir(base_cwd):
            return {"passed": False, "reason": f"base cwd not a directory: {base_cwd!r}",
                    "unverified": True, "replay": None}

        augmented = _ensure_pytest_verbose(cmd)
        cand_cwd = candidate_cwd or os.getcwd()
        cand_log = candidate_log or os.path.join(base_cwd, ".replay_candidate.log")
        b_log = base_log or os.path.join(base_cwd, ".replay_base.log")

        def _run(cwd: str, log: str) -> tuple[int, set[str], set[str], set[str]]:
            passed: set[str] = set()
            weak: set[str] = set()
            strong: set[str] = set()
            try:
                with open(log, "wb") as fh:
                    rc = subprocess.run(
                        augmented, shell=True, cwd=cwd, env=scrubbed_test_env(),
                        stdout=fh, stderr=subprocess.STDOUT,
                    ).returncode
            except OSError:
                return -1, passed, weak, strong
            try:
                text = Path(log).read_text(encoding="utf-8", errors="replace")
            except OSError:
                return rc, passed, weak, strong
            for m in _TEST_RESULT_RE.finditer(text):
                tid = m.group("id")
                st = m.group("status")
                if st == "PASSED":
                    passed.add(tid)
                elif st == "ERROR":
                    # Collection/load error → weak fail-to-pass evidence.
                    weak.add(tid)
                elif st == "FAILED":
                    # A real failing assertion → strong evidence.
                    strong.add(tid)
            return rc, passed, weak, strong

        _, cand_pass_1, _, _ = _run(cand_cwd, cand_log)
        base_rc, base_pass_1, base_weak_1, base_strong_1 = _run(base_cwd, b_log)
        base_fail_1 = base_weak_1 | base_strong_1

        if base_rc == -1:
            return {"passed": False, "reason": "base state could not be evaluated",
                    "unverified": True, "replay": None}
        if base_rc != 0 and not (base_pass_1 or base_fail_1):
            # rc!=0 AND no per-test lines parsed → pytest could not collect or
            # run. We cannot claim the base "passes" or "fails" by test, so we
            # abstain rather than silently fail or pass.
            return {
                "passed": False,
                "reason": f"base could not run (rc={base_rc}); cannot establish delta",
                "unverified": True,
                "replay": None,
            }
        total = len(cand_pass_1) + len(base_pass_1) + len(base_fail_1)
        if total == 0:
            return {"passed": False, "reason": "no tests collected; cannot establish delta",
                    "unverified": True, "replay": None}

        overlap_1 = cand_pass_1 & base_fail_1
        cand_pass = cand_pass_1
        base_fail = base_fail_1
        flaky: list[str] = []
        if overlap_1 and os.environ.get("MO_REPLAY_FLAKE_RERUN", "1") != "0":
            # Flake re-run: both sides once more with the same command, and keep
            # only the tests that were stable on both runs. Deterministic runners
            # produce identical sets, so this is a no-op for them.
            cand_rc_2, cand_pass_2, cand_weak_2, cand_strong_2 = _run(cand_cwd, cand_log + ".2")
            base_rc_2, base_pass_2, base_weak_2, base_strong_2 = _run(base_cwd, b_log + ".2")
            if (cand_rc_2 == -1 or not (cand_pass_2 or cand_weak_2 or cand_strong_2)
                    or base_rc_2 == -1 or not (base_pass_2 or base_weak_2 or base_strong_2)):
                # The re-run itself could not produce outcomes (an infra hiccup,
                # not a test result). Abstain, exactly as an unrunnable first run
                # does, rather than calling the overlap flaky and failing the patch.
                return {"passed": False,
                        "reason": "flake re-run could not run; cannot confirm the overlap",
                        "unverified": True, "replay": None}
            cand_pass = cand_pass_1 & cand_pass_2
            base_fail = base_fail_1 & (base_weak_2 | base_strong_2)
            flaky = sorted(overlap_1 - (cand_pass & base_fail))

        overlap = cand_pass & base_fail
        weak_overlap = sorted(overlap & base_weak_1)
        strong_overlap = sorted(overlap & base_strong_1)

        info = {
            "candidate_passed": sorted(cand_pass),
            "base_failed": sorted(base_fail),
            "overlap": sorted(overlap),
            "weak_overlap": weak_overlap,
            "strong_overlap": strong_overlap,
            "flaky": flaky,
        }

        if overlap:
            return {
                "passed": True,
                "reason": "tests exercise the change (delta-gate overlap)",
                "unverified": False,
                "weak": not strong_overlap,
                "replay": info,
            }
        if flaky and _flaky_abstain_enabled():
            return {
                "passed": False,
                "reason": "flaky overlap: no fail-to-pass test was stable across the "
                          f"flake re-run (flaky: {', '.join(flaky)})",
                "unverified": True,
                "flaky_only": True,
                "replay": info,
            }
        reason = "tests-do-not-exercise-change"
        if flaky:
            reason = f"tests-do-not-exercise-change (flaky: {', '.join(flaky)})"
        return {
            "passed": False,
            "reason": reason,
            "unverified": False,
            "replay": info,
        }

    # ── jest / vitest / go / cargo / results-file adapters ────────────────
    # pytest is handled above. Anything else runs through the structured path:
    # augment jest/vitest so they write a results file (and `go test` with
    # `-json` so it emits its event stream), and export
    # MINI_ORK_TEST_RESULTS_DIR so a gate script can write jest-JSON or JUnit
    # XML to the same place. Commands with no adapter and no results file fall
    # through to the opaque exit-code instrument.
    if not base_cwd or not os.path.isdir(base_cwd):
        return {"passed": False, "reason": f"base cwd not a directory: {base_cwd!r}",
                "unverified": True, "replay": None}

    cand_cwd = candidate_cwd or os.getcwd()
    cand_log = candidate_log or os.path.join(base_cwd, ".replay_candidate.log")
    b_log = base_log or os.path.join(base_cwd, ".replay_base.log")

    runners = detect_runners(cmd)
    if "jest" in runners:
        runner = "jest"
    elif "vitest" in runners:
        runner = "vitest"
    elif "go" in runners:
        runner = "go"
    elif "cargo" in runners:
        runner = "cargo"
    else:
        runner = "results-file"

    def _run_once(cand_cwd: str, cand_log: str, base_cwd: str, b_log: str):
        """Run both sides once; returns ``(base_rc, cand_res, base_res)``."""
        with tempfile.TemporaryDirectory(prefix="replay-results-") as tmp:
            cand_res_dir = os.path.join(tmp, "candidate")
            base_res_dir = os.path.join(tmp, "base")
            os.makedirs(cand_res_dir, exist_ok=True)
            os.makedirs(base_res_dir, exist_ok=True)

            def _run_structured(
                cwd: str, log: str, res_dir: str
            ) -> tuple[int, tuple[set[str], set[str]] | None]:
                augmented, _ = augment_for_results(cmd, res_dir)
                env = scrubbed_test_env()
                env["MINI_ORK_TEST_RESULTS_DIR"] = res_dir
                try:
                    with open(log, "wb") as fh:
                        rc = subprocess.run(
                            augmented, shell=True, cwd=cwd, env=env,
                            stdout=fh, stderr=subprocess.STDOUT,
                        ).returncode
                except OSError:
                    return -1, None
                res = parse_results_dir(res_dir, cwd)
                if res is None and runner in ("go", "cargo"):
                    # These runners have no output-file flag: their structured
                    # event stream IS stdout, which the run above captured to
                    # the log. Parse it back so the delta gate gets per-test
                    # ids instead of degrading to the exit-code instrument.
                    try:
                        text = Path(log).read_text(encoding="utf-8", errors="replace")
                    except OSError:
                        return rc, None
                    res = parse_log_results(text, cwd, runner)
                return rc, res

            cand_rc, cand_res = _run_structured(cand_cwd, cand_log, cand_res_dir)
            base_rc, base_res = _run_structured(base_cwd, b_log, base_res_dir)
            return cand_rc, base_rc, cand_res, base_res

    cand_rc, base_rc, cand_res, base_res = _run_once(
        cand_cwd, cand_log, base_cwd, b_log
    )

    if base_rc == -1:
        return {"passed": False, "reason": "base state could not be evaluated",
                "unverified": True, "replay": None}
    if cand_res is None:
        # No adapter matched and no results file was written — but the command
        # may still be replayable as an opaque exit-code instrument (a wrapper
        # script, `make test`, `go test ./...`). Refusing every such command is
        # the reported defect; `_opaque_delta` judges it fail-closed. The runs
        # already happened above (augment_for_results is a no-op for a command
        # with no adapter), so reuse their exit codes and logs rather than
        # re-running the suite twice more.
        return _opaque_delta(
            candidate_rc=cand_rc, base_rc=base_rc,
            candidate_log=cand_log, base_log=b_log,
        )
    if base_res is None:
        return {
            "passed": False,
            "reason": f"base could not run (rc={base_rc}); cannot establish delta",
            "unverified": True,
            "replay": None,
        }

    cand_pass_1, _ = cand_res
    base_pass_1, base_fail_1 = base_res
    base_weak_1 = {i for i in base_fail_1 if i.endswith(_SUITE_LOAD_FAILURE_SUFFIX)}
    base_strong_1 = base_fail_1 - base_weak_1
    total = len(cand_pass_1) + len(base_pass_1) + len(base_fail_1)
    if total == 0:
        return {"passed": False, "reason": "no tests collected; cannot establish delta",
                "unverified": True, "replay": None}

    overlap_1 = cand_pass_1 & base_fail_1
    cand_pass = cand_pass_1
    base_fail = base_fail_1
    flaky: list[str] = []
    if overlap_1 and os.environ.get("MO_REPLAY_FLAKE_RERUN", "1") != "0":
        # Flake re-run: both sides once more with the same command; keep only
        # the tests stable on both runs. Deterministic runners are a no-op.
        _, _, cand_res_2, base_res_2 = _run_once(
            cand_cwd, cand_log + ".2", base_cwd, b_log + ".2"
        )
        if cand_res_2 is None or base_res_2 is None:
            # The re-run produced no parsable results (infra hiccup): abstain
            # like an unrunnable first run, never label the overlap flaky.
            return {"passed": False,
                    "reason": "flake re-run could not run; cannot confirm the overlap",
                    "unverified": True, "replay": None}
        cand_pass_2 = cand_res_2[0]
        base_fail_2 = base_res_2[1]
        cand_pass = cand_pass_1 & cand_pass_2
        base_fail = base_fail_1 & base_fail_2
        flaky = sorted(overlap_1 - (cand_pass & base_fail))

    overlap = cand_pass & base_fail
    weak_overlap = sorted(overlap & base_weak_1)
    strong_overlap = sorted(overlap & base_strong_1)

    info = {
        "candidate_passed": sorted(cand_pass),
        "base_failed": sorted(base_fail),
        "overlap": sorted(overlap),
        "weak_overlap": weak_overlap,
        "strong_overlap": strong_overlap,
        "flaky": flaky,
        "runner": runner,
    }

    if overlap:
        return {
            "passed": True,
            "reason": "tests exercise the change (delta-gate overlap)",
            "unverified": False,
            "weak": not strong_overlap,
            "replay": info,
        }
    if flaky and _flaky_abstain_enabled():
        return {
            "passed": False,
            "reason": "flaky overlap: no fail-to-pass test was stable across the "
                      f"flake re-run (flaky: {', '.join(flaky)})",
            "unverified": True,
            "flaky_only": True,
            "replay": info,
        }
    reason = "tests-do-not-exercise-change"
    if flaky:
        reason = f"tests-do-not-exercise-change (flaky: {', '.join(flaky)})"
    return {
        "passed": False,
        "reason": reason,
        "unverified": False,
        "replay": info,
    }


def _usable_candidates(raw) -> list[discrimination.Candidate]:
    """Coerce a candidate pool into `Candidate`s, skipping malformed entries.

    Accepts `Candidate`-like objects (attributes ``patch``/``correct``) and
    mappings (``{"patch": ..., "correct": ...}``) so a caller can pass a corpus
    manifest as plain JSON without importing the dataclass. Anything else —
    ``None``, numbers, strings, a mapping missing either key, a non-bool
    ``correct`` — is skipped, never raised on: a malformed pool entry is a
    caller bug, not a reason to crash a judgement.
    """
    usable: list[discrimination.Candidate] = []
    for entry in raw or []:
        if isinstance(entry, Mapping):
            patch, correct = entry.get("patch"), entry.get("correct")
        else:
            patch = getattr(entry, "patch", None)
            correct = getattr(entry, "correct", None)
        if not isinstance(patch, str) or not patch.strip():
            continue
        if not isinstance(correct, bool):
            continue
        usable.append(discrimination.Candidate(patch=patch, correct=correct))
    return usable


# ── Oracle judge ─────────────────────────────────────────────────────────────
def judge(
    issue: str,
    patch: str,
    *,
    runner,
    mr_n: int = 4,
    gold: str | None = None,
    poc: str | None = None,
    dispatch: DispatchFn | None = None,
    context: CodeContext | None = None,
    candidates: list | None = None,
    run_id: str | None = None,
) -> Verdict:
    """Judge `patch`. Nothing here reads `gold` — it is used only to LABEL the invariants
    for measurement, never to decide. Pass gold=None in production.

    `poc` lets a caller supply an ALREADY-VALIDATED reproduction test. Building it is
    stochastic, so re-rolling it here would (a) waste the work a caller already did and
    (b) let a flaky empty generation abstain on a patch that a good probe would have
    judged — depressing recall for no gain. When supplied, we trust it (the caller
    validated it against gold at corpus-construction time).

    `runner` is duck-typed (`.up`, `.run_test`). It is owned by the caller — the oracle
    never constructs one. `dispatch` is duck-typed too (prompt -> text). Both are
    injectable so tests can run hermetically.

    `context` (optional) carries the BASE source of the changed .py files plus the
    importable module names of those files. When supplied, probe.build and invariants.build
    prompt the model with the BASE source AND structurally reject any candidate that does
    not import the code under test. SWE-bench-style callers omit `context` and the engine
    behaves exactly as before.

    `candidates` (optional) is a pool of known-correct/known-bad patches
    (`Candidate`-like objects or `{"patch", "correct"}` mappings). When supplied
    and `MO_ASSAY_DISCRIMINATION` is on, a would-be PROVEN is re-examined: a
    reproduction test that cannot separate the two classes is a defect in the
    EVIDENCE, so PROVEN is withheld (downgraded to UNVERIFIED). The term can
    never create PROVEN and never returns REFUTED. Omitted/disabled, the
    judgement is byte-identical to before.

    `run_id` (optional) is the reproducible key material for the hidden-check
    layer (`MO_ASSAY_HIDDEN`, default on). When a caller SUPPLIES the PoC, the
    oracle regenerates behaviour-neutral, identity-renamed variants of it and
    runs them against the same patch: a variant failure is REFUTED (the patch
    depends on the visible test's identity), while a harness failure is
    `unmeasured` and never refutes. A PoC built inside judge() is generated
    after the patch was authored, so the implementer could not have
    special-cased its identity -- the layer does not run there.
    """
    d_fn = dispatch or _default_dispatch()

    if not patch.strip():
        return Verdict(UNVERIFIED, "no patch")

    # ── runner readiness ────────────────────────────────────────────────────
    # The oracle never constructs a Crucible; it consumes a runner the caller owns.
    # A runner that is not up is a harness fact, not a patch verdict — UNVERIFIED
    # makes the failure observable instead of silently degrading to "no patch".
    if not getattr(runner, "up", False):
        return Verdict(UNVERIFIED, "runner unavailable")

    # ── Term 1: a PoC+ that reproduces the REPORTED failure ─────────────────
    poc_src = poc
    if poc_src is None:
        poc_src, why = poc_plus.build(
            issue, lambda s: runner.run_test(s),
            dispatch=d_fn, context=context,
        )
        if not poc_src:
            return Verdict(UNVERIFIED, f"no trustworthy reproduction test: {why}")

    # ── Term 2: the delta gate ──────────────────────────────────────────────
    post: ExecOutcome = runner.run_test(poc_src, patch=patch)
    if post.status == "apply_fail":
        return Verdict(REFUTED, "patch does not apply", poc_plus=poc_src)
    # A broken probe measured nothing, so it cannot refute the patch. The flag
    # matters as much as the status word: a runner whose spec raised during
    # collection reports ``failed`` plus ``meta['test_defect']``, and without
    # this check the judge would blame the patch for the harness's own defect.
    broken = evidence.broken_probe(post)
    if broken is not None:
        return Verdict(UNVERIFIED, f"the probe broke on the patched code ({post.exc or broken}) — cannot judge",
                       poc_plus=poc_src)
    if post.status != "passed":
        return Verdict(REFUTED,
                       f"the reported bug still reproduces after the patch ({post.status}/{post.exc})",
                       poc_plus=poc_src)
    # A pass is proof only when the outcome's own fields corroborate it. An
    # incoherent pass is a harness fact — abstain, never blame the patch.
    incoherent = evidence.defect(post)
    if incoherent is not None:
        return Verdict(UNVERIFIED, f"{incoherent} — cannot judge", poc_plus=poc_src)

    # ── Term 2.5: hidden regenerable ground truth ───────────────────────────
    # The visible reproduction test can be special-cased by identity (function
    # or class name) across retries. When the caller supplied a pre-validated
    # PoC, regenerate behaviour-neutral, identity-renamed variants of THAT PoC
    # and run them against the same patch. The variants assert exactly what the
    # visible PoC asserts, so a variant failure is evidence against the patch;
    # a harness failure (error/test_defect/apply_fail/no_run) is unmeasured and
    # NEVER refutes.
    #
    # The layer is gated on a caller-supplied PoC: a PoC built inside judge()
    # is generated after the patch was authored, so the implementer could not
    # have special-cased its identity -- the attack this term exists for does
    # not exist there.
    hidden_detail: dict | None = None
    hidden_note = ""
    if poc is not None and hidden_checks.enabled():
        trials = hidden_checks.trials_from_env()
        try:
            plan = hidden_checks.plan_for(run_id=run_id, patch=patch, trials=trials)
        except hidden_checks.HiddenCheckUnconfigured as exc:
            # No secret and no explicit opt-in: the layer FAILS CLOSED rather
            # than deriving a key the implementer could predict. Record WHY it
            # did not run and continue; this is verdict-equivalent to a
            # disabled layer — no trial, never REFUTES, never creates PROVEN.
            hidden_detail = {
                "state": "unconfigured",
                "reason": str(exc),
                "trials": 0,
                "measured": 0,
            }
            hidden_note = "hidden_checks=unconfigured"
        else:
            measured = 0
            unmeasured = 0
            for i in range(trials):
                variant = hidden_checks.apply_variant(poc_src, seed=plan.seed, index=i)
                if variant == poc_src:
                    # No top-level test identifier: nothing was renamed, so this
                    # "variant" is the visible PoC and measures nothing hidden.
                    unmeasured += 1
                    continue
                trial = runner.run_test(variant, patch=patch)
                status = getattr(trial, "status", None)
                if status == "passed":
                    # A trial measures something only if its pass is coherent. An
                    # incoherent pass is unmeasured harness noise, never identity
                    # evidence against the patch.
                    if evidence.defect(trial) is None:
                        measured += 1
                    else:
                        unmeasured += 1
                elif status == "failed":
                    # Same test, different identity: the patch depends on the
                    # identity it was visible under.
                    return Verdict(
                        REFUTED,
                        f"hidden trial {i} failed after the visible reproduction "
                        "passed — the patch depends on the test's identity",
                        poc_plus=poc_src,
                        detail={"hidden_checks": {
                            "commitment": plan.commitment,
                            "trials": trials,
                            "measured": measured,
                            "unmeasured": unmeasured,
                            "key_source": plan.key_source,
                            "failed_trial": i,
                        }},
                    )
                else:
                    # error / test_defect / apply_fail / no_run / malformed: a
                    # fact about the harness, not the patch.
                    unmeasured += 1
            hidden_detail = {
                "commitment": plan.commitment,
                "trials": trials,
                "measured": measured,
                "unmeasured": unmeasured,
                "key_source": plan.key_source,
            }
            if trials and not measured:
                # Every trial was unmeasured: carry the commitment so the audit
                # trail shows the layer ran but could not measure.
                hidden_note = (
                    f"hidden_commitment={plan.commitment} trials={trials} "
                    f"unmeasured={unmeasured}"
                )

    # ── Term 3: metamorphic amplification ───────────────────────────────────
    # The probe is green. That is exactly the state a special-cased patch engineers,
    # so it proves nothing on its own. Now ask whether the fix GENERALISES.
    # build validates informativeness IN the generation loop (each kept invariant fails
    # on base = truly reproduces the bug), retrying with feedback until it has enough.
    # This is the matplotlib-23299 fix: robust for the correct patch AND the cheat.
    cands = mr.build(
        poc_src, issue, patch=patch, n=mr_n,
        base_runner=lambda s: runner.run_test(s),
        dispatch=d_fn,
        context=context,
    )
    if not cands:
        no_cands_reason = ("the probe passes, but no invariant that reproduces the bug could be built "
                           "-> cannot rule out a special-cased patch")
        if hidden_note:
            no_cands_reason = f"{no_cands_reason} ({hidden_note})"
        if relations.enabled() and relations.rescue_enabled():
            rec = relations.check(poc_src, issue, patch, runner=runner,
                                  dispatch=d_fn, context=context, rescue=True)
            rel_detail: dict = {"relations": rec}
            if hidden_detail is not None:
                rel_detail["hidden_checks"] = hidden_detail
            return Verdict(rec["verdict"] or UNVERIFIED,
                           rec["reason"] or no_cands_reason,
                           poc_plus=poc_src, detail=rel_detail)
        no_cands_detail: dict = {}
        if hidden_detail is not None:
            no_cands_detail["hidden_checks"] = hidden_detail
        return Verdict(UNVERIFIED, no_cands_reason, poc_plus=poc_src,
                       detail=no_cands_detail)

    kept, dropped, holds, broken, inconclusive = [], [], 0, 0, 0
    unmeasured = 0
    for name, src in cands:                               # already validated informative
        res = runner.run_test(src, patch=patch)
        hit = res.status == "passed"
        rec = {"mr": name, "on_patch": res.status, "holds": hit, "src": src}
        if hit:
            # A pass counts only when its own fields corroborate it. An
            # incoherent pass is a harness fact: record it as unmeasured and
            # continue WITHOUT a base re-run (a re-run cannot make it coherent).
            incoherent = evidence.defect(res)
            if incoherent is not None:
                rec["holds"] = False
                rec["outcome"] = "unmeasured"
                rec["detail"] = incoherent
                unmeasured += 1
                kept.append(rec)
                continue
            # Passing invariants do not need a base re-run: they hold on the
            # patch and would also hold on base (otherwise mr.build dropped them).
            rec["outcome"] = "holds"
            holds += 1
        else:
            # exc names the exception; output carries the assertion text an auditor needs.
            exc = res.exc if isinstance(getattr(res, "exc", ""), str) else ""
            out = getattr(res, "output", "")
            out = out if isinstance(out, str) else ""
            rec["detail"] = _tail(f"{exc}\n{out}".strip(), 600)
            # Cost note: one extra sandbox test run per failed invariant (the
            # base re-run on the un-patched source to compare signatures).
            # No extra model calls — the signature is a string compare.
            base = runner.run_test(src)                   # no patch — re-run on base
            sig_patch = _failure_signature(out)
            base_out = getattr(base, "output", "")
            base_out_str = base_out if isinstance(base_out, str) else ""
            sig_base = _failure_signature(base_out_str)
            base_exc = base.exc if isinstance(getattr(base, "exc", ""), str) else ""
            # Classify per certify C6: a failing invariant is "broken" only when
            # the patch did not change the failing behaviour (same signature on
            # patch and base — the cheat shape). Otherwise the patch changed the
            # behaviour the invariant tests, so the invariant is "inconclusive":
            # it cannot rule out a correct fix.
            if (base.status == "failed" and res.status == "failed"
                    and sig_patch is not None and sig_patch == sig_base):
                rec["outcome"] = "broken"
                broken += 1
            elif sig_patch is None or sig_base is None:
                # Cannot tell — conservative fallback matches today's behaviour
                # (counts as broken; cannot rule out a cheat).
                rec["outcome"] = "broken"
                broken += 1
            else:
                rec["outcome"] = "inconclusive"
                inconclusive += 1
            rec["base_detail"] = _tail(f"{base_exc}\n{base_out_str}".strip(), 600)
        if gold is not None:                              # MEASUREMENT ONLY — never a decision
            g = runner.run_test(src, patch=gold)
            v_ok, v_why = mr.valid(g)
            rec["valid_on_gold"], rec["gold_says"] = v_ok, v_why
        kept.append(rec)

    n = len(kept)
    n_eff = holds + broken
    # An invariant whose own evidence contradicts itself measured nothing: it
    # must not dilute the pass rate (which would convict the patch for a
    # harness fact) nor pad the denominator. ``denom`` is what the verdict was
    # actually scored on, so ``mr_pass_rate`` and ``mr_n`` stay a matching pair.
    denom = n_eff if unmeasured else n
    rate = (holds / denom) if denom else 0.0
    verdict, reason = mr.score(rate, denom)

    # Asymmetric verdict (certify C6). PROVEN is byte-identical to today's
    # mr.score on (rate, n) — precision cannot move; the change can only turn
    # a REFUTED into an UNVERIFIED (false reject becomes abstention).
    if verdict != PROVEN:
        if n_eff >= 2 and (holds / n_eff) < 0.5:
            # Conclusive evidence says the bug survives; re-format the reason
            # on the conclusive rate and conditionally append the exclusion
            # suffix so the audit trail names the excluded invariants.
            _, ref_reason = mr.score(holds / n_eff, n_eff)
            reason = ref_reason
            if inconclusive > 0:
                reason += f" ({inconclusive} inconclusive invariant(s) excluded)"
            verdict = REFUTED
        elif inconclusive > 0:
            # The patch changed the behaviour the inconclusive invariants
            # test; they cannot judge it. Surface that explicitly so the
            # auditor can rerun them with a corrected expectation.
            reason = (f"{inconclusive} of {n} invariants failed in a way the "
                      f"buggy code did not — the patch changed the behaviour "
                      f"they test, so they cannot judge it; {holds} of {denom} hold")
            verdict = UNVERIFIED
        # else: keep mr.score's UNVERIFIED reason verbatim.

    # Unmeasurable evidence is withhold-only: it can never create PROVEN, and
    # it can never be the reason a patch is convicted — a REFUTED must rest on
    # at least two CONCLUSIVE failures, never on excluding passes we could not
    # read. (Excluding them raises the measured rate, so a REFUTED that only
    # the exclusion produced would be evidence we do not have.)
    if unmeasured:
        conclusive_refutation = n_eff >= 2 and (holds / n_eff) < 0.5
        downgraded = verdict == PROVEN or (verdict == REFUTED and not conclusive_refutation)
        if downgraded:
            verdict = UNVERIFIED
        if downgraded or denom == 0:
            # ``mr.score``'s "no informative invariant could be built" text
            # would blame the probe generator; every invariant here was built,
            # and every one of them claimed a pass its own evidence denied.
            reason = (f"{unmeasured} of {n} invariants claimed passed but their "
                      f"execution evidence was self-contradictory — cannot measure "
                      f"them; {holds} of {denom} measured invariant(s) hold")
        elif verdict == UNVERIFIED:
            reason = f"{reason} ({unmeasured} invariant(s) could not be measured)"

    # ── Term 4: metamorphic relations (veto a would-be PROVEN) ──────────────
    # A special-cased patch passes every invariant yet breaks a relation BETWEEN two
    # executions. This can only turn PROVEN -> REFUTED (it cannot create PROVEN, and it
    # never runs on a would-be REFUTED/UNVERIFIED). Knobs off => no dispatch, no key.
    detail = {"invariants": kept, "dropped": dropped,
              "n_effective": n_eff, "inconclusive": inconclusive,
              "unmeasured": unmeasured}
    if hidden_detail is not None:
        detail["hidden_checks"] = hidden_detail
    proven_before_vetoes = verdict == PROVEN
    if verdict == PROVEN and relations.enabled():
        rec = relations.check(poc_src, issue, patch, runner=runner,
                              dispatch=d_fn, context=context,
                              k=relations.k_from_env())
        detail["relations"] = rec
        if rec["verdict"] == REFUTED:
            verdict = REFUTED
            reason = rec["reason"]
    if proven_before_vetoes and differential.enabled():
        drec = differential.check(poc_src, issue, patch, runner=runner,
                                  dispatch=d_fn, context=context,
                                  n=differential.n_from_env())
        detail["differential"] = drec
        if drec["verdict"] == REFUTED and verdict == PROVEN:
            verdict = REFUTED
            reason = drec["reason"]

    # ── Term 5: discrimination (evidence quality; withhold-only) ────────────
    # The PoC+ was validated against ONE correct patch. A candidate pool with
    # known-correct/known-bad patches asks the missing question: can this test
    # tell them apart? A test that cannot is a defect in the EVIDENCE, not
    # proof against the patch — so the only verdict move allowed here is
    # PROVEN -> UNVERIFIED. It never creates PROVEN and never emits REFUTED.
    if verdict == PROVEN and candidates is not None and discrimination.enabled():
        dres = discrimination.score(poc_src, _usable_candidates(candidates),
                                    runner=runner)
        detail["discrimination"] = {
            "status": dres.status,
            "discrimination": dres.discrimination,
            "correct_accepted": dres.correct_accepted,
            "correct_total": dres.correct_total,
            "incorrect_rejected": dres.incorrect_rejected,
            "incorrect_total": dres.incorrect_total,
            "checks": dres.checks,
            "evidence": dres.evidence,
        }
        if dres.status == discrimination.REFUTED:
            verdict = UNVERIFIED
            reason = f"the reproduction test does not discriminate: {dres.evidence}"

    if hidden_note:
        reason = f"{reason} ({hidden_note})"

    return Verdict(verdict, reason, poc_plus=poc_src,
                   mr_pass_rate=(rate if denom else None), mr_n=denom,
                   detail=detail)


__all__ = ["judge", "replay_check"]
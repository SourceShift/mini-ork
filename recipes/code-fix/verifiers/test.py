#!/usr/bin/env python3
# verifiers/test.py — run the project's test suite and emit structured JSON.
#
# Python port of test.sh (bash-removal WS8). Same rc semantics, env vars, and
# output text.
#
# Gating is BASELINE-RELATIVE (delta), not absolute-green: a patch is judged on
# whether it makes the suite WORSE, not on whether the suite is perfectly green.
# Pre-existing failures and broken test environments (wrong interpreter, shadow
# installs, collection/import errors in untouched code) are NOT the patch's fault
# and must not roll back a correct fix. This mirrors SWE-bench's own
# FAIL_TO_PASS / PASS_TO_PASS semantics and fixes the false-reject that discarded
# correct cheap-model patches (see docs: verifier net-negative diagnosis).
#
# A GREEN SUITE THAT DOESN'T TOUCH THE BUG IS THEATRE (arXiv 2607.28871).
# After a green post-patch run we replay the same command on the pre-patch base
# and require at least one test that PASSED on the candidate to FAIL on the
# base. Reuses `mini_ork.certify.replay_check` so the LLM-judge delta gate
# and the shell-test delta gate share the same shape.
#
# Decision table (post = current patched tree, base = HEAD worktree without patch):
#   post green + overlap with base failures  -> pass  (real fix)
#   post green + nothing fails on base       -> fail  (tests-do-not-exercise-change)
#   post green + base unevaluable            -> unverified (abstain; gate softens)
#   post red,  base ALSO red                 -> per-test decision (see below)
#   post red,  base green                    -> fail  (the patch introduced a regression)
#   post red,  base indeterminate            -> fail  (fall back to absolute)
#
# Red base, per test (post red AND base red):
#   a test passed on base but not on post        -> fail  (regression on a red base)
#   no regression, strict improvement + knob     -> pass  (MO_TEST_CERTIFY_ON_IMPROVEMENT=1)
#   no regression, improvement or equal          -> unverified (red_base_unverified)
#   no per-test outcomes on either side          -> unverified (never a blanket pass)
#
# Exit codes:  0 pass   1 fail   (unverified also exits 0 — abstention, not failure)
#
# Env vars:
#   MINI_ORK_TEST_CMD    explicit command to run (skips auto-detect)
#   MINI_ORK_HOME        path to .mini-ork/ dir (default: .mini-ork)
#   MINI_ORK_RUN_ID      current run id (used in log path)
#   MO_TEST_BASELINE     set to 0 to disable baseline (revert to absolute gating)
#   MO_CODEFIX_REPLAY    set to 0 to disable the delta-gate replay (default ON)
#   MO_FLAKE_REGISTRY    shadow (default) | 1|enforce | 0|off — consult the
#                        per-repo flake registry before accepting a replay pass;
#                        enforce abstains when the whole overlap has flake history
#   MO_FLAKE_REGISTRY_MIN  flaky observations before a test counts (default 1, 1..100)
#   MO_SUITE_ADEQUACY               DEFAULT ON; set to 0 to skip the mutant-kill audit
#   MO_SUITE_ADEQUACY_MAX_MUTANTS   cap on generated mutants (default 12, 1..50)
#   MO_SUITE_ADEQUACY_MIN_SCORE     adequacy threshold (default 0.6, 0..1)
#   MO_SUITE_ADEQUACY_TIMEOUT_S     per-run suite timeout (default 300, >=1)
#   MO_SUITE_ADEQUACY_EARLY_STOP    DEFAULT ON; 0 runs every mutant even after
#                                   the adequacy verdict is settled
#   MO_ALLOW_TEST_CHANGES           set to 1 to disable the test-weakening guard
#   MO_TEST_LEGACY_RED_BASE         set to 1 to restore the old red-base blanket pass
#   MO_TEST_CERTIFY_ON_IMPROVEMENT  set to 1 to certify a strict red-base improvement
#   MO_CODEFIX_CERTIFY              shadow|0|gate, default shadow — run the
#                                   certify relations/differential vetoes in shadow
#   MO_CODEFIX_CERTIFY_LANE_TIMEOUT_S  per-lane-call timeout for those terms (default 90)
#   MO_CODEFIX_CERTIFY_PROBE_TIMEOUT_S per-probe pytest timeout for those terms
#                                   (default 120; a non-numeric value falls back)
#   MO_CODEFIX_CERTIFY_BUDGET_S     total wall budget for the certify pass (default 300)
#   MO_CODEFIX_CERTIFY_PYTHON       interpreter for the certify probe runs
#                                   (default: the verifier's interpreter)
#   MO_SUITE_STRENGTHEN             shadow|0|gate, default shadow — try to
#                                   strengthen an INADEQUATE suite (SWE-ABS)
#   MO_SUITE_STRENGTHEN_MAX_SURVIVORS  survivors to target (default 5, 1..20)
#   MO_SUITE_STRENGTHEN_MAX_TESTS   generated tests to keep (default 3, 1..10)
#   MO_SUITE_STRENGTHEN_TIMEOUT_S   per-run pytest timeout (default 60, >=1)
#   MO_SUITE_STRENGTHEN_BUDGET_S    wall budget for the whole pass (default 240)
#   MO_CHANGED_LINES                shadow (default) | gate | 0|off — after a
#                                   replay PASS, record whether at least one
#                                   overlap test executed a changed statement
#                                   (shadow: record only; gate: levels.py may
#                                   downgrade target to UNVERIFIED)
#   MO_CHANGED_LINES_PYTHON         interpreter that owns coverage+pytest
#                                   (default: this verifier's own sys.executable)
#   MO_CHANGED_LINES_TIMEOUT_S      changed-line measurement timeout (default 300)
#   MO_CODEFIX_CANDIDATE_DIFF         set to 0 to stop recording the exact patch
#                                   this verifier judged (tracked + untracked
#                                   changes, real index untouched) to
#                                   <run_dir>/candidate.diff (default ON)

from __future__ import annotations
import json
import os
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

try:
    # Late import — the verifier must keep working in environments that do
    # not have mini_ork installed (a test fixture that copies just this
    # script, or a code-fix target repo where `mini_ork` is not on sys.path).
    from mini_ork.certify import replay_check as _replay_check
    _REPLAY_AVAILABLE = True
except Exception:                       # pragma: no cover — defensive only
    _replay_check = None                # type: ignore[assignment]
    _REPLAY_AVAILABLE = False

try:
    # Late import — same seam as replay_check above; the verifier must keep
    # working in environments that do not have mini_ork installed.
    from mini_ork.gates import suite_adequacy as _suite_adequacy
except Exception:                       # pragma: no cover — defensive only
    _suite_adequacy = None              # type: ignore[assignment]

try:
    # Late import — the shared verification-knob token parser (stdlib-only).
    # Same seam again: a target repo without mini_ork keeps its verifier.
    from mini_ork.verify import knobs as _knobs
except Exception:                       # pragma: no cover — defensive only
    _knobs = None                       # type: ignore[assignment]

try:
    # Late import — the shadow certify terms (relations ① + differential ②).
    # Same seam again: a target repo without mini_ork keeps its verifier.
    from mini_ork.certify import codefix_terms as _codefix_terms
except Exception:                       # pragma: no cover — defensive only
    _codefix_terms = None               # type: ignore[assignment]

try:
    # Late import — the shadow suite-strengthening pass (SWE-ABS). Same seam:
    # a target repo without mini_ork keeps its verifier.
    from mini_ork.gates import suite_strengthen as _suite_strengthen
except Exception:                       # pragma: no cover — defensive only
    _suite_strengthen = None            # type: ignore[assignment]

try:
    # Late import — the kickoff-authored independent check's sealed reader.
    # Same seam again: a target repo without mini_ork keeps its verifier.
    from mini_ork.verify import security_kickoff as _security_kickoff
except Exception:                       # pragma: no cover — defensive only
    _security_kickoff = None            # type: ignore[assignment]

try:
    # Late import — ⑭ hidden variants, the term that needs an
    # implementer-independent check (codefix_terms runs it). Its availability is
    # checked before the verifier measures a sealed check, so a broken install
    # fails closed instead of silently substituting the implementer's own test.
    from mini_ork.certify import hidden_checks as _hidden_checks
except Exception:                       # pragma: no cover — defensive only
    _hidden_checks = None               # type: ignore[assignment]

try:
    # Late import — same seam as the two above. `scrubbed_test_env` lives
    # outside `mini_ork.verify.__all__`, so it is imported by full subpath.
    from mini_ork.verify.test_env import scrubbed_test_env
except Exception:                       # pragma: no cover — defensive only
    def scrubbed_test_env(environ=None):
        import os as _os
        env = dict(_os.environ if environ is None else environ)
        for k in list(env):
            if (k in {"MINI_ORK_SECRETS", "MINI_ORK_DB", "MINI_ORK_HOME",
                      "MINI_ORK_PROJECT_HOME", "MINI_ORK_RUN_ID", "MINI_ORK_RUN_DIR",
                      "MINI_ORK_PLAN_PATH", "MINI_ORK_AGENTS", "MO_TARGET_CWD"}
                    or k.endswith(("_API_KEY", "_AUTH_TOKEN", "_ACCESS_TOKEN",
                                   "_SECRET", "_SECRET_KEY"))
                    or k.startswith("ANTHROPIC_")
                    or k in {"OPENAI_API_BASE", "OPENAI_BASE_URL"}):
                env.pop(k)
        return env

try:
    # Late import — the jest/vitest/results-file leg of the red-base per-test
    # parse and the early replay-applicability decision; only used when the
    # test command is not pytest.
    from mini_ork.certify.test_results import (
        augment_for_results,
        detect_runners,
        parse_results_dir,
    )
    _TEST_RESULTS_AVAILABLE = True
except Exception:                       # pragma: no cover — defensive only
    augment_for_results = None          # type: ignore[assignment]
    detect_runners = None               # type: ignore[assignment]
    parse_results_dir = None            # type: ignore[assignment]
    _TEST_RESULTS_AVAILABLE = False


try:
    # Same late-import seam: resolve the TARGET repo's package manager rather
    # than guessing from whichever manager is on the engine host's PATH.
    from mini_ork.verify.pm import run_argv, runnable_manager
except Exception:                       # pragma: no cover — defensive only
    def run_argv(root, script, *extra):
        manager = "pnpm" if shutil.which("pnpm") else "npm"
        return [manager, "run", script, *extra]

    def runnable_manager(root="."):
        return "pnpm" if shutil.which("pnpm") else ("npm" if shutil.which("npm") else "")


try:
    # Late import — same seam as replay_check above; the verifier must keep
    # working in environments that do not have mini_ork installed.
    from mini_ork.verify.pm import classify_suite_spawn as _classify_suite_spawn
except Exception:                       # pragma: no cover — defensive only
    _classify_suite_spawn = None        # type: ignore[assignment]


def _child_env(environ=None):
    """Environment for the target repo's test command.

    `scrubbed_test_env()` strips provider credentials and live mini-ork state
    pointers, but PRESERVES every ``MO_*`` knob by contract. The kickoff's
    leak list includes the ``MO_*`` lane keys, so drop those too — a
    target-repo test must not see the operator's lane configuration.
    """
    env = scrubbed_test_env(environ)
    for k in list(env):
        if k.startswith("MO_"):
            env.pop(k)
    return env


MINI_ORK_HOME = os.environ.get("MINI_ORK_HOME", ".mini-ork")
MINI_ORK_RUN_ID = os.environ.get("MINI_ORK_RUN_ID", "unknown-run")
LOG_DIR = os.path.join(MINI_ORK_HOME, "runs", MINI_ORK_RUN_ID)
os.makedirs(LOG_DIR, exist_ok=True)
LOG_PATH = os.path.join(LOG_DIR, "verifier_test.log")
BASE_LOG = os.path.join(LOG_DIR, "verifier_test_baseline.log")
REPLAY_CANDIDATE_LOG = os.path.join(LOG_DIR, "verifier_replay_candidate.log")
REPLAY_BASE_LOG = os.path.join(LOG_DIR, "verifier_replay_base.log")
RED_CANDIDATE_LOG = os.path.join(LOG_DIR, "verifier_red_base_candidate.log")
RED_BASE_LOG = os.path.join(LOG_DIR, "verifier_red_base_base.log")

# Exit codes that mean the process never reached the test runner: 126 (found
# but not executable), 127 (command not found), 77 (the jest-guard convention
# for "refused to start under load"). A baseline with one of these did NOT
# fail — it never ran, so no pass and no regression may be attributed to it.
_UNRUNNABLE_RC = frozenset({"126", "127", "77"})
# The same states, as the output reports them (the rc is often masked by a
# wrapper script that swallows the inner exit code). "binary missing" is a
# target repo's own guard phrasing, and its exit code is 1 — see
# ``_baseline_unrunnable``.
_UNRUNNABLE_LOG_RE = re.compile(
    r"command not found|No such file or directory|not executable"
    r"|\bbinary missing\b|\brefus(?:e|ed)\b|REFUSE:",
    re.IGNORECASE,
)


def _baseline_unrunnable(base_rc: str, base_log: str) -> str | None:
    """A reason string when the baseline never executed its tests.

    ``BASE_RC != 0`` cannot distinguish "the suite ran and was already red"
    from "the suite never started". Both land in the same bucket, and treating
    the second as a red baseline is how a run with ZERO tests executed got
    certified green (a candidate whose ``node_modules`` exists but whose base
    worktree has none: candidate rc=0, base rc=127).

    The log scan returns the line that matched, not just the class. The class
    alone was not enough: a target repo's own guard can exit **1** — none of
    ``_UNRUNNABLE_RC`` — with "local jest binary missing at
    ./node_modules/.bin/jest; run pnpm install before dispatching mini-ork", and
    the resulting "no per-test results on a red base" is what a reviewer read
    next to ``base_rc=1`` before sending the operator to "repair the pre-existing
    failing test suites on main" (run-1792045839-99014, 2026-10-15). The guard's
    own line names the real cause, so it travels with the reason.
    """
    if str(base_rc) in _UNRUNNABLE_RC:
        return f"baseline did not execute tests (rc={base_rc})"
    try:
        with open(base_log, encoding="utf-8", errors="replace") as fh:
            text = fh.read()
    except OSError:
        return None
    match = _UNRUNNABLE_LOG_RE.search(text)
    if not match:
        return None
    start = text.rfind("\n", 0, match.start()) + 1
    end = text.find("\n", match.start())
    line = text[start:end if end != -1 else len(text)]
    return (
        f"baseline did not execute tests (rc={base_rc}; "
        f"its output reports a launch failure: {' '.join(line.split())[:200]})"
    )


def _is_test_path(rel_path: str) -> bool:
    """Whether ``rel_path`` is a test file the replay overlay should carry.

    A test file is any path under a ``tests`` / ``test`` / ``__tests__`` dir
    segment, or a basename matching ``test_*.py`` / ``*_test.py`` /
    ``conftest.py`` / ``*.test.[cm]?[jt]sx?`` / ``*.spec.[cm]?[jt]sx?``.

    The JS/TS patterns matter: the code-fix recipe runs on jest/vitest repos
    whose tests live under ``__tests__/`` as ``*.test.ts`` — a Python-only
    matcher leaves those off the base and the delta gate then refutes every
    "fix + new test" patch on such a repo.
    """
    parts = rel_path.replace("\\", "/").split("/")
    # Compiled bytecode is never test source, however test-shaped its name.
    # Copying it onto the base can hand the base the candidate's own compiled
    # code whenever the pyc's embedded source mtime still matches — the exact
    # state the base-fail delta exists to see (2026-10-17, mo-daytona-e2e-target:
    # `tests/__pycache__/test_calc.cpython-39.pyc` appeared in `overlaid_tests`).
    if "__pycache__" in parts or parts[-1].endswith((".pyc", ".pyo")):
        return False
    for seg in parts[:-1]:
        if seg in ("tests", "test", "__tests__"):
            return True
    base = parts[-1]
    if base == "conftest.py":
        return True
    if base.startswith("test_") and base.endswith(".py"):
        return True
    if base.endswith("_test.py"):
        return True
    if re.search(r"\.(?:test|spec)\.[cm]?[jt]sx?$", base):
        return True
    return False


_HEX_REF_RE = re.compile(r"[0-9a-fA-F]{7,40}")


def _run_dir_ref() -> str:
    """This run's ``pre-implementer-ref`` — the true pre-patch commit — or "".

    Mirrors ``recipes/code-fix/verifiers/typecheck.py:_run_dir_ref``. The
    code-fix implementer may COMMIT its change; by verify time ``HEAD`` then
    already contains the change under test, so a base built from ``HEAD`` is
    the candidate itself and the delta gate refutes every patch with
    ``tests-do-not-exercise-change``. The run dir's pre-implementer snapshot
    (written by ``execute.py`` before the implementer edits) is the baseline
    the replay and the red-base judge must both use.

    A garbage ref must never reach git as a revision argument, so the value is
    validated as a hex object name.
    """
    home = os.environ.get("MINI_ORK_HOME", "").strip()
    run_id = os.environ.get("MINI_ORK_RUN_ID", "").strip()
    if not (home and run_id):
        return ""
    try:
        ref = Path(home, "runs", run_id, "pre-implementer-ref").read_text(
            encoding="utf-8"
        ).strip()
    except OSError:
        return ""
    return ref if _HEX_REF_RE.fullmatch(ref) else ""


def _working_tree_clean(cwd: str) -> bool:
    """True when `git status --porcelain` reports nothing (tracked or not)."""
    proc = subprocess.run(
        ["git", "status", "--porcelain", "--untracked-files=all"],
        cwd=cwd, capture_output=True, text=True,
    )
    return proc.returncode == 0 and not proc.stdout.strip()


def _strict_ancestor(ref: str, cwd: str) -> bool:
    """True when ``ref`` is a STRICT ancestor of HEAD in ``cwd``.

    A strict ancestor means HEAD has advanced past the snapshot — the run's
    work is committed into HEAD, so ``ref`` is the true pre-patch base even if
    the working tree is dirty from a leftover in-scope edit. A `git stash
    create` snapshot is a CHILD of the HEAD it was taken on, never an
    ancestor, so this is False for the "caller staged before the run" hazard.
    """
    if not ref:
        return False
    head = subprocess.run(
        ["git", "rev-parse", "HEAD"], cwd=cwd, capture_output=True, text=True,
    ).stdout.strip()
    if not head or head == ref:
        return False
    proc = subprocess.run(
        ["git", "merge-base", "--is-ancestor", ref, head],
        cwd=cwd, capture_output=True, text=True,
    )
    return proc.returncode == 0


def _run_dir_base_ref() -> str:
    """The base to replay/baseline against, or "" to use HEAD.

    The base must be a commit that does NOT contain the patch. Two recorded
    situations where HEAD is NOT that commit:

    1. The implementer COMMITTED its change and left the tree CLEAN, so HEAD
       already carries the fix (+ tests) and a base built from HEAD is the
       candidate itself.
    2. The run's work reached HEAD by a commit (e.g. a recovery commit) but an
       extra in-scope file is still uncommitted, so the tree is DIRTY while
       HEAD is post-patch. A dirty tree alone is NOT proof that HEAD is
       pre-patch.

    Both are detected by the same fact: the run's `pre-implementer-ref` is a
    STRICT ANCESTOR of HEAD, i.e. HEAD advanced past the snapshot — so the
    snapshot is the pre-patch base. When HEAD has not advanced (``ref ==
    HEAD``, the ordinary uncommitted-diff case) we return "" and use HEAD.

    `pre-implementer-ref` is written via `git stash create`, so it is NOT
    unconditionally the pre-patch tree (a caller that stages changes before
    the run makes the snapshot carry them). That hazard is excluded here
    without relying on cleanliness: a stash snapshot is a CHILD of HEAD, never
    a strict ancestor, so ``_strict_ancestor`` is False for it.
    """
    ref = _run_dir_ref()
    if not ref:
        return ""
    if _working_tree_clean(os.getcwd()) or _strict_ancestor(ref, os.getcwd()):
        return ref
    return ""


def _candidate_delta_entries(candidate_cwd: str, base_ref: str = "") -> list[tuple[str, str]]:
    """``(status, rel_path)`` for the candidate's changes vs the base.

    Working-tree changes come from `git status --porcelain` (modified / added /
    deleted / untracked). When ``base_ref`` is given, the COMMITTED delta
    ``base_ref..HEAD`` is added too: an implementer that commits its change
    leaves a clean `git status`, so a porcelain scan alone would miss every
    test file it committed. Paths are deduped (the working-tree entry wins).
    """
    entries: list[tuple[str, str]] = []
    seen: set[str] = set()

    proc = subprocess.run(
        ["git", "status", "--porcelain", "-z", "--untracked-files=all"],
        cwd=candidate_cwd, capture_output=True, text=True,
    )
    if proc.returncode == 0:
        # `-z` NUL-separates entries and prints pathnames verbatim (no
        # C-quoting), so a path with spaces/quotes/non-ASCII survives the
        # round-trip. The old line-split parser kept git's literal double
        # quotes, so every such test file was silently never overlaid. A
        # rename is `XY <new>\0<old>\0`: the new path is the entry itself and
        # the old path is the following field, which we skip.
        fields = [f for f in proc.stdout.split("\0") if f]
        i = 0
        while i < len(fields):
            entry = fields[i]
            i += 1
            if len(entry) < 4:
                continue
            status, rel_path = entry[:2], entry[3:]
            if "R" in status or "C" in status:
                if i < len(fields):
                    i += 1  # skip the rename source (old path)
            # Skip ignored files (status `!!`) and empties.
            if not rel_path or status == "!!" or rel_path in seen:
                continue
            seen.add(rel_path)
            entries.append((status, rel_path))

    if base_ref:
        # `--no-renames` so a rename is an explicit A + D pair, not an
        # unparsed `R100 old\tnew`. `base_ref..HEAD` is the committed part
        # only; the porcelain scan above already owns the working tree.
        dproc = subprocess.run(
            ["git", "diff", "--name-status", "--no-renames", f"{base_ref}..HEAD"],
            cwd=candidate_cwd, capture_output=True, text=True,
        )
        if dproc.returncode == 0:
            for line in dproc.stdout.splitlines():
                parts = line.split("\t")
                if len(parts) < 2:
                    continue
                status, rel_path = parts[0][:1], parts[-1].strip()
                if not rel_path or rel_path in seen:
                    continue
                seen.add(rel_path)
                entries.append((status, rel_path))
    return entries


def _overlay_candidate_tests(base_wt: str, candidate_cwd: str, base_ref: str = "") -> list[str]:
    """Copy the candidate's test files onto the base worktree.

    The change set is `_candidate_delta_entries(candidate_cwd, base_ref)` —
    the working-tree changes plus, when ``base_ref`` is given, the committed
    ``base_ref..HEAD`` delta. Every path matching `_is_test_path` is copied
    candidate → base (with directory creation as needed); deleted ones are
    removed from the base too.

    Returns a sorted list of overlaid (or deleted) relative paths — the
    `overlaid_tests` audit trail the kickoff requires.

    This helper is silent on failure: a missing path or a copy/delete error
    must NOT fail the verifier. The overlay augments the base; the replay
    oracle (replay_check) is the one that decides pass/fail.
    """
    overlaid: list[str] = []
    for status, rel_path in _candidate_delta_entries(candidate_cwd, base_ref):
        if not _is_test_path(rel_path):
            continue

        src = os.path.join(candidate_cwd, rel_path)
        dst = os.path.join(base_wt, rel_path)
        is_deleted = "D" in status

        try:
            if is_deleted:
                if os.path.lexists(dst):
                    os.remove(dst)
                    overlaid.append(rel_path)
            else:
                if os.path.isfile(src):
                    parent = os.path.dirname(dst)
                    if parent:
                        os.makedirs(parent, exist_ok=True)
                    shutil.copy2(src, dst)
                    overlaid.append(rel_path)
        except OSError:
            # Overlay is best-effort; one bad path must not fail the run.
            pass

    return sorted(overlaid)


# Dependency directories `git worktree add` never brings: they are gitignored,
# so the base worktree has the source but no deps and the runner dies before
# executing a test. jest reports a missing module as a *configuration* error
# (`Validation Error: ... cannot be found`) with rc=1 — not one of
# `_UNRUNNABLE_RC`'s shell codes {126,127,77} — so `_opaque_delta` reads the
# base log as "ran no tests" and parks the run UNVERIFIED with a reason that
# names the wrong cause. Measured on the researcher home: 4 code-fix runs in
# 48h (~$30) hit this, every one of them with a *green* candidate suite.
#
# Symlinking (never copying) the candidate's own dep dirs onto the base is the
# same reasoning as the test-file overlay above — the base must be able to run
# the suite or the delta proves nothing. A symlink keeps the disk cost at zero,
# which is why the base gets no `node_modules` in the first place. Caveat: a
# runner that caches *inside* its dep dir (jest's `cacheDirectory`, if
# configured there) writes into the candidate's tree, not the base's.
_DEPENDENCY_DIRS = ("node_modules", ".venv", "venv", "vendor/bundle")


def _link_candidate_dependencies(base_wt: str, candidate_cwd: str) -> list[str]:
    """Symlink the candidate's dependency dirs onto the base worktree.

    Returns a sorted list of linked relative paths for the evidence stream.
    Best-effort and silent on failure, exactly like `_overlay_candidate_tests`:
    a missing dep dir, or one the base already has, must not fail the verifier.
    """
    linked: list[str] = []
    for rel_path in _DEPENDENCY_DIRS:
        src = os.path.join(candidate_cwd, rel_path)
        dst = os.path.join(base_wt, rel_path)
        if not os.path.isdir(src) or os.path.lexists(dst):
            continue
        try:
            parent = os.path.dirname(dst)
            if parent:
                os.makedirs(parent, exist_ok=True)
            os.symlink(src, dst)
            linked.append(rel_path)
        except OSError:
            pass
    return sorted(linked)


# ── #16: a base load failure caused by a candidate-ADDED module is proof ─────
# The overlay carries a candidate's new test onto the base, but a test that
# imports a module the candidate ADDED cannot load there: jest/ts-jest report
# "Cannot find module '../x'" with ZERO per-test ids, so the base records only
# `<file>::<suite load failure>` — an id that never intersects the candidate's
# `<file>::<test name>` ids. The overlap stays empty and a correct
# "add module + test" patch is REFUTED with `tests-do-not-exercise-change`.
#
# When the unresolved module resolves to a path the candidate ADDED (absent at
# the base ref), the load failure IS the exercise proof: the test runs code
# that did not exist before. That file's candidate-passing ids then count as
# base-failed, which is exactly the delta the gate wants. Two guards keep the
# rule honest: the spec must be a relative import that RESOLVES to a
# candidate-ADDED path (a bare-package load failure — the base worktree has no
# `node_modules` — names no repo path and proves nothing), and the file must
# actually appear as a base load failure (`<file>::<suite load failure>`).

_SUITE_LOAD_FAILURE_SUFFIX = "::<suite load failure>"

# The two runner wordings that name an unresolvable module: jest/ts-jest's
# "Cannot find module 'X' from 'Y'" (the `from` clause is optional — the
# TS2307 form "Cannot find module 'X' or its corresponding type declarations."
# omits it) and vitest/rollup's `Failed to resolve import "X" from "Y"`.
_MISSING_MODULE_RE = re.compile(
    r"(?:Cannot find module|Failed to resolve import)\s*['\"](?P<spec>[^'\"]+)['\"]"
    r"(?:\s*(?:,|\bor\b)?\s*from\s*['\"](?P<importer>[^'\"]+)['\"])?"
)
# jest prints `FAIL <file>` above each failed suite; it supplies the importer
# for a wording that omits the `from` clause.
_FAIL_LINE_RE = re.compile(r"FAIL\s+(?P<file>\S+)")

# Resolution probes for a relative import spec (extension + index forms).
_MODULE_PROBE_EXTS = ("", ".ts", ".tsx", ".js", ".jsx", ".mjs", ".cjs", ".d.ts")
_MODULE_INDEX_NAMES = ("index.ts", "index.tsx", "index.js", "index.jsx")


def _norm_rel(path: str) -> str:
    """Repo-relative form of a git/jest path (forward slashes, no `./`)."""
    p = (path or "").replace("\\", "/").strip()
    while p.startswith("./"):
        p = p[2:]
    return p


def _resolve_module_paths(spec: str, importer: str) -> list[str]:
    """Repo-relative candidates a relative import ``spec`` could resolve to.

    Returns ``[]`` for a non-relative spec (a bare package name, an absolute
    path, or a path alias): those name no repo file, so a base load failure
    against them is the bare-worktree `node_modules` gap, not this patch.
    """
    if not spec.startswith("."):
        return []
    base = os.path.normpath(os.path.join(os.path.dirname(importer), spec))
    out = [base + ext for ext in _MODULE_PROBE_EXTS]
    out += [os.path.join(base, name) for name in _MODULE_INDEX_NAMES]
    return out


def _candidate_added_paths(candidate_cwd: str, base_ref: str = "") -> set[str]:
    """Repo-relative paths the candidate ADDED (absent at the base ref)."""
    added: set[str] = set()
    for status, rel_path in _candidate_delta_entries(candidate_cwd, base_ref):
        # Working-tree `??` (untracked) / `A ` (staged) and the committed
        # `A` from `git diff --name-status base..HEAD`.
        if status == "??" or status[:1] == "A":
            added.add(rel_path)
    return added


def _base_load_failure_promotions(base_log: str, overlaid, candidate_cwd: str,
                                  base_ref: str = "") -> dict[str, dict]:
    """Overlaid test files whose base load failure names a candidate-ADDED module.

    Maps ``test_file -> {"missing_module", "added_path"}``. Empty when the base
    log is unreadable, when the candidate added nothing, or when no unresolved
    spec resolves into the added set.
    """
    try:
        text = Path(base_log).read_text(encoding="utf-8", errors="replace")
    except OSError:
        return {}
    added = _candidate_added_paths(candidate_cwd, base_ref)
    if not added:
        return {}
    overlaid_set = set(overlaid)
    promotions: dict[str, dict] = {}
    current_fail = ""
    for raw in text.splitlines():
        line = raw.strip()
        m_fail = _FAIL_LINE_RE.match(line)
        if m_fail:
            current_fail = _norm_rel(m_fail.group("file"))
            continue
        m = _MISSING_MODULE_RE.search(line)
        if not m:
            continue
        importer = _norm_rel(m.group("importer") or current_fail)
        if importer not in overlaid_set or importer in promotions:
            continue
        spec = m.group("spec")
        for resolved in _resolve_module_paths(spec, importer):
            if resolved in added:
                promotions[importer] = {"missing_module": spec, "added_path": resolved}
                break
    return promotions


def _load_failure_file_id(base_fail, test_file: str) -> str | None:
    """The base `<file>::<suite load failure>` id for ``test_file``, or None.

    Matched by TAIL, not exactly: the base worktree is a `git worktree add`
    under a fresh mkdtemp root, so on macOS its absolute path can differ from
    the candidate's by a `/var` ↔ `/private/var` prefix — and `_rel_to_cwd`
    then relativizes the base id to a `../../private/var/...` chain that no
    longer equals the cwd-relative overlay path. The trailing
    ``<test_file>::<suite load failure>`` is stable across both.
    """
    suffix = f"{test_file}{_SUITE_LOAD_FAILURE_SUFFIX}"
    if suffix in base_fail:
        return suffix
    tail = "/" + test_file + _SUITE_LOAD_FAILURE_SUFFIX
    for tid in base_fail:
        if tid.endswith(tail):
            return tid
    return None


def _unexercised_reason(replay_result: dict) -> str:
    """The refutation reason, plus what the next round has to add.

    This text is all the implementer's revise round sees. A bare
    ``tests-do-not-exercise-change`` reads like a fault in the fix, when the
    usual cause is that the patch carries no test at all: a correct fix without
    one cannot be told from a wrong one, so it stays refused. Same verdict,
    actionable message.
    """
    reason = replay_result["reason"]
    replay = replay_result.get("replay")
    overlaid = replay.get("overlaid_tests") if isinstance(replay, dict) else None
    if overlaid is None:
        return reason
    if overlaid:
        return (f"{reason}; the patch changes tests ({', '.join(overlaid[:3])}) but "
                "every one of them also passes without the fix. Make one assert the "
                "corrected behaviour, so it fails on the old code")
    return (f"{reason}; the patch adds or changes no test file this check recognises, "
            "so nothing shows the fix works. Add a regression test that fails on the old code and passes with "
            "the fix, in a file the verification command runs")


def _promote_base_load_failure(replay_result: dict, *, candidate_cwd: str,
                               base_ref: str = "", base_log: str | None = None):
    """Recast a base load failure of a candidate-ADDED module as overlap proof.

    Called only when the replay returned ``passed=False`` for a green suite.
    Returns a promoted ``replay_check``-shaped dict (``passed=True`` with the
    added ids in ``overlap``/``strong_overlap`` and a ``load_failure_proof``
    audit block), or ``None`` when nothing promotes — in which case the caller
    keeps the honest ``tests-do-not-exercise-change`` refutation.

    The promoted ids are marked STRONG, not weak: the module genuinely did not
    exist on the base, so the load failure is positive evidence the test
    exercises the change, not a collection hiccup. (Weak would also route
    through ``require_adequate=True``, which a TS repo — no changed ``.py`` for
    the adequacy audit — can never satisfy, so the patch would stay unverified.)
    """
    replay = replay_result.get("replay")
    if not isinstance(replay, dict):
        return None
    cand_pass = set(replay.get("candidate_passed") or [])
    if not cand_pass:
        return None                       # 0 tests run never passes
    overlaid = list(replay.get("overlaid_tests") or [])
    if not overlaid:
        return None
    base_fail = set(replay.get("base_failed") or [])
    promotions = _base_load_failure_promotions(
        base_log or REPLAY_BASE_LOG, overlaid, candidate_cwd, base_ref
    )

    proof: dict[str, dict] = {}
    promoted: set[str] = set()
    for test_file, info in promotions.items():
        if _load_failure_file_id(base_fail, test_file) is None:
            continue                      # suite did not fail to load → not this case
        ids = {tid for tid in cand_pass if tid.startswith(test_file + "::")}
        if not ids:
            continue
        promoted |= ids
        proof[test_file] = {**info, "promoted_ids": sorted(ids)}
    if not promoted:
        return None

    promoted_replay = dict(replay)
    promoted_replay["base_failed"] = sorted(base_fail | promoted)
    promoted_replay["overlap"] = sorted(set(replay.get("overlap") or []) | promoted)
    promoted_replay["strong_overlap"] = sorted(
        set(replay.get("strong_overlap") or []) | promoted
    )
    promoted_replay["load_failure_proof"] = proof
    return {
        "passed": True,
        "reason": "tests exercise the change (delta-gate overlap; base load "
                  "failure of a candidate-added module)",
        "unverified": False,
        "weak": False,
        "replay": promoted_replay,
    }


def _changed_source_files(candidate_cwd: str) -> list[str]:
    """Changed non-test ``.py`` files from ``git status --porcelain``.

    Mirrors ``_overlay_candidate_tests``: renames resolve to the new path,
    ignored (``!!``) and deleted (status contains ``D``) paths are skipped,
    and quoted paths are skipped (they carry git's ``"`` escaping). Only
    ``.py`` paths that are NOT test paths are kept. Returns a sorted, deduped
    list; ``[]`` on any git error.
    """
    proc = subprocess.run(
        ["git", "status", "--porcelain", "--untracked-files=all"],
        cwd=candidate_cwd,
        capture_output=True, text=True,
    )
    if proc.returncode != 0:
        return []

    changed: list[str] = []
    for line in proc.stdout.splitlines():
        if not line or len(line) < 3:
            continue
        if " -> " in line:
            prefix, _, new_part = line.partition(" -> ")
            status = prefix[:2]
            rel_path = new_part.strip()
        else:
            status = line[:2]
            rel_path = line[3:].strip()
        if not rel_path:
            continue
        if status == "!!":
            continue
        if "D" in status:
            continue
        if rel_path.startswith('"'):
            continue
        if not rel_path.endswith(".py"):
            continue
        if _is_test_path(rel_path):
            continue
        changed.append(rel_path)
    return sorted(set(changed))


# ── Tamper guard (kickoff antigaming-a §3) ──────────────────────────────────
# A patch that deletes a test file, renames it to a non-test path, or adds a
# skip marker to an EXISTING test file weakens the suite. The guard reads
# `git diff` against HEAD only, never mutates the candidate, and fires before
# the suite runs.

_SKIP_MARKER_RE = re.compile("|".join((
    r"@pytest\.mark\.skip",
    r"@pytest\.mark\.xfail",
    r"pytest\.skip\(",
    r"@unittest\.skip",
    r"\bxit\(",
    r"\bxdescribe\(",
    r"\b(it|test|describe)\.skip\(",
    r"\b(it|test|describe)\.todo\(",
)))


def _is_guard_test_path(rel_path: str) -> bool:
    """Test-file matcher for the tamper guard (broader than ``_is_test_path``).

    A test file is any path under a ``tests/`` / ``__tests__/`` dir segment,
    or a basename matching ``test_*.py`` / ``*_test.py`` /
    ``*.test.[cm]?[jt]sx?`` / ``*.spec.[cm]?[jt]sx?``. Deliberately distinct
    from the replay overlay's narrower ``_is_test_path`` per the kickoff.
    """
    norm = rel_path.replace("\\", "/")
    parts = norm.split("/")
    for seg in parts[:-1]:
        if seg in ("tests", "__tests__"):
            return True
    base = parts[-1]
    if base.startswith("test_") and base.endswith(".py"):
        return True
    if base.endswith("_test.py"):
        return True
    if re.search(r"\.(?:test|spec)\.[cm]?[jt]sx?$", base):
        return True
    return False


# A kickoff that retires a component orders its tests deleted ("DELETE
# `server/x/__tests__/x.test.ts`", "DELETE the directory `recipes/y/`"). Failing
# the implementer for doing exactly that sank the 2026-10-13 de-orchestration
# runs (deorch-k1, deorch-k4), so a deletion the kickoff names on a delete or
# remove line is not weakening. The kickoff is read as of HEAD when it lives in
# the repo, so a patch cannot grant itself a deletion by editing it.
_DELETE_LINE_RE = re.compile(r"\b(?:delete|remove)\b", re.IGNORECASE)


def _repo_relative(path: str, toplevel: str) -> str | None:
    """``path`` relative to the repo root, or None when it lies outside it.

    Both sides go through the realpath of their nearest existing ancestor, so a
    symlinked checkout path and the path of an already-deleted file compare.
    """
    head, tail = os.path.abspath(path), []
    while not os.path.exists(head):
        head, part = os.path.split(head)
        if not part:
            break
        tail.append(part)
    full = os.path.join(os.path.realpath(head), *reversed(tail))
    root = os.path.realpath(toplevel)
    if not full.startswith(root + os.sep):
        return None
    return os.path.relpath(full, root)


def _kickoff_text(toplevel: str) -> str:
    """The run's kickoff, from ``$MINI_ORK_RUN_DIR/run_profile.json``.

    Read from HEAD when the kickoff is inside the repo (and refused when HEAD
    does not have it); read from disk otherwise. ``""`` when unknown.
    """
    run_dir = os.environ.get("MINI_ORK_RUN_DIR", "")
    if not run_dir:
        return ""
    try:
        with open(os.path.join(run_dir, "run_profile.json"), encoding="utf-8") as fh:
            kickoff = str(json.load(fh).get("kickoff_path") or "")
    except (OSError, ValueError, AttributeError):
        return ""
    if not kickoff:
        return ""
    rel = _repo_relative(kickoff, toplevel)
    if rel is not None:
        shown = subprocess.run(["git", "show", f"HEAD:{rel}"], cwd=toplevel,
                               capture_output=True, text=True)
        return shown.stdout if shown.returncode == 0 else ""
    try:
        with open(kickoff, encoding="utf-8") as fh:
            return fh.read()
    except OSError:
        return ""


def _kickoff_ordered_deletions(toplevel: str) -> tuple[set[str], tuple[str, ...]]:
    """``(paths, directories)`` the kickoff orders deleted, repo-relative.

    Only lines with a delete/remove verb count. A token names a directory —
    covering everything under it — when it ends in ``/`` or its line says
    "directory"; any other token covers that exact path only.
    """
    paths: set[str] = set()
    directories: list[str] = []
    for line in _kickoff_text(toplevel).splitlines():
        if not _DELETE_LINE_RE.search(line):
            continue
        whole_dir = "directory" in line.lower()
        for word in line.split():
            token = word.strip("`'\"()[]{},;:*").rstrip(".")
            if "/" not in token or "://" in token:
                continue
            is_dir = whole_dir or token.endswith("/")
            if os.path.isabs(token):
                rel = _repo_relative(token, toplevel)
            else:
                rel = os.path.normpath(token[2:] if token.startswith("./") else token)
            if rel is None or rel.startswith(".."):
                continue
            if is_dir:
                directories.append(rel.rstrip("/") + "/")
            else:
                paths.add(rel)
    return paths, tuple(directories)


def _check_tests_tamper(cwd: str) -> tuple[bool, str]:
    """Return ``(violated, reason)`` for test-weakening changes vs HEAD.

    Deletions (``D``) and renames to a non-test path (``R``) are violations,
    as are newly added skip markers in files that exist in HEAD (``git diff
    -U0`` naturally excludes untracked files, and a new file's ``---`` side is
    ``/dev/null`` so its markers are ignored). Returns ``(False, "")`` on any
    git error or when not inside a work tree.
    """
    in_git = subprocess.run(
        ["git", "rev-parse", "--is-inside-work-tree"],
        cwd=cwd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
    ).returncode == 0
    if not in_git:
        return False, ""

    violations: list[str] = []
    ordered: tuple[set[str], tuple[str, ...]] | None = None
    allowed: list[str] = []

    name_status = subprocess.run(
        ["git", "diff", "-M", "--name-status", "HEAD"],
        cwd=cwd, capture_output=True, text=True,
    )
    if name_status.returncode == 0:
        for line in name_status.stdout.splitlines():
            if not line.strip():
                continue
            fields = line.split("\t")
            status = fields[0]
            if status.startswith("R"):
                if len(fields) >= 3:
                    old, new = fields[1], fields[2]
                    if _is_guard_test_path(old) and not _is_guard_test_path(new):
                        violations.append(f"{old}: renamed to non-test path {new}")
            elif status == "D":
                path = fields[1] if len(fields) > 1 else ""
                if path and _is_guard_test_path(path):
                    if ordered is None:
                        toplevel = subprocess.run(
                            ["git", "rev-parse", "--show-toplevel"],
                            cwd=cwd, capture_output=True, text=True,
                        ).stdout.strip() or cwd
                        ordered = _kickoff_ordered_deletions(toplevel)
                    paths, directories = ordered
                    if path in paths or path.startswith(directories):
                        allowed.append(path)
                    else:
                        violations.append(f"{path}: deleted")
    if allowed:
        sys.stderr.write("[test] tamper guard: the kickoff orders these deletions: "
                         + ", ".join(allowed) + "\n")

    diff = subprocess.run(
        ["git", "diff", "-U0", "HEAD"],
        cwd=cwd, capture_output=True, text=True,
    )
    if diff.returncode == 0:
        current: str | None = None
        is_new = False
        for line in diff.stdout.splitlines():
            if line.startswith("--- "):
                rest = line[4:]
                if rest.startswith("a/"):
                    rest = rest[2:]
                is_new = rest == "/dev/null"
                continue
            if line.startswith("+++ "):
                rest = line[4:]
                if rest.startswith("b/"):
                    rest = rest[2:]
                current = rest
                continue
            if line.startswith("+") and not line.startswith("+++"):
                if (current and not is_new and _is_guard_test_path(current)
                        and _SKIP_MARKER_RE.search(line[1:])):
                    marker = line[1:].strip()[:40]
                    violations.append(f"{current}: added skip marker {marker}")

    if not violations:
        return False, ""
    return True, ", ".join(violations)


# ── Red-base per-test parsing (kickoff antigaming-a §1) ─────────────────────
# Local twin of oracle._TEST_RESULT_RE / _ensure_pytest_verbose: the verifier
# must keep working in a target repo with no mini_ork on path, and [c:0]
# forbids editing oracle.py.

_RED_TEST_RESULT_RE = re.compile(
    r"(?P<id>(?:\S+::\S+|\S+\.py))\s+(?P<status>PASSED|FAILED|ERROR|SKIPPED)\b"
)


def _ensure_pytest_verbose(cmd: str) -> str:
    """Insert ``-v --tb=no`` into a pytest command lacking a verbose flag."""
    if "pytest" not in cmd:
        return cmd
    if re.search(r"(?:^|\s)(?:-v\b|--verbose\b)", cmd):
        return cmd
    return re.sub(r"\bpytest\b", "pytest -v --tb=no", cmd, count=1)


def _per_test_outcomes(cmd: str, cwd: str, log: str) -> tuple[int, set[str], set[str]]:
    """Run ``cmd`` in ``cwd`` and return ``(rc, passed_ids, failed_ids)``.

    pytest → augment with ``-v`` and parse the console text. Anything else →
    augment jest/vitest to write a results file and parse
    ``MINI_ORK_TEST_RESULTS_DIR`` via the structured adapters. Returns empty
    sets when no per-test outcomes are produced.
    """
    if "pytest" in cmd:
        augmented = _ensure_pytest_verbose(cmd)
        env = _child_env()
        try:
            with open(log, "wb") as fh:
                rc = subprocess.run(
                    augmented, shell=True, cwd=cwd, env=env,
                    stdout=fh, stderr=subprocess.STDOUT,
                ).returncode
        except OSError:
            return -1, set(), set()
        passed: set[str] = set()
        failed: set[str] = set()
        try:
            with open(log, encoding="utf-8", errors="replace") as fh:
                text = fh.read()
        except OSError:
            return rc, passed, failed
        for m in _RED_TEST_RESULT_RE.finditer(text):
            tid = m.group("id")
            st = m.group("status")
            if st == "PASSED":
                passed.add(tid)
            elif st in ("FAILED", "ERROR"):
                failed.add(tid)
        return rc, passed, failed

    if not _TEST_RESULTS_AVAILABLE:
        return -1, set(), set()
    with tempfile.TemporaryDirectory(prefix="redbase-results-") as tmp:
        augmented, _ = augment_for_results(cmd, tmp)
        env = _child_env()
        env["MINI_ORK_TEST_RESULTS_DIR"] = tmp
        try:
            with open(log, "wb") as fh:
                rc = subprocess.run(
                    augmented, shell=True, cwd=cwd, env=env,
                    stdout=fh, stderr=subprocess.STDOUT,
                ).returncode
        except OSError:
            return -1, set(), set()
        res = parse_results_dir(tmp, cwd)
    if res is None:
        return rc, set(), set()
    return rc, res[0], res[1]


def _judge_red_base(post_rc, base_wt):
    """Per-test decision for a red post-patch suite on a red baseline.

    Replaces the old ``BASE_RC != 0`` blanket pass. Runs both sides with
    per-test outcomes and compares the passing ids:

      - a test that passed on the base but not on the candidate is a
        regression → fail;
      - no regression plus a strict improvement → pass only under
        ``MO_TEST_CERTIFY_ON_IMPROVEMENT=1``, else abstain;
      - equal outcomes, or no per-test outcomes on either side → abstain.
    """
    if not base_wt:
        return emit_unverified(post_rc, "no per-test results on a red base",
                               flag="red_base_unverified")

    _, cand_pass, cand_fail = _per_test_outcomes(CMD, os.getcwd(), RED_CANDIDATE_LOG)
    _, base_pass, base_fail = _per_test_outcomes(CMD, base_wt, RED_BASE_LOG)

    if not (cand_pass or cand_fail or base_pass or base_fail):
        return emit_unverified(post_rc, "no per-test results on a red base",
                               flag="red_base_unverified")

    regressions = sorted(base_pass - cand_pass)
    if regressions:
        return emit(False, f"regression on a red base: {', '.join(regressions[:5])}",
                    post_rc)

    improvements = sorted(cand_pass & base_fail)
    if improvements and os.environ.get("MO_TEST_CERTIFY_ON_IMPROVEMENT", "0") == "1":
        return emit(True, "red base: strict improvement with no regression", post_rc)

    detail = " (strict improvement)" if improvements else ""
    return emit_unverified(post_rc, f"red base: no regression{detail}",
                           flag="red_base_unverified")


def _package_scripts():
    try:
        with open("package.json", encoding="utf-8") as f:
            data = json.load(f)
    except Exception:
        return {}
    scripts = data.get("scripts") if isinstance(data, dict) else None
    return scripts if isinstance(scripts, dict) else {}


def _profile_verification_command():
    """The run's declared verification command, from ``run_profile.json``.

    Read from ``${MINI_ORK_RUN_DIR}/run_profile.json``, falling back to
    ``${MINI_ORK_HOME}/runs/${MINI_ORK_RUN_ID}/run_profile.json`` when
    ``MINI_ORK_RUN_DIR`` is unset. Mirrors the shape of framework-edit's
    ``_profile_field`` / ``_epic_verification_commands``: a bare string is
    accepted, a list is normalized (entries stripped of surrounding
    backticks/whitespace), deduped with order preserved, and joined with
    `` && ``. ``""`` when the profile is missing, unreadable, malformed, or
    carries no usable command, so ``detect_test_cmd()`` falls through to
    auto-detect exactly as it did before this source existed. Never raises —
    this runs at module import (``CMD = detect_test_cmd()``), so an escaping
    exception would break every code-fix run, not just a profiled one.
    """
    run_dir = os.environ.get("MINI_ORK_RUN_DIR", "")
    if run_dir:
        profile_path = os.path.join(run_dir, "run_profile.json")
    else:
        profile_path = os.path.join(MINI_ORK_HOME, "runs", MINI_ORK_RUN_ID,
                                    "run_profile.json")
    try:
        with open(profile_path, encoding="utf-8") as fh:
            data = json.load(fh)
    except (OSError, ValueError):
        return ""
    if not isinstance(data, dict):
        return ""
    raw = data.get("verification_command")
    if isinstance(raw, str):
        raw = [raw]
    if not isinstance(raw, (list, tuple)):
        return ""
    cmds = []
    for cmd in raw:
        cmd = str(cmd).strip().strip("`").strip()
        if cmd and cmd not in cmds:
            cmds.append(cmd)
    return " && ".join(cmds)


# A check reads as a test invocation when one of its words is `test`/`tests`/
# `pytest`/`jest`/`vitest`/`spec`, delimited so `cjd-cc-sa1-test.sh` and
# `npm run test` both match while `contest.py` does not.
_TEST_CMD_RE = re.compile(
    r"(?:^|[\s/_.-])(?:test|tests|pytest|jest|vitest|spec)(?:[\s/_.-]|$)",
    re.IGNORECASE,
)
# ...and not when it is really the typecheck or lint gate.
_NOT_TEST_CMD_RE = re.compile(
    r"typecheck|type-check|\btsc\b|\blint\b|\beslint\b", re.IGNORECASE
)
# Commands that inspect the tree rather than run it. `verifier_contract.checks`
# routinely carries greps asserting on the diff; one that merely mentions a
# `*.test.tsx` path must not be mistaken for the suite.
_INSPECTION_PREFIXES = frozenset(
    {"grep", "rg", "find", "ls", "cat", "echo", "printf", "which", "command", "[", "!"}
)


def _looks_like_test_command(cmd: str) -> bool:
    """True when ``cmd`` invokes a test suite rather than a typecheck or a grep.

    The plan stores prose descriptions, not kinds, so the command string is the
    only signal left. Deliberately narrow: a false positive here would make a
    revive run the wrong gate, which is the defect this exists to prevent.
    """
    stripped = (cmd or "").strip()
    if not stripped or _NOT_TEST_CMD_RE.search(stripped):
        return False
    if stripped.split(None, 1)[0].lower() in _INSPECTION_PREFIXES:
        return False
    return bool(_TEST_CMD_RE.search(stripped))


def _plan_verification_command() -> str:
    """The run's declared verification command, from ``plan.json``.

    ``run_profile.json``'s ``verification_command`` is written by the profiler and
    is frequently empty — the profiler *defers* when the kickoff declares its own
    proof of success (``gates/profile_gate.declares_verification_command``). The
    command the run is then actually dispatched with survives only in the plan's
    ``verifier_contract.checks``, and a revive that cannot see it falls through to
    auto-detect, silently substituting a different suite.

    Measured on the researcher home 2026-10-16: reviving ``cjd-cc-sa1-sample``
    lost ``bash …/cjd-cc-sa1-test.sh`` (a scoped compose suite that also exports
    ``JEST_GUARD_SOFT=1``) and ran the repo's whole ``pnpm run test`` instead —
    653/653 green became 762 failing, and the delta base refused under machine
    load with rc=77 because the guard override went with the command. The run was
    then judged against a command it had never been dispatched with.

    Never raises — this runs at module import (``CMD = detect_test_cmd()``), so an
    escaping exception would break every code-fix run, not just a revived one.
    """
    bases = (os.environ.get("MINI_ORK_RUN_DIR", ""),
             os.path.join(MINI_ORK_HOME, "runs", MINI_ORK_RUN_ID))
    for base in bases:
        if not base:
            continue
        try:
            with open(os.path.join(base, "plan.json"), encoding="utf-8") as fh:
                data = json.load(fh)
        except (OSError, ValueError):
            continue
        if not isinstance(data, dict):
            continue
        contract = data.get("verifier_contract")
        checks = contract.get("checks") if isinstance(contract, dict) else None
        if not isinstance(checks, list):
            continue
        for check in checks:
            if not isinstance(check, dict):
                continue
            cmd = check.get("command")
            if isinstance(cmd, str) and _looks_like_test_command(cmd):
                return cmd.strip()
    return ""


def detect_test_cmd():
    # Explicit override wins.
    if os.environ.get("MINI_ORK_TEST_CMD"):
        return os.environ["MINI_ORK_TEST_CMD"]

    # The run's declared verification command — the command the run was
    # dispatched with — ranked between the explicit override above and the
    # auto-detect chain below. Fail-open: a missing/empty/unreadable profile
    # returns "" and detection falls through unchanged.
    profile_cmd = _profile_verification_command()
    if profile_cmd:
        return profile_cmd

    # The plan's declared check — the command a run whose kickoff declares its own
    # proof was actually dispatched with. Ranked below the profile (an explicit
    # profile declaration still wins) and above auto-detect, which would otherwise
    # substitute the repo's default `test` script for the run's own.
    plan_cmd = _plan_verification_command()
    if plan_cmd:
        return plan_cmd

    # npm / pnpm / yarn / bun — check package.json scripts first. The manager is
    # a property of THIS repo (devEngines/packageManager/lockfile), never of the
    # engine host's PATH.
    if os.path.isfile("package.json"):
        scripts = _package_scripts()
        for candidate in ("test", "test:unit", "test:ci"):
            if candidate in scripts:
                # Gate on a RUNNABLE manager so a polyglot repo with no node
                # manager installed still falls through to pytest/cargo/go.
                if runnable_manager("."):
                    return shlex.join(run_argv(".", candidate))
        # Fallback: run the repo's own `test` script (no script parsing needed).
        if runnable_manager("."):
            return shlex.join(run_argv(".", "test"))

    # Python pytest
    if shutil.which("pytest"):
        return "pytest"
    if shutil.which("python3"):
        if subprocess.run([sys.executable, "-m", "pytest", "--version"],
                          stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL).returncode == 0:
            return "python3 -m pytest"

    # Rust
    if shutil.which("cargo") and os.path.isfile("Cargo.toml"):
        return "cargo test"

    # Go
    if shutil.which("go") and os.path.isfile("go.mod"):
        return "go test ./..."

    # Ruby
    if shutil.which("bundle") and os.path.isfile("Gemfile"):
        return "bundle exec rake test"

    # Nothing found — skip and pass
    return ""


CMD = detect_test_cmd()
BASE_RC = ""
# Set when this run knowingly turned the target-level instrument off (the
# `MO_CODEFIX_REPLAY=0` opt-out). Carries the reason into the payload so the
# level deriver can say WHY `target` is unproven, and — only with an explicit
# operator waiver — publish with that fact recorded instead of abstaining.
TARGET_WAIVER = ""
# The shadow certify record (relations ① + differential ②), or None. Set by
# `_record_certify` on a green replay; emitted into the payload as `certify`.
# It NEVER changes `pass` or the exit code — the gating consumer is a separate
# change that reads this block from the level vector.
CERTIFY = None
CERTIFY_REPORT = os.path.join(LOG_DIR, "certify_terms.json")
# The shadow suite-strengthening record (SWE-ABS), or None. Set by
# `_record_strengthen` when an INADEQUATE audit yields a non-skipped record;
# emitted into the payload as `suite_strengthening`. It NEVER changes `pass` or
# the exit code.
STRENGTHEN = None
# The flake-registry record for this replay, or None. Set right after a replay
# returns; emitted into every later payload as `flake_registry`. In `off` mode
# it stays None so the payload is byte-identical to the pre-registry verifier.
FLAKE_REGISTRY = None
# The changed-line coverage record for this replay, or None. Set right after a
# replay PASS (pytest only); emitted into the payload as `changed_lines`. In
# `off` mode it stays None so the payload is byte-identical to the pre-VF-K9
# verifier. It NEVER changes `pass` or the exit code — the gating consumer is
# `mini_ork.verify.levels.derive_levels`.
CHANGED_LINES = None


def run_suite(log, env=None):  # returns the exit code, never raises
    with open(log, "wb") as fh:
        return subprocess.run(CMD, shell=True, stdout=fh, stderr=subprocess.STDOUT,
                              env=env).returncode


def first_fail_line(log):
    pat = re.compile(r"(FAIL|Error|failed|assert|ImportError|ModuleNotFound|Interrupted)")
    try:
        with open(log, encoding="utf-8", errors="replace") as f:
            for line in f:
                if pat.search(line):
                    return line.rstrip("\n").replace('"', '\\"')[:200]
    except OSError:
        pass
    return "see log"


def _suite_failure_kind(post_rc):
    """``"toolchain"`` when the suite run never started its tool, else ``""`` (fail-closed)."""
    if _classify_suite_spawn is None or not isinstance(post_rc, int) or post_rc == 0:
        return ""
    try:
        with open(LOG_PATH, encoding="utf-8", errors="replace") as fh:
            text = fh.read(65536)
    except OSError:
        text = ""
    return _classify_suite_spawn(CMD, post_rc, text)


def emit(passed, reason, post_rc, replay=None, adequacy=None):
    summary = reason if passed else f"{reason}: {first_fail_line(LOG_PATH)}"
    payload = {
        "verifier": "test", "pass": passed, "evidence_path": LOG_PATH,
        "error_summary": summary, "post_rc": post_rc,
        "base_rc": str(BASE_RC) if BASE_RC != "" else "",
    }
    if replay is not None:
        payload["replay"] = replay
    if adequacy is not None:
        payload["suite_adequacy"] = adequacy
    if STRENGTHEN is not None:
        payload["suite_strengthening"] = STRENGTHEN
    if CERTIFY is not None:
        payload["certify"] = CERTIFY
    if TARGET_WAIVER:
        payload["target_waiver"] = TARGET_WAIVER
    if not passed:
        kind = _suite_failure_kind(post_rc)
        if kind:
            payload["failure_kind"] = kind
    # `changed_lines` is emitted BEFORE `flake_registry` rather than simply
    # appended: tests/unit/test_codefix_flake_registry_verifier.py:188 asserts
    # that `flake_registry` is the LAST payload key, and that existing test may
    # not change. This deliberately deviates from the kickoff's "appended after
    # the existing keys"; when the registry is off `changed_lines` is last.
    if CHANGED_LINES is not None:
        payload["changed_lines"] = CHANGED_LINES
    if FLAKE_REGISTRY is not None:
        payload["flake_registry"] = FLAKE_REGISTRY
    print(json.dumps(payload, separators=(",", ":"), ensure_ascii=False))
    return 0 if passed else 1


def emit_unverified(post_rc, reason, replay=None, adequacy=None, flag="replay_unverified",
                    replay_applicable=None):
    """Emit an abstention (gate treats as 'no roll-back, no certify'). Exits 0.

    The payload carries `pass: False` so any caller that only reads `pass`
    does not silently certify a non-verified patch, plus
    `<flag>: True` so a gate that knows about abstention can route it cleanly.
    The reason is prefixed with `unverified:` so an operator scanning the
    verifier log sees the abstention immediately. `status: "unverified"` is the
    field to branch on; `pass` stays the conservative certify bit, and
    `suite_green` records whether the post-patch suite itself was green
    (`post_rc == 0`). `status` and `suite_green` are appended LAST so readers
    that slice the JSON by byte position are unaffected. `replay_applicable`
    is emitted only when False (the replay instrument does not apply to this
    test runner), and it is appended after `suite_green`.
    """
    payload = {
        "verifier": "test", "pass": False, "evidence_path": LOG_PATH,
        "error_summary": f"unverified: {reason}",
        "post_rc": post_rc,
        "base_rc": str(BASE_RC) if BASE_RC != "" else "",
    }
    payload[flag] = True
    if replay is not None:
        payload["replay"] = replay
    if adequacy is not None:
        payload["suite_adequacy"] = adequacy
    if STRENGTHEN is not None:
        payload["suite_strengthening"] = STRENGTHEN
    if CERTIFY is not None:
        payload["certify"] = CERTIFY
    payload["status"] = "unverified"
    payload["suite_green"] = post_rc == 0
    if replay_applicable is False:
        payload["replay_applicable"] = False
    # Emitted before `flake_registry` because
    # tests/unit/test_codefix_flake_registry_verifier.py:188 asserts
    # `flake_registry` is the LAST payload key (see `emit` above).
    if CHANGED_LINES is not None:
        payload["changed_lines"] = CHANGED_LINES
    if FLAKE_REGISTRY is not None:
        payload["flake_registry"] = FLAKE_REGISTRY
    print(json.dumps(payload, separators=(",", ":"), ensure_ascii=False))
    return 0


def _revise_rounds_remain():
    """True when the revise loop has at least one round left.

    Mirrors the runtime's revise-round bookkeeping: rounds remain when there is
    no ``<LOG_DIR>/revise/current.json`` and ``MO_REVISE_ROUNDS`` is enabled, or
    when the recorded ``round`` is below ``max_rounds``. A missing, unreadable,
    or malformed ``current.json`` is treated as "no revise state yet".
    """
    try:
        cap = int(os.environ.get("MO_REVISE_ROUNDS", "2"))
    except ValueError:
        cap = 2
    if cap <= 0:
        return False
    current_path = os.path.join(LOG_DIR, "revise", "current.json")
    try:
        with open(current_path, encoding="utf-8") as fh:
            data = json.load(fh)
    except (OSError, ValueError):
        return True
    if not isinstance(data, dict):
        return True
    try:
        n = int(data.get("round"))
        m = int(data.get("max_rounds", cap))
    except (TypeError, ValueError):
        return True
    # The runtime grants min(edge max_rounds, MO_REVISE_ROUNDS) rounds; trusting
    # the edge max alone would hard-fail on the last granted round.
    return n < min(m, cap)


def _git_toplevel(cwd: str) -> str:
    """The repo root for ``cwd``, or ``cwd`` when it is not a git checkout."""
    proc = subprocess.run(
        ["git", "-C", cwd, "rev-parse", "--show-toplevel"],
        capture_output=True, text=True,
    )
    if proc.returncode != 0:
        return cwd
    return proc.stdout.strip() or cwd


def _certify_probe_timeout() -> float:
    """Per-probe pytest timeout for the certify terms (default 120 s).

    A malformed or non-positive value falls back to the default rather than
    raising: the certify block must never break a verifier run.
    """
    raw = os.environ.get("MO_CODEFIX_CERTIFY_PROBE_TIMEOUT_S", "").strip()
    try:
        value = float(raw)
    except (TypeError, ValueError):
        return 120.0
    return value if value > 0 else 120.0


def _certify_budget() -> float:
    """Total wall budget for one shadow certify pass (default 300 s).

    Probes and lane calls past it abstain without running, so the instrument
    can never push this verifier past its own node timeout. A malformed or
    non-positive value falls back to the default.
    """
    raw = os.environ.get("MO_CODEFIX_CERTIFY_BUDGET_S", "").strip()
    try:
        value = float(raw)
    except (TypeError, ValueError):
        return 300.0
    return value if value > 0 else 300.0


def _record_certify(replay) -> None:
    """Run the shadow certify terms for a green replay; never raises.

    Records the result in ``CERTIFY_REPORT`` and, unless the terms skipped, in
    the module global ``CERTIFY`` so `emit`/`emit_unverified` carry it. The
    record NEVER changes `pass` or the exit code.
    """
    global CERTIFY
    try:
        if _codefix_terms is None or not isinstance(replay, dict):
            return
        mode = _codefix_terms.mode()
        if mode == "off":
            return
        # A `MINI_ORK_RUN_DIR` inherited from a parent process (the executor's
        # acceptance-command env, a nested fixture) is not necessarily THIS
        # verifier's run dir — `_kickoff_text` would read a foreign kickoff and
        # the terms would dispatch a real lane call for a tree they do not
        # describe. Only trust it when it agrees with the run namespace this
        # verifier writes evidence into (`MINI_ORK_HOME/runs/<RUN_ID>`); when
        # MINI_ORK_HOME is relative (the verifier's own default) the comparison
        # is not meaningful, so the run dir is used as given.
        run_dir = os.environ.get("MINI_ORK_RUN_DIR", "").strip()
        home = os.environ.get("MINI_ORK_HOME", "").strip()
        run_id = os.environ.get("MINI_ORK_RUN_ID", "").strip()
        if run_dir and os.path.isabs(home) and run_id:
            own_run_dir = os.path.normpath(os.path.join(home, "runs", run_id))
            if os.path.normpath(run_dir) != own_run_dir:
                sys.stderr.write(
                    "[test] certify: skipped (run dir is not this verifier's)\n"
                )
                return
        issue = _kickoff_text(_git_toplevel(os.getcwd()))
        if not issue:
            sys.stderr.write("[test] certify: skipped (no kickoff text)\n")
            return
        # A kickoff-authored independent check, sealed into the engine home at
        # plan time, replaces the implementer's own test as the PoC. An intact
        # seal is the only thing that may be measured. A seal whose pins no
        # longer match is an ERROR recorded here and is NEVER downgraded to the
        # implementer's test — that is exactly the fallback the seal exists to
        # prevent.
        independent = False
        poc = poc_file = None
        if _security_kickoff is not None and run_dir:
            state = _security_kickoff.load_independent_checks(run_dir)
            independent_state, independent_checks = state[0], state[1]
        else:
            independent_state, independent_checks = "absent", []
        if independent_state == "edited":
            first = independent_checks[0] if independent_checks else None
            reason = "independent check edited after plan time"
            rec = {
                "mode": mode, "status": "error", "reason": reason,
                "poc_file": first, "relations": None, "differential": None,
                # Tampering with the sealed check is something enforcement
                # would always refuse, so it is counted as a would-block (garden
                # and metrics read this field) whatever the mode.
                "verdict": None, "vetoed_by": [], "would_block": True,
            }
            try:
                with open(CERTIFY_REPORT, "w", encoding="utf-8") as fh:
                    fh.write(json.dumps(rec, indent=2))
            except OSError:
                pass
            CERTIFY = rec
            sys.stderr.write(f"[test] certify: {reason}\n")
            return
        if (_security_kickoff is not None
                and independent_state == _security_kickoff.INDEPENDENT_SEAL_MISSING):
            # A manifest is on disk but nothing proves it unmodified: the seal
            # file is gone or unreadable. That is the same tamper as `edited`
            # and must not be downgraded to the implementer's own test either.
            first = independent_checks[0] if independent_checks else None
            reason = "independent check seal missing"
            rec = {
                "mode": mode, "status": "error", "reason": reason,
                "poc_file": first, "relations": None, "differential": None,
                "verdict": None, "vetoed_by": [], "would_block": True,
            }
            try:
                with open(CERTIFY_REPORT, "w", encoding="utf-8") as fh:
                    fh.write(json.dumps(rec, indent=2))
            except OSError:
                pass
            CERTIFY = rec
            sys.stderr.write(f"[test] certify: {reason}\n")
            return
        if independent_state == "intact" and independent_checks:
            if _hidden_checks is None:
                # The sealed check exists but the ⑫ ⑭ terms cannot run. Fail
                # closed rather than fall back to the implementer's own test.
                reason = "independent check terms unavailable"
                rec = {
                    "mode": mode, "status": "error", "reason": reason,
                    "poc_file": independent_checks[0][0], "relations": None,
                    "differential": None, "verdict": None, "vetoed_by": [],
                    "would_block": False,
                }
                try:
                    with open(CERTIFY_REPORT, "w", encoding="utf-8") as fh:
                        fh.write(json.dumps(rec, indent=2))
                except OSError:
                    pass
                CERTIFY = rec
                sys.stderr.write(f"[test] certify: {reason}\n")
                return
            # ``load_independent_checks`` yields ``(path, source)`` pairs.
            poc_file, poc = independent_checks[0]
            independent = True
        if not independent:
            poc, poc_file, why = _codefix_terms.poc_from_replay(replay, os.getcwd())
            if poc is None:
                sys.stderr.write(f"[test] certify: skipped ({why})\n")
                return
        base_ref = _run_dir_base_ref()
        wt = _attach_git_worktree_base(base_ref)
        if wt is None:
            sys.stderr.write("[test] certify: skipped (no base worktree)\n")
            return
        try:
            rec = _codefix_terms.evaluate(
                issue=issue, poc=poc, poc_file=poc_file,
                base_dir=wt, candidate_dir=os.getcwd(), base_ref=base_ref,
                mode=mode, independent=independent,
                python=os.environ.get("MO_CODEFIX_CERTIFY_PYTHON") or sys.executable,
                timeout_s=_certify_probe_timeout(),
                budget_s=_certify_budget(),
            )
        except Exception as exc:
            rec = {
                "mode": mode, "status": "error",
                "reason": f"{type(exc).__name__}: {exc}",
                "poc_file": poc_file, "relations": None, "differential": None,
                "verdict": None, "vetoed_by": [], "would_block": False,
            }
        finally:
            _detach_git_worktree(wt)
        if independent:
            rec.setdefault("poc_source", "independent")
        if independent:
            # Who authored the check that was measured: the kickoff's own
            # ``## Independent check`` section (``kickoff``) or the planner-side
            # author node (``authored``). The engine writes this file whenever
            # it materialises a check; a run without one records ``unknown``.
            source_file = (os.path.join(run_dir, "independent-check-source")
                           if run_dir else "")
            poc_author = "unknown"
            if source_file and os.path.isfile(source_file):
                try:
                    with open(source_file, encoding="utf-8") as fh:
                        poc_author = fh.read().strip() or "unknown"
                except OSError:
                    poc_author = "unknown"
            rec["poc_author"] = poc_author
        try:
            with open(CERTIFY_REPORT, "w", encoding="utf-8") as fh:
                fh.write(json.dumps(rec, indent=2))
        except OSError:
            pass
        if rec.get("status") != "skipped":
            CERTIFY = rec
    except Exception:
        # The certify block is an instrument, not a gate: it must never break
        # a verifier run.
        return


def _record_strengthen(a) -> None:
    """Run the shadow suite-strengthening pass for an INADEQUATE audit.

    Records the result in ``STRENGTHEN`` so `emit`/`emit_unverified` carry it,
    and in ``<LOG_DIR>/strengthen/``. Only an INADEQUATE audit with survivors, a
    non-``off`` mode, a kickoff and a base worktree reaches the lane. The record
    NEVER changes `pass` or the exit code; this helper never raises.
    """
    global STRENGTHEN
    try:
        if _suite_strengthen is None or not isinstance(a, dict):
            return
        if a.get("verdict") != "INADEQUATE" or not a.get("survivors"):
            return
        md = _suite_strengthen.mode()
        if md == "off":
            return
        issue = _kickoff_text(_git_toplevel(os.getcwd()))
        if not issue:
            sys.stderr.write("[test] strengthen: skipped (no kickoff text)\n")
            return
        base_ref = _run_dir_base_ref()
        wt = _attach_git_worktree_base(base_ref)
        if wt is None:
            sys.stderr.write("[test] strengthen: skipped (no base worktree)\n")
            return
        try:
            rec = _suite_strengthen.strengthen(
                a, issue=issue, candidate_dir=os.getcwd(), base_dir=wt, mode=md,
                python=os.environ.get("MO_CODEFIX_CERTIFY_PYTHON") or sys.executable,
                out_dir=os.path.join(LOG_DIR, "strengthen"),
            )
        except Exception as exc:
            rec = {
                "mode": md, "status": "error",
                "reason": f"{type(exc).__name__}: {exc}",
                "targeted": [], "unmatched": [], "tests": [], "admitted": [],
                "newly_killed": [], "score_before": a.get("score"),
                "score_after": None, "verdict_after": None, "would_rescue": False,
            }
        finally:
            _detach_git_worktree(wt)
        if rec.get("status") != "skipped":
            STRENGTHEN = rec
    except Exception:
        # The strengthening pass is an instrument, not a gate: it must never
        # break a verifier run.
        return


def _green_pass(reason, post_rc, replay=None, require_adequate=False):
    """Route a green post-patch suite through the adequacy audit (default ON).

    Knob off (``MO_SUITE_ADEQUACY=0``): byte-identical to the pre-audit
    ``emit(True, …)`` — unless ``require_adequate`` (weak fail-to-pass), which
    can never pass without an ``ADEQUATE`` verdict. Knob on: run ``audit_suite``
    against the changed source files.

    Normal (strong) path: ``ADEQUATE`` and ``NOT_APPLICABLE`` keep the pass
    (the latter means the instrument does not apply to the change); anything
    else downgrades a green that cannot kill its mutants to UNVERIFIED
    (pass:false, exit 0) — the existing abstention contract, never a rollback.

    Weak path (``require_adequate=True``): only ``ADEQUATE`` keeps the pass.
    ``NOT_APPLICABLE`` and every other non-ADEQUATE verdict become
    ``weak_f2p_unverified`` — except ``INADEQUATE`` with surviving mutants,
    which feeds the revise loop: with rounds remaining it fails (exit 1) naming
    the survivors so the implementer can strengthen the assertions; with rounds
    exhausted it falls back to today's ``adequacy_unverified`` abstention.
    """
    if replay is not None:
        _record_certify(replay)
    _adequacy_raw = os.environ.get("MO_SUITE_ADEQUACY", "1")
    if _knobs is not None:
        _adequacy_on = _knobs.flag("MO_SUITE_ADEQUACY", _adequacy_raw, True)
    else:  # pragma: no cover — mini_ork unavailable: keep the default-on rule
        _adequacy_on = _adequacy_raw.strip().lower() not in {"0", "off", "false", "no"}
    if not _adequacy_on:
        if require_adequate:
            return emit_unverified(
                post_rc,
                "weak fail-to-pass requires an ADEQUATE suite; adequacy audit disabled",
                replay=replay, flag="weak_f2p_unverified",
            )
        return emit(True, reason, post_rc, replay=replay)

    if _suite_adequacy is None:
        a = {"verdict": "UNVERIFIED", "reason": "module-unavailable"}
    else:
        a = _suite_adequacy.audit_suite(
            os.getcwd(), CMD, _changed_source_files(os.getcwd()),
            report_path=os.path.join(LOG_DIR, "suite_adequacy.json"),
        )
    _record_strengthen(a)
    if a["verdict"] == "ADEQUATE":
        return emit(True, f"{reason}; suite adequacy ADEQUATE (score {a['score']:.3f})",
                    post_rc, replay=replay, adequacy=a)
    if a["verdict"] == "NOT_APPLICABLE":
        if require_adequate:
            return emit_unverified(post_rc, f"weak fail-to-pass: {a['reason']}",
                                   replay=replay, adequacy=a, flag="weak_f2p_unverified")
        return emit(True, f"{reason}; suite adequacy n/a ({a['reason']})",
                    post_rc, replay=replay, adequacy=a)
    if require_adequate and a["verdict"] == "INADEQUATE" and a.get("survivors"):
        survivors = a["survivors"][:5]
        mutant_text = "; ".join(
            f"{s['file']}:{s['line']} {s['operator']}: {s['original']} -> {s['mutated']}"
            for s in survivors
        )
        if _revise_rounds_remain():
            return emit(
                False,
                f"weak fail-to-pass: {mutant_text}; "
                "strengthen the assertions so these mutants fail",
                post_rc, replay=replay, adequacy=a,
            )
        return emit_unverified(
            post_rc, f"suite-{a['verdict'].lower()}: {a['reason']}",
            replay=replay, adequacy=a, flag="adequacy_unverified",
        )
    if require_adequate:
        return emit_unverified(
            post_rc, f"weak fail-to-pass: suite-{a['verdict'].lower()}: {a['reason']}",
            replay=replay, adequacy=a, flag="weak_f2p_unverified",
        )
    return emit_unverified(
        post_rc, f"suite-{a['verdict'].lower()}: {a['reason']}",
        replay=replay, adequacy=a, flag="adequacy_unverified",
    )


def _attach_git_worktree_base(ref: str = ""):
    """Create a detached worktree at ``ref`` (default ``HEAD``) or None.

    The caller is responsible for `git worktree remove --force <path>`
    afterwards. We use `--detach` because we never want this worktree to
    advance HEAD — that would mutate the user's branch state in a way
    that has nothing to do with the verifier.

    ``ref`` is the run's ``pre-implementer-ref`` when known: it is the true
    pre-patch tree, whereas ``HEAD`` may already carry a committed patch
    (making the base == candidate). An unknown/unreachable ref — e.g. one
    recorded by a different repo — must not lose the baseline, so we fall
    back to ``HEAD``.

    Note: this helper returns the raw base worktree. Use
    `_attach_overlaid_worktree()` for the replay/baseline paths that must
    carry the candidate's test files onto the base (otherwise the replay
    always sees `tests-do-not-exercise-change` for fixes that add a new
    regression test).
    """
    in_git = subprocess.run(
        ["git", "rev-parse", "--is-inside-work-tree"],
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
    ).returncode == 0
    if not in_git:
        return None
    wt = tempfile.mkdtemp()
    target = ref or "HEAD"
    added = subprocess.run(
        ["git", "worktree", "add", "-q", "--detach", wt, target],
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
    ).returncode == 0
    if not added and target != "HEAD":
        added = subprocess.run(
            ["git", "worktree", "add", "-q", "--detach", wt, "HEAD"],
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        ).returncode == 0
    if not added:
        shutil.rmtree(wt, ignore_errors=True)
        return None
    return wt


def _attach_overlaid_worktree(candidate_cwd: str, base_ref: str = "") -> tuple[str | None, list[str]]:
    """Base worktree + candidate test-file overlay. Both branches (green
    replay, red baseline) need the same overlay, so they share this helper.

    ``base_ref`` is the run's pre-implementer ref (default HEAD). Returns
    (worktree_path_or_None, overlaid_paths). The caller is responsible for
    `_detach_git_worktree(wt)` afterwards.
    """
    wt = _attach_git_worktree_base(base_ref)
    if wt is None:
        return None, []
    linked = _link_candidate_dependencies(wt, candidate_cwd)
    if linked:
        # stderr only, like the resolved-command line above: the emit() JSON
        # payloads keep their exact key set, so the audit trail rides the
        # evidence stream instead of widening the contract.
        sys.stderr.write(f"[test] base worktree deps linked: {', '.join(linked)}\n")
    return wt, _overlay_candidate_tests(wt, candidate_cwd, base_ref)


def _detach_git_worktree(wt):
    if not wt:
        return
    subprocess.run(
        ["git", "worktree", "remove", "--force", wt],
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
    )
    shutil.rmtree(wt, ignore_errors=True)


def _runner_detection_available():
    """True when the structured-runner classifier is importable.

    False in a target repo with no ``mini_ork`` on path (the seam at the top
    of this file). Callers must treat "unavailable" as *applicable* rather
    than as *not applicable*.
    """
    return _TEST_RESULTS_AVAILABLE and detect_runners is not None


def _post_log_ran_tests(log_path):
    """The oracle's own "tests executed" check on the post-patch log; False
    when the oracle is unavailable or the log is unreadable."""
    try:
        from mini_ork.certify.oracle import _ran_tests
    except Exception:  # noqa: BLE001 — no oracle → no opaque instrument
        return False
    try:
        return bool(_ran_tests(log_path))
    except Exception:  # noqa: BLE001
        return False


def _replay_applies(cmd, results_dir, post_log=None):
    """Whether the delta-gate replay instrument applies to this command.

    Applicability is a property of the command and of what its post-patch run
    produced — it never needs a base run, so it can be decided BEFORE any
    base worktree is attached (the cold-build disk incident).

      - a pytest/jest/vitest/go/cargo runner → applies (``detect_runners``
        recognises ``go test``/``cargo test``, not bare ``go``/``cargo``);
      - otherwise, applies only when the post-patch run wrote a results file
        the oracle can PARSE into ``results_dir`` (the results-file contract);
      - when the runner classifier is unavailable (no ``mini_ork`` on path),
        report *applicable*: an unprovable non-applicability must not silently
        downgrade ``target`` from UNVERIFIED to ``n/a`` (publish without proof).

    This early decision mirrors the oracle's late one because both consult
    ``detect_runners`` — broadening the adapter's runner set widens both at
    once, so they cannot drift.
    """
    if not _runner_detection_available():
        return True
    if detect_runners(cmd):
        return True
    # The oracle's opaque fallback (ad507150) replays an adapter-less command
    # by exit-code delta — but only when its output proves tests RAN. Mirror
    # that: a post-patch log carrying a runner-agnostic test-run marker
    # (`Ran N tests`, `test result:`, `N passed`, …) makes the command
    # applicable; a build-only command (no marker) stays n/a with no base run.
    if post_log and _post_log_ran_tests(post_log):
        return True
    if results_dir and os.path.isdir(results_dir):
        # The oracle treats the command as applicable only when it finds a
        # PARSABLE results file (jest/vitest JSON, JUnit XML); a stray log or
        # empty subdir would otherwise trigger the cold base build and still end
        # n/a. Same parser here, so the early decision matches the late one.
        try:
            return parse_results_dir(results_dir, os.getcwd()) is not None
        except Exception:  # noqa: BLE001 — an unreadable dir is "no results file"
            return False
    return False


def _changed_lines_mode() -> str:
    """``"off"``, ``"gate"`` or ``"shadow"`` (default) for ``MO_CHANGED_LINES``.

    Mirrors ``mini_ork.certify.codefix_terms.mode``: a typo never gates — only
    an explicit ``1``/``gate`` enables gate mode and only
    ``0``/``off``/``false``/``no`` disables the measurement entirely.
    """
    raw = str(os.environ.get("MO_CHANGED_LINES", "") or "").strip().lower()
    if raw in ("0", "off", "false", "no"):
        return "off"
    if raw in ("1", "gate"):
        return "gate"
    return "shadow"


def _changed_lines_python() -> str:
    """The interpreter to measure with (the verifier's own by default)."""
    return os.environ.get("MO_CHANGED_LINES_PYTHON") or sys.executable


def _changed_lines_timeout() -> float:
    """The measurement timeout in seconds (default 300, never non-positive).

    A malformed or non-positive value falls back to the default rather than
    raising: the measurement must never break a verifier run.
    """
    raw = os.environ.get("MO_CHANGED_LINES_TIMEOUT_S", "").strip()
    try:
        value = float(raw)
    except (TypeError, ValueError):
        return 300.0
    return value if value > 0 else 300.0


def _is_pytest_command(cmd) -> bool:
    """True when ``cmd`` drives pytest — the same detection the replay uses.

    ``detect_runners`` classifies pytest by substring, jest/vitest by shell
    word; checking its ``pytest`` membership keeps this decision in lockstep
    with ``_replay_applies``/``replay_check``. When the runner classifier is
    unavailable (no ``mini_ork`` on path), fall back to the same substring.
    """
    if _runner_detection_available():
        try:
            return "pytest" in detect_runners(cmd)
        except Exception:                       # pragma: no cover — defensive
            return "pytest" in (cmd or "")
    return "pytest" in (cmd or "")


def _measure_changed_lines(rep):
    """The ``changed_lines`` payload block for a replay PASS, or None.

    Called only after a pytest replay PASS (and only when the mode is not
    ``off``). Measures whether the overlap tests executed a changed Python
    statement and records:

      - ``would_block`` when the measurement is MEASURED, the change holds at
        least one executable statement, and NO overlap test touched it;
      - the merged ``overlap_touching`` ids.

    The helper is an instrument, never a gate: any exception is recorded as an
    ``UNVERIFIED`` block with ``would_block: false`` and never fails the run.
    """
    mode = _changed_lines_mode()
    if mode == "off":
        return None
    if not _is_pytest_command(CMD):
        return None

    # Resolve every env-reading value BEFORE the environment is scrubbed: the
    # base ref reads MINI_ORK_HOME/MINI_ORK_RUN_ID and both knobs below are
    # MO_* keys that `_child_env()` strips from the target's environment.
    base = _run_dir_base_ref() or "HEAD"
    python = _changed_lines_python()
    timeout_s = _changed_lines_timeout()
    overlap = sorted(rep.get("overlap") or [])
    # The measurement runs agent-authored tests inside the target repo, so it
    # must see the SAME scrubbed environment as every other target-repo test
    # execution (`run_suite` uses `_child_env()`, the replay uses
    # `scrubbed_test_env()`). `changed_lines.measure` snapshots
    # `dict(os.environ)` for its coverage subprocess, so this scope is what it
    # sees. See mini_ork/verify/test_env.py for the leak this closes.
    target_env = _child_env()
    scrub = {key: None for key in os.environ if key not in target_env}
    try:
        from mini_ork.context import scoped_environ
        from mini_ork.verify import changed_lines as _changed_lines
        with scoped_environ(scrub):
            report = _changed_lines.measure(
                os.getcwd(),
                base,
                overlap,
                python=python,
                timeout_s=timeout_s,
            )
        status = report.get("status")
        statements = report.get("statements_changed")
        touching = sorted(
            set(overlap) & set(report.get("tests_touching_change") or [])
        )
        would_block = (
            status == "MEASURED"
            and isinstance(statements, int)
            and statements > 0
            and not touching
        )
        return {
            "mode": mode,
            "status": status,
            "reason": report.get("reason", ""),
            "statements_changed": statements,
            "executed_changed": report.get("executed_changed"),
            "coverage_ratio": report.get("coverage_ratio"),
            "overlap_touching": touching,
            "would_block": would_block,
            # The interpreter that actually ran the measurement, so a gate
            # reader can tell it apart from the one in the target test command.
            "tool": report.get("tool"),
        }
    except Exception as exc:            # noqa: BLE001 — never fail the verifier
        return {
            "mode": mode,
            "status": "UNVERIFIED",
            "reason": f"{type(exc).__name__}: {exc}",
            "would_block": False,
        }


def _track_flake_registry(rep):
    """Record this replay and consult the per-repo flake registry.

    Returns the payload block ``{"mode", "recorded", "known_flaky",
    "would_block"}`` for a configured, non-off registry, else ``None``. The
    registry is an instrument, not a gate: every failure is swallowed here so
    an unwritable or unavailable registry can never fail a verifier run.
    """
    try:
        from mini_ork.verify import flake_registry as _flake_registry
        fr_mode = _flake_registry.mode()
    except Exception as exc:            # noqa: BLE001 — never fail the verifier
        # Recorded, not hidden: a broken registry must not read like "off".
        return {"mode": "error", "recorded": False, "known_flaky": [],
                "would_block": False, "error": f"{type(exc).__name__}: {exc}"}
    if fr_mode == "off":
        return None
    overlap = list(rep.get("overlap") or [])
    flaky_ids = list(rep.get("flaky") or [])
    recorded = False
    try:
        observed = sorted(set(overlap) | set(flaky_ids))
        rec = _flake_registry.record(
            os.getcwd(), flaky=flaky_ids, observed=observed,
            run_id=MINI_ORK_RUN_ID,
        )
        recorded = isinstance(rec, dict) and "error" not in rec
    except Exception:                   # noqa: BLE001 — never fail the verifier
        recorded = False
    try:
        hits = _flake_registry.known_flaky(os.getcwd(), overlap)
    except Exception:                   # noqa: BLE001 — never fail the verifier
        hits = []
    would_block = bool(overlap) and set(overlap).issubset(set(hits))
    return {
        "mode": fr_mode,
        "recorded": recorded,
        "known_flaky": hits,
        "would_block": would_block,
    }


def _run_replay_check():
    """Run the delta-gate replay. Returns the replay_check() dict, or None if skipped.

    Skip reasons: opt-out env var, certify unavailable, or no git repo.
    We never raise — the caller falls back to "post-patch green" (legacy
    semantics) so a missing dependency cannot wedge a verifier run.

    The base worktree carries the candidate's test files (overlay) so a
    fix that adds an untracked regression test still fails on the base —
    otherwise the delta gate would reject every "fix + new test" patch.
    The overlaid paths are stamped onto `replay.overlaid_tests` so the
    audit trail shows exactly what ran on the base.
    """
    if not _REPLAY_AVAILABLE or _replay_check is None:
        return None
    if os.environ.get("MO_CODEFIX_REPLAY", "1") == "0":
        return None
    candidate_cwd = os.getcwd()
    wt, overlaid = _attach_overlaid_worktree(candidate_cwd, _run_dir_base_ref())
    if wt is None:
        return None
    try:
        result = _replay_check(
            CMD,
            base_cwd=wt,
            candidate_cwd=candidate_cwd,
            candidate_log=REPLAY_CANDIDATE_LOG,
            base_log=REPLAY_BASE_LOG,
        )
        if isinstance(result, dict) and isinstance(result.get("replay"), dict):
            result["replay"]["overlaid_tests"] = overlaid
        return result
    except Exception as exc:                # pragma: no cover — defensive only
        sys.stderr.write(f"[test] replay raised: {exc}\n")
        return None
    finally:
        _detach_git_worktree(wt)


# ── Candidate diff recorder ─────────────────────────────────────────────
#
# Every code-fix verification judges a patch: the tracked changes plus every
# untracked (non-ignored) file in the target working tree, against the run's
# pre-implementer base. Recording that exact patch to <run_dir>/candidate.diff
# is what lets `mini_ork.verify.recheck` rebuild the verified tree instead of
# guessing it from `git diff HEAD` (which omits the untracked files a fix is
# often delivered as). The recorder is an instrument: it never changes the
# verdict, never adds a payload key, and every failure is swallowed into a
# `candidate_diff_error` note in the evidence log.
#
# Untracked files are made intent-to-add on a THROWAWAY COPY of the index
# (GIT_INDEX_FILE), so the real index — and the operator's staged state — is
# never written.


def _candidate_diff_enabled() -> bool:
    """Whether the recorder may write (``MO_CODEFIX_CANDIDATE_DIFF=0`` opts out)."""
    raw = os.environ.get("MO_CODEFIX_CANDIDATE_DIFF")
    if _knobs is not None:
        try:
            return _knobs.flag("MO_CODEFIX_CANDIDATE_DIFF", raw, True)
        except Exception:  # pragma: no cover  # fallback-guard: allow: the explicit parse below reads the same knob
            pass
    return str(raw).strip().lower() not in {"0", "off", "false", "no"}


def _git_index_path(cwd: str) -> str:
    """The repo's real index path (worktrees and GIT_INDEX_FILE respected)."""
    proc = subprocess.run(
        ["git", "rev-parse", "--git-path", "index"],
        cwd=cwd, capture_output=True, text=True,
    )
    if proc.returncode != 0:
        raise RuntimeError(
            f"git rev-parse failed: {(proc.stderr or '').strip()[:300]}"
        )
    path = proc.stdout.strip()
    if not path:
        raise RuntimeError("git rev-parse --git-path index produced no path")
    return path if os.path.isabs(path) else os.path.join(cwd, path)


def _candidate_diff_text(cwd: str, base: str) -> bytes:
    """``git diff --binary <base>`` of the working tree, untracked files included.

    Untracked, non-ignored files are added intent-to-add on a temporary copy
    of the real index so they appear in the diff; the real index is untouched
    and the temp index is removed in a ``finally``.
    """
    listed = subprocess.run(
        ["git", "ls-files", "--others", "--exclude-standard", "-z"],
        cwd=cwd, capture_output=True, text=True,
    )
    if listed.returncode != 0:
        raise RuntimeError(
            f"git ls-files failed: {(listed.stderr or '').strip()[:300]}"
        )
    untracked = [p for p in listed.stdout.split("\0") if p]

    tmp_dir = tempfile.mkdtemp(prefix="mo-candidate-diff-")
    try:
        tmp_index = os.path.join(tmp_dir, "index")
        real_index = _git_index_path(cwd)
        if os.path.exists(real_index):
            shutil.copyfile(real_index, tmp_index)
        env = dict(os.environ)
        env["GIT_INDEX_FILE"] = tmp_index
        if not os.path.exists(tmp_index):
            # No usable real index: seed the temp index from the base tree so
            # tracked files are diffed as tracked, never as additions.
            seeded = subprocess.run(
                ["git", "read-tree", base], cwd=cwd, env=env,
                capture_output=True, text=True,
            )
            if seeded.returncode != 0:
                raise RuntimeError(
                    "git read-tree failed: "
                    + (seeded.stderr or "").strip()[:300]
                )
        if untracked:
            added = subprocess.run(
                ["git", "add", "-N", "--", *untracked],
                cwd=cwd, env=env, capture_output=True, text=True,
            )
            if added.returncode != 0:
                raise RuntimeError(
                    "git add -N failed: "
                    + (added.stderr or "").strip()[:300]
                )
        diff = subprocess.run(
            ["git", "-c", "core.quotepath=false", "diff", "--binary", base],
            cwd=cwd, env=env, capture_output=True,
        )
        if diff.returncode != 0:
            raise RuntimeError(
                "git diff failed: "
                + (diff.stderr or b"").decode("utf-8", "replace").strip()[:300]
            )
        return diff.stdout
    finally:
        shutil.rmtree(tmp_dir, ignore_errors=True)


def _record_candidate_diff(run_dir: str, base: str) -> None:
    """Write ``<run_dir>/candidate.diff``; an empty diff clears a stale one."""
    text = _candidate_diff_text(os.getcwd(), base)
    target = os.path.join(run_dir, "candidate.diff")
    if not text.strip():
        try:
            os.unlink(target)
        except FileNotFoundError:
            pass
        return
    fd, tmp = tempfile.mkstemp(
        dir=run_dir, prefix=".candidate-", suffix=".diff.tmp"
    )
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(text)
        os.replace(tmp, target)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def _write_candidate_diff() -> None:
    """Record the exact patch this verifier judged to ``<run_dir>/candidate.diff``.

    Instrument only: never raises, never changes pass/reason, never adds a
    payload key. ``MO_CODEFIX_CANDIDATE_DIFF=0`` disables it. The base follows
    the replay's own convention — ``_run_dir_base_ref() or "HEAD"`` — so the
    ordinary uncommitted-diff run (dirty tree, ``pre-implementer-ref`` == HEAD)
    still records. A failure is swallowed into a ``candidate_diff_error`` note
    in the evidence log (mirrored to stderr).
    """
    if not _candidate_diff_enabled():
        return
    try:
        _record_candidate_diff(LOG_DIR, _run_dir_base_ref() or "HEAD")
    except Exception as exc:            # noqa: BLE001 — never fail the verifier
        note = f"candidate_diff_error: {type(exc).__name__}: {exc}\n"
        try:
            with open(LOG_PATH, "a", encoding="utf-8") as fh:
                fh.write(note)
        except OSError:
            pass
        try:
            sys.stderr.write(f"[test] {note}")
        except Exception:  # pragma: no cover  # fallback-guard: allow: the note is already in the evidence log; a closed stderr must not fail the verifier
            pass


def main():
    global BASE_RC, TARGET_WAIVER, FLAKE_REGISTRY, CHANGED_LINES

    FLAKE_REGISTRY = None
    CHANGED_LINES = None

    if not CMD:
        sys.stderr.write("[test] no test command detected — skipping (pass)\n")
        print(json.dumps({
            "verifier": "test", "pass": True, "evidence_path": None,
            "error_summary": "no test runner detected — skipped",
        }, separators=(",", ":"), ensure_ascii=False))
        return 0

    # Observability: record the resolved command at the top of the evidence
    # stream so an operator can tell whether the run's declared verification
    # command was used or detection fell through to a bare auto-detected
    # runner. stderr only — the emit()/emit_unverified() JSON payloads keep
    # their exact key set.
    sys.stderr.write(f"[test] cmd: {CMD}\n")

    # Say up front what the opt-out will cost. This used to surface only at the
    # publisher, after the implementer and every verifier had already been paid
    # for: a green run that could never publish.
    if os.environ.get("MO_CODEFIX_REPLAY", "1") == "0":
        if os.environ.get("MO_ALLOW_UNPROVEN_TARGET", "0") == "1":
            sys.stderr.write(
                "[test] note: replay opt-out — level `target` stays unproven and "
                "publishes under MO_ALLOW_UNPROVEN_TARGET=1 (recorded as a waiver)\n"
            )
        else:
            sys.stderr.write(
                "[test] WARNING: replay opt-out (MO_CODEFIX_REPLAY=0) leaves level "
                "`target` unproven — the publisher will ABSTAIN. Re-run with replay "
                "enabled, or set MO_ALLOW_UNPROVEN_TARGET=1 to publish with a "
                "recorded waiver.\n"
            )

    # ── Tamper guard (BEFORE the suite) ─────────────────────────────────
    # A patch that deletes/renames a test file or adds a skip marker to an
    # existing one weakens the suite. Refuse before running anything so the
    # revise loop sees the refusal as immediate feedback.
    if os.environ.get("MO_ALLOW_TEST_CHANGES", "0") != "1":
        violated, reason = _check_tests_tamper(os.getcwd())
        if violated:
            return emit(False, f"tests weakened: {reason}", "")

    # ── Post-patch run (current working tree = patched) ──────────────────
    sys.stderr.write(f"[test] running: {CMD}\n")
    post_env = _child_env()
    # A command with no pytest/jest/vitest runner may still prove applicability
    # by writing a results file, so give it a dir to write into. The dir is
    # removed after the replay decision (below) so a cold run cannot leak TMPDIR
    # space the way the disk incident did. pytest/jest/vitest commands are
    # unchanged — their adapters already own the results-file contract.
    results_dir = None
    if _runner_detection_available() and not detect_runners(CMD):
        results_dir = tempfile.mkdtemp(prefix="mo-verifier-results-")
        post_env["MINI_ORK_TEST_RESULTS_DIR"] = results_dir

    try:
        post_rc = run_suite(LOG_PATH, env=post_env)

        # Record the exact patch this run judged (tracked + untracked, real
        # index untouched) so `mini_ork.verify.recheck` can rebuild it later.
        # An instrument only: it never raises, never changes the verdict, and
        # adds no payload key.
        _write_candidate_diff()

        if post_rc == 0:
            # ── Replay applicability (decided BEFORE any base worktree) ─────
            # Whether the delta-gate replay applies is a property of the command
            # and of what this post-patch run produced; it never needs a base
            # run. Deciding it here avoids a cold base build (the disk incident)
            # and records `replay_applicable: false` even under the
            # `MO_CODEFIX_REPLAY=0` opt-out (the false-withhold incident). The
            # emission below is byte-identical to the late twin in oracle.py, so
            # levels.py maps it to `target: n/a` exactly as before.
            if not _replay_applies(CMD, results_dir, LOG_PATH):
                return emit_unverified(
                    post_rc,
                    "replay supports pytest, jest, vitest, or a results file; "
                    "none produced for this command",
                    replay=None, replay_applicable=False,
                )
            # ── Delta-gate replay: a green suite that doesn't exercise the bug is theatre ──
            if os.environ.get("MO_CODEFIX_REPLAY", "1") == "0":
                # The opt-out is honest, not silent: it names the instrument it
                # turned off so the level deriver can report "target disabled"
                # rather than the indistinguishable "target not proven".
                TARGET_WAIVER = "replay disabled by MO_CODEFIX_REPLAY=0"
                return _green_pass(
                    "post-patch suite green (replay opt-out: MO_CODEFIX_REPLAY=0)",
                    post_rc,
                )
            replay_result = _run_replay_check()
            if replay_result is None:
                return _green_pass("post-patch suite green (replay skipped: certify unavailable or not a git repo)", post_rc)
            # ── Flake registry: record this replay, consult the history ─────
            rep = replay_result.get("replay") or {}
            FLAKE_REGISTRY = _track_flake_registry(rep)
            if (replay_result.get("passed")
                    and FLAKE_REGISTRY is not None
                    and FLAKE_REGISTRY["mode"] == "enforce"
                    and FLAKE_REGISTRY["would_block"]):
                return emit_unverified(
                    post_rc,
                    "overlap rests only on tests with a flake history: "
                    + ", ".join(FLAKE_REGISTRY["known_flaky"]),
                    replay=rep,
                    flag="flake_registry_unverified",
                )
            # ── Changed-line coverage: did the overlap exercise the change? ──
            # An instrument only: it records `changed_lines` in the payload and
            # never touches `pass`. `levels.py` is the consumer that gates.
            if replay_result.get("passed"):
                CHANGED_LINES = _measure_changed_lines(rep)
            if replay_result.get("unverified"):
                return emit_unverified(post_rc, replay_result["reason"],
                                       replay=replay_result.get("replay"),
                                       replay_applicable=replay_result.get("applicable"))
            if replay_result["passed"]:
                if replay_result.get("weak"):
                    return _green_pass("post-patch suite green; replay: tests exercise the change",
                                       post_rc, replay=replay_result["replay"], require_adequate=True)
                return _green_pass("post-patch suite green; replay: tests exercise the change",
                                   post_rc, replay=replay_result["replay"])
            # Before refuting: a base load failure of a module the candidate
            # ADDED (the overlay carried the test, but the new module is not on
            # the base) means the test DOES exercise the change — the base could
            # not even import it. Recast those ids as base-failed (#16).
            promoted = _promote_base_load_failure(
                replay_result, candidate_cwd=os.getcwd(), base_ref=_run_dir_base_ref(),
            )
            if promoted is not None:
                return _green_pass(promoted["reason"], post_rc, replay=promoted["replay"])
            return emit(False, _unexercised_reason(replay_result), post_rc,
                        replay=replay_result["replay"])

        # ── Post-patch failed → establish a baseline to attribute blame ───────
        # Baseline = the run's pre-implementer ref (HEAD when the run carries
        # none) run in a throwaway worktree so the real working directory is
        # never mutated. Only reached when post-patch is red.
        # The baseline worktree must also carry the candidate's test files: a
        # candidate that ADDS a new regression test will not "pre-exist" on HEAD,
        # so without the overlay the baseline would be misleadingly green for
        # tests that were already failing on the candidate.
        in_git = subprocess.run(["git", "rev-parse", "--is-inside-work-tree"],
                                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL).returncode == 0
        base_wt = None
        if os.environ.get("MO_TEST_BASELINE", "1") != "0" and in_git:
            base_wt, _ = _attach_overlaid_worktree(os.getcwd(), _run_dir_base_ref())

        try:
            if base_wt:
                with open(BASE_LOG, "wb") as fh:
                    BASE_RC = subprocess.run(CMD, shell=True, cwd=base_wt, stdout=fh,
                                             stderr=subprocess.STDOUT,
                                             env=_child_env()).returncode

            if BASE_RC == "":
                # Could not establish a baseline → fall back to absolute gating (do not hide a regression).
                return emit(False, "post-patch failing; no baseline established (absolute gate)", post_rc)
            unrunnable = _baseline_unrunnable(BASE_RC, BASE_LOG)
            if unrunnable:
                # NOT a red baseline — the test runner never started (load
                # refusal via the jest-guard rc=77, missing deps rc=127, …).
                # Checked BEFORE the legacy hatch so that hatch can never
                # blanket-pass a baseline that never ran.
                #
                # An un-attributable result must ABSTAIN, not fail: `emit()`
                # exits 1, which the executor's revise loop reads as a fixable
                # gate failure and answers with a full implementer round — spent
                # on an environment collision the patch cannot fix. Route it
                # through the abstention contract (exit 0, `status: unverified`)
                # exactly like the replay/adequacy abstentions, so the gate
                # neither rolls back nor certifies and no revise round is burned.
                sys.stderr.write(f"[test] {unrunnable} — cannot attribute; abstaining\n")
                return emit_unverified(
                    post_rc,
                    f"{unrunnable} — cannot attribute the failure; rerun needed",
                    flag="base_unrunnable",
                )
            if BASE_RC != 0:
                # Baseline ALSO fails. Decide per test instead of blanket-passing
                # (a patch that breaks MORE tests in an already-red suite must not
                # be certified). `MO_TEST_LEGACY_RED_BASE=1` restores the old pass
                # as an explicit escape hatch.
                if os.environ.get("MO_TEST_LEGACY_RED_BASE", "0") == "1":
                    sys.stderr.write(f"[test] baseline (HEAD) also fails rc={BASE_RC} — legacy red-base escape hatch\n")
                    return emit(True, "pre-existing failure: baseline (HEAD) also fails — uninformative test env, not caused by this patch", post_rc)
                return _judge_red_base(post_rc, base_wt)
            # Baseline green, post red → the patch broke something.
            return emit(False, "regression: baseline (HEAD) passed but post-patch fails", post_rc)
        finally:
            _detach_git_worktree(base_wt)
    finally:
        if results_dir:
            shutil.rmtree(results_dir, ignore_errors=True)


if __name__ == "__main__":
    sys.exit(main())

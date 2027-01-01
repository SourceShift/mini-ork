#!/usr/bin/env python3
"""mini_ork_worktree.py — worktree-first dev for mini-ork (Python port).

Keep `main` clean: never branch/commit implementation work in the main
checkout. Each task gets its own worktree + branch; when green it rebases onto
origin/main and pushes straight to main; then the worktree is torn down.

Successor to the shell original `scripts/mini-ork-worktree.sh`, which this port
replaced and which was deleted on 2026-10-17 (bash-removal Phase 4). Same subcommands,
claim registry location + format ($WORKTREES_DIR/.ownership, TSV slug<TAB>path),
ALLOW_WORKTREE_BRANCH_CREATE=1 for `git worktree add` (the reference-transaction
guard requires it), stderr message shapes, and exit codes (1 = error, 2 = usage).

Usage:
  scripts/mini_ork_worktree.py create <slug> [--owns <path>...] [--branch <name>]
  scripts/mini_ork_worktree.py merge  [<slug>]        # rebase origin/main, test, push HEAD:main
  scripts/mini_ork_worktree.py clean  <slug>          # remove worktree + delete branch + release claims
  scripts/mini_ork_worktree.py owners [--json]        # list active file claims
  scripts/mini_ork_worktree.py release <slug>         # drop a slug's claims
  scripts/mini_ork_worktree.py list                   # git worktree list
  scripts/mini_ork_worktree.py conflicts [--json] [--test-cmd CMD]
                                                      # trial-merge every live branch

Dev loop:
  create → work + commit in the worktree → merge (green-gated push to main) → clean

--owns <path> (repeatable) CLAIMS those paths; creation is refused if a claim
overlaps a live worktree's claim (path-prefix aware). Released on `clean`/`release`
or when the worktree dir disappears.
"""

from __future__ import annotations

import itertools
import json
import os
import re
import subprocess
import sys
import tempfile
import time
from collections.abc import Iterable, Iterator
from pathlib import Path

DEFAULT_WORKTREES_DIR = "/Volumes/docker-ssd/ps/mini-ork-worktrees"
DEFAULT_TEST_CMD = "python3 -m pytest -q"

# The engine checkout that RUNS this merge — deliberately not ``ROOT``, which
# may be a throwaway clone (tests) or a stale local main. The guards below run
# the engine's own scanner and risk check, so a branch cannot weaken them.
ENGINE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def _engine_python() -> str:
    """The engine's own interpreter when it has a venv, else this one.

    ``merge_risk`` needs PyYAML; a bare system python may not have it. Prefer
    the engine venv so the check runs where the engine's dependencies live.
    """
    venv_python = os.path.join(ENGINE, ".venv", "bin", "python")
    return venv_python if os.access(venv_python, os.X_OK) else sys.executable


def die(msg: str) -> "SystemExit":
    print(f"[mo-worktree] {msg}", file=sys.stderr)
    raise SystemExit(1)


def _merge_lock_path() -> str:
    return os.environ.get(
        "MINI_ORK_WORKTREE_LOCK",
        os.path.join(os.environ.get("TMPDIR", "/tmp"), "mini-ork-worktree.lockdir"))


class _merge_lock:
    """Serialise a rebase→push critical section across processes.

    Two merges that interleave a rebase and a push land a non-fast-forward or
    push a branch rebased onto a stale main. The lock is an mkdir, so every
    process on the machine sees it. Held only across fetch→rebase→push, never
    across the green gate (which runs for minutes and would block every other
    worktree command for that whole time).
    """

    def __init__(self, path: str, wait_s: float = 120.0) -> None:
        self.path, self.wait_s, self._held = path, wait_s, False

    def __enter__(self) -> "_merge_lock":
        deadline = time.monotonic() + self.wait_s
        while True:
            try:
                os.mkdir(self.path)
                self._held = True
                return self
            except FileExistsError:
                if time.monotonic() >= deadline:
                    die(f"timed out after {self.wait_s:.0f}s waiting for the "
                        f"worktree lock {self.path}; remove it if no worktree "
                        f"command is running")
                time.sleep(0.2)
            except OSError as exc:
                die(f"cannot take the worktree lock {self.path}: {exc}")

    def __exit__(self, *_exc) -> bool:
        if self._held:
            try:
                os.rmdir(self.path)
            except OSError:
                pass
        return False


def git(*args: str, cwd: str | None = None, check: bool = True,
        capture: bool = False, env: dict | None = None) -> subprocess.CompletedProcess:
    return subprocess.run(
        ["git", *args],
        cwd=cwd,
        check=check,
        text=True,
        stdout=subprocess.PIPE if capture else None,
        stderr=subprocess.PIPE if capture else None,
        env=env,
    )


def detect_root() -> str:
    """The main checkout: the worktree currently on `main`."""
    try:
        out = git("worktree", "list", "--porcelain", check=True, capture=True).stdout
    except (subprocess.CalledProcessError, OSError):
        return ""
    wt = ""
    for line in out.splitlines():
        if line.startswith("worktree "):
            wt = line.split(" ", 1)[1]
        elif line.startswith("branch ") and line.split(" ", 1)[1] == "refs/heads/main":
            return wt
    return ""


ROOT = os.environ.get("MINI_ORK_ROOT") or detect_root()
WORKTREES_DIR = os.environ.get("MINI_ORK_WORKTREES_DIR", DEFAULT_WORKTREES_DIR)
BRANCH_PREFIX = os.environ.get("MINI_ORK_BRANCH_PREFIX", "wt")
OWNERSHIP_FILE = os.environ.get("MINI_ORK_OWNERSHIP_FILE",
                                os.path.join(WORKTREES_DIR, ".ownership"))


def sanitize_slug(slug: str) -> str:
    slug = re.sub(r"[^A-Za-z0-9._-]", "-", slug)
    # bash ${slug##-} / ${slug%%-}: strip exactly one leading/trailing dash.
    if slug.startswith("-"):
        slug = slug[1:]
    if slug.endswith("-"):
        slug = slug[:-1]
    if not slug:
        die("slug must contain at least one alphanumeric character")
    return slug


def assert_root() -> None:
    if not ROOT:
        die("could not locate the main worktree; set MINI_ORK_ROOT")
    if not os.path.isdir(os.path.join(ROOT, ".git")):
        rc = subprocess.run(["git", "-C", ROOT, "rev-parse", "--git-dir"],
                            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                            check=False).returncode
        if rc != 0:
            die(f"ROOT is not a git checkout: {ROOT}")


def _supersede_gates(target_dir: str, note: str) -> list[str]:
    """Close pending retry gates bound to a just-merged/removed worktree.

    Stays standalone by intent (no top-level ``mini_ork`` import): bootstrap
    ROOT onto ``sys.path`` at the call site and fail soft — a gate problem
    must never fail an operation that already succeeded. Returns the closed
    run ids (``[]`` when the package is unavailable or nothing matched).
    """
    home = os.environ.get("MINI_ORK_HOME") or os.path.join(ROOT, ".mini-ork")
    try:
        if ROOT and ROOT not in sys.path:
            sys.path.insert(0, ROOT)
        from mini_ork.recovery import retry_notify
        return retry_notify.supersede_gates_for_target(home, target_dir, note)
    except Exception as exc:
        # Fail soft, but visibly: a stale ROOT checkout (local main lags
        # origin after a push) may lack the helper, leaving gates open.
        print(f"[mo-worktree] warn: retry gates for {target_dir} not closed: "
              f"{type(exc).__name__}: {exc}", file=sys.stderr)
        return []


# ── CAID file-ownership registry ───────────────────────────────────────────

def normalize_path(p: str) -> str:
    if p.startswith("./"):
        p = p[2:]
    return p.rstrip("/")


def paths_overlap(a: str, b: str) -> bool:
    a, b = normalize_path(a), normalize_path(b)
    if a == b:
        return True
    return (b + "/").startswith(a + "/") or (a + "/").startswith(b + "/")


def _read_ownership() -> list[tuple[str, str]]:
    if not os.path.isfile(OWNERSHIP_FILE):
        return []
    rows = []
    with open(OWNERSHIP_FILE, encoding="utf-8") as f:
        for line in f:
            parts = line.rstrip("\n").split("\t")
            if len(parts) >= 2 and parts[0]:
                rows.append((parts[0], parts[1]))
    return rows


def _write_ownership(rows: list[tuple[str, str]]) -> None:
    with open(OWNERSHIP_FILE, "w", encoding="utf-8") as f:
        for slug, path in rows:
            f.write(f"{slug}\t{path}\n")


def prune_ownership() -> None:
    if not os.path.isfile(OWNERSHIP_FILE):
        return
    _write_ownership([
        (slug, path) for slug, path in _read_ownership()
        if os.path.isdir(os.path.join(WORKTREES_DIR, slug))
    ])


def assert_no_ownership_conflict(slug: str, claims: list[str]) -> None:
    prune_ownership()
    for rslug, rpath in _read_ownership():
        if rslug == slug:
            continue
        for claim in claims:
            if paths_overlap(claim, rpath):
                die(f"ownership conflict: '{claim}' overlaps '{rpath}' held by live "
                    f"worktree '{rslug}'. Pick a non-overlapping surface, wait for "
                    f"'{rslug}' to merge, or 'release {rslug}' if it's stale.")


def register_ownership(slug: str, claims: list[str]) -> None:
    os.makedirs(WORKTREES_DIR, exist_ok=True)
    with open(OWNERSHIP_FILE, "a", encoding="utf-8") as f:
        for claim in claims:
            f.write(f"{slug}\t{normalize_path(claim)}\n")


def release_ownership(slug: str) -> None:
    if not os.path.isfile(OWNERSHIP_FILE):
        return
    _write_ownership([(rslug, rpath) for rslug, rpath in _read_ownership()
                      if rslug != slug])


def list_owners(json_mode: bool) -> None:
    prune_ownership()
    rows = _read_ownership()
    if json_mode:
        print(json.dumps([{"slug": slug, "path": path} for slug, path in rows],
                         separators=(",", ":")))
    elif rows:
        for slug, path in rows:
            print(f"{slug}\t{path}")
    else:
        print("(no active claims)")


# ── OSS guard: refuse to publish unclaimed paths or confidential material ───
# `main` is public. Before `merge` rebases this branch's own commits onto
# origin/main and pushes them, two cheap, deterministic checks run at that one
# choke point: the branch must stay inside its --owns claims, and its added
# lines must carry no confidential terms or credential shapes. Both run after
# the rebase (so `origin/main..HEAD` is exactly the branch's own commits) and
# before the green gate and `git push` — a refusal pushes nothing.
#
# The content check scans EVERY commit's patch plus every commit message, not
# just the net diff: a secret added in one commit and removed in the next still
# lands in public history once pushed.

# One private-terms file (one regex per line), untracked and never committed:
# the names it holds are themselves sensitive, so a refusal names a private
# match only by its line number in the file. Absent file ⇒ ignored.
_TERMS_FILE = "oss-guard-terms.txt"

# Generic, OSS-safe terms only. Product/company/person names belong in the
# private terms file — never in this code, the tests, the docs or the kickoff.
_CONFIDENTIAL_RE = (
    r"fundrais|investor|pitch[ -]?deck|venture capital|\bvaluation\b"
    r"|seed round|term sheet|@gmail\.com"
)

# Credential shapes. Each alternative is a named group so a refusal can name
# WHICH shape matched without ever echoing the secret itself.
_CREDENTIAL_RE = re.compile(
    r"(?P<openai_key>sk-[A-Za-z0-9_-]{24,})"
    r"|(?P<github_pat>ghp_[A-Za-z0-9]{30,})"
    r"|(?P<github_fine_grained_pat>github_pat_[A-Za-z0-9_]{30,})"
    r"|(?P<aws_access_key>AKIA[0-9A-Z]{16})"
    r"|(?P<slack_token>xox[bpa]-[A-Za-z0-9-]{10,})"
    r"|(?P<private_key>-----BEGIN [A-Z ]*PRIVATE KEY)"
)

# A credential-shaped value that names itself a fixture is not a leak
# (`sk-test-value-never-shown-…`). Scoped to the matched value, not the line,
# so `key = "sk-live-…"  # not a test` is still refused.
_FIXTURE_WORDS = ("test", "fake", "dummy", "example")

# The guard's own definition and tests necessarily spell out the terms and
# key shapes they refuse; their added lines are not scanned.
_OSS_SELF = ("scripts/mini_ork_worktree.py", "tests/unit/test_merge_oss_guard.py")

_HUNK_RE = re.compile(r"^@@ -\d+(?:,\d+)? \+(\d+)(?:,\d+)? @@")
_FILE_HEADER_RE = re.compile(r"^\+\+\+ b/(.+)$")


# Pin the diff format against user/repo config: colour (color.ui=always would
# prefix every line with an ANSI escape and make the scan fail open), external
# diff drivers, textconv, noprefix/mnemonic prefixes and rename detection.
_PLAIN_DIFF = ("--no-color", "--no-ext-diff", "--no-textconv", "--no-renames",
               "--src-prefix=a/", "--dst-prefix=b/")


def _branch_paths(wt: str) -> list[str]:
    """Paths this branch changes vs origin/main, i.e. its own commits.

    ``--no-renames``: a rename out of an unclaimed path lists that path too.
    """
    out = git("-C", wt, "-c", "core.quotepath=off", "diff", "--name-only",
              "--no-renames", "origin/main...HEAD", capture=True).stdout
    return [p for p in out.splitlines() if p.strip()]


def _added_lines(diff_text: str) -> Iterator[tuple[str, int, str]]:
    """Yield ``(path, lineno, text)`` for every added line of a patch.

    Same walk as ``mini_ork/review/lenses.py::check_secret_patterns`` (path from
    the ``+++ b/`` header, new-file line numbers from each ``@@`` hunk), but
    hunk-aware: inside a hunk every ``+`` line is content, so an added line
    that itself starts with ``++`` is scanned rather than mistaken for a file
    header. Anything that is not ``+``/``-``/`` ``/``\\`` ends the hunk. Kept
    local on purpose — this script is standalone and does not import
    ``mini_ork``.
    """
    path = "?"
    lineno = 0
    in_hunk = False
    for raw in diff_text.split("\n"):
        if in_hunk:
            if raw.startswith("+"):
                yield path, lineno, raw[1:]
                lineno += 1
                continue
            if raw.startswith(" "):
                lineno += 1
                continue
            if raw.startswith(("-", "\\")):
                continue  # removed lines and "\ No newline" keep the counter
            in_hunk = False  # fall through: a header, a new hunk, a commit line
        hunk = _HUNK_RE.match(raw)
        if hunk:
            lineno = int(hunk.group(1))
            in_hunk = True
            continue
        header = _FILE_HEADER_RE.match(raw)
        if header:
            path = header.group(1)


def _message_lines(wt: str) -> Iterator[tuple[str, int, str]]:
    """Yield ``("commit <sha> message", lineno, text)`` for each branch commit."""
    out = git("-C", wt, "log", "--format=%h%x01%B%x00", "origin/main..HEAD",
              capture=True).stdout
    for record in out.split("\x00"):
        sha, sep, body = record.strip("\n").partition("\x01")
        if not sep:
            continue
        for i, line in enumerate(body.splitlines(), 1):
            yield f"commit {sha} message", i, line


def _oss_terms_path() -> str:
    home = os.environ.get("MINI_ORK_HOME") or os.path.join(ROOT, ".mini-ork")
    return os.path.join(home, _TERMS_FILE)


def _confidential_patterns() -> list[tuple[str, str]]:
    """``(regex, label)`` pairs: the committed generic regex plus private terms.

    A generic match is labelled by its matched text; a private term only as
    ``private term #<line>``, so the sensitive name never reaches a log.
    """
    patterns = [(_CONFIDENTIAL_RE, "")]
    terms = _oss_terms_path()
    if os.path.isfile(terms):
        with open(terms, encoding="utf-8") as f:
            for n, line in enumerate(f, 1):
                if line.strip():
                    patterns.append((line.strip(), f"private term #{n}"))
    return patterns


def _is_fixture_value(value: str) -> bool:
    low = value.lower()
    return any(word in low for word in _FIXTURE_WORDS)


def _scan(lines: Iterable[tuple[str, int, str]]) -> list[str]:
    """``path:line matches <term>`` notes for lines that must not ship.

    The offending line is never included — only the location and the matched
    generic term, a private term's number, or the credential shape's name — so
    neither a secret nor a private name is echoed.
    """
    patterns = _confidential_patterns()
    found: list[str] = []
    for path, lineno, line in lines:
        if path in _OSS_SELF:
            continue
        for pat, label in patterns:
            m = re.search(pat, line, re.IGNORECASE)
            if m:
                found.append(f"{path}:{lineno} matches {label or m.group(0)}")
        for m in _CREDENTIAL_RE.finditer(line):
            if not _is_fixture_value(m.group(0)):
                found.append(f"{path}:{lineno} matches {m.lastgroup}")
    return list(dict.fromkeys(found))


def _oss_findings(diff_text: str) -> list[str]:
    """Findings for the added lines of one patch text."""
    return _scan(_added_lines(diff_text))


def _summarize(findings: list[str], limit: int = 10) -> str:
    shown = "; ".join(findings[:limit])
    if len(findings) > limit:
        shown += f" (+{len(findings) - limit} more)"
    return shown


def _check_claims(slug: str, wt: str) -> None:
    """A claimed worktree may only merge paths it claimed (or its kickoff)."""
    claims = [path for rslug, path in _read_ownership() if rslug == slug]
    if not claims:
        return  # old worktree, created without --owns: nothing to enforce
    allowed_kickoff = f"kickoffs/auto/{slug}.md"
    outside = [
        p for p in _branch_paths(wt)
        if normalize_path(p) != allowed_kickoff
        and not any(paths_overlap(p, claim) for claim in claims)
    ]
    if not outside:
        return
    if os.environ.get("MO_MERGE_ALLOW_UNCLAIMED") == "1":
        print(f"[mo-worktree] warn: MO_MERGE_ALLOW_UNCLAIMED=1 — merging "
              f"{len(outside)} unclaimed path(s): {', '.join(outside)}",
              file=sys.stderr)
        return
    die(f"merge refused: {len(outside)} path(s) outside this worktree's "
        f"claims: {', '.join(outside)} — add --owns or drop them")


def _check_oss_content(wt: str) -> None:
    """No confidential term or credential shape may reach the public main.

    Every branch commit's own patch is scanned (history, not the net diff),
    then every commit message.
    """
    history = git("-C", wt, "-c", "core.quotepath=off", "log", "-p",
                  *_PLAIN_DIFF, "--format=commit %H", "origin/main..HEAD",
                  capture=True).stdout
    found = _oss_findings(history) + _scan(_message_lines(wt))
    if not found:
        return
    if os.environ.get("MO_MERGE_ALLOW_OSS") == "1":
        print(f"[mo-worktree] warn: MO_MERGE_ALLOW_OSS=1 — allowing "
              f"{len(found)} confidential/secret finding(s) into the public "
              f"main: {_summarize(found)}", file=sys.stderr)
        return
    die(f"merge refused: {len(found)} confidential/secret finding(s): "
        f"{_summarize(found)} — remove it, or set MO_MERGE_ALLOW_OSS=1 only "
        f"for a reviewed public mention")


def _oss_guard(wt: str, slug: str) -> None:
    """The single choke point: claims first, then content. Fails closed."""
    _check_claims(slug, wt)
    _check_oss_content(wt)


# ── merge-time gates: test-gaming scan + risk tiers ────────────────────────
# Both run the ENGINE's copy of the check (never the branch's), as a
# subprocess so this driver keeps its "no top-level mini_ork import" promise.
# A branch therefore cannot weaken the check it is being checked by.

def _guard_env() -> dict:
    env = os.environ.copy()
    existing = env.get("PYTHONPATH", "")
    env["PYTHONPATH"] = os.pathsep.join(p for p in (ENGINE, existing) if p)
    return env


def _forward(proc: subprocess.CompletedProcess) -> str:
    """Echo a guard's output unchanged; return its stdout for inspection."""
    out = proc.stdout or ""
    if out:
        sys.stdout.write(out)
        if not out.endswith("\n"):
            sys.stdout.write("\n")
    if proc.stderr:
        sys.stderr.write(proc.stderr)
    return out


def _gaming_guard(wt: str) -> None:
    """Refuse production test-gaming patterns (``gaming_scan``). Fails closed.

    ``MO_MERGE_ALLOW_TEST_PROBE=1`` is the reviewed override for a person who
    has read the findings; it is announced so the bypass is visible in logs.
    """
    scan = os.path.join(ENGINE, "mini_ork", "verify", "gaming_scan.py")
    if not os.path.isfile(scan):
        return
    if os.environ.get("MO_MERGE_ALLOW_TEST_PROBE") == "1":
        print("[mo-worktree] warn: MO_MERGE_ALLOW_TEST_PROBE=1 — allowing "
              "test-gaming patterns into main (a person must have read them)",
              file=sys.stderr)
        return
    proc = subprocess.run(
        [_engine_python(), "-m", "mini_ork.verify.gaming_scan",
         "--git-range", "origin/main...HEAD", "--repo", wt],
        cwd=ENGINE, env=_guard_env(), check=False, capture_output=True, text=True,
    )
    _forward(proc)
    if proc.returncode == 1:
        die("test-gaming patterns in production code (above); fix them. A "
            "person who has read them may set MO_MERGE_ALLOW_TEST_PROBE=1")
    if proc.returncode != 0:
        die(f"test-gaming scan failed to run (rc={proc.returncode}); refusing "
            f"to merge unscanned")


def _risk_guard(wt: str, slug: str) -> bool:
    """Gate a high-tier change on a person's patch-bound approval.

    Returns ``True`` when the branch is high tier and approved (so the caller
    re-checks after the in-lock rebase), ``False`` when it is low tier. Any
    refusal or failure raises ``SystemExit`` via ``die`` — fails closed.
    """
    module = os.path.join(ENGINE, "mini_ork", "gates", "merge_risk.py")
    if not os.path.isfile(module):
        return False
    proc = subprocess.run(
        [_engine_python(), "-m", "mini_ork.gates.merge_risk", "check",
         "--worktree", wt, "--slug", slug],
        cwd=ENGINE, env=_guard_env(), check=False, capture_output=True, text=True,
    )
    out = _forward(proc)
    if proc.returncode == 0:
        return "risk tier: high" in out
    if proc.returncode == 1:
        die("merge refused: high-risk change without a person's approval "
            "(see above)")
    die(f"risk check failed to run (rc={proc.returncode}); refusing to merge "
        f"unchecked")


# ── Concord registration (best-effort, fail-open) ─────────────────────────
# A worktree is registered with ContextNest as principal agent:wt-<slug>, with
# its --owns claims as labels, so the per-turn precheck can flag edits inside
# the worktree that fall outside its claimed surface (Concord P2d, audit mode).
# Inline urllib on purpose: this script stays standalone (no mini_ork import,
# runs under the system python3 that `make` resolves).

def _concord(method: str, principal: str, body: dict | None = None) -> None:
    if os.environ.get("MO_CONCORD", "1") == "0":
        return
    import urllib.parse
    import urllib.request
    base = os.environ.get("CN_BASE_URL", "http://127.0.0.1:28080").rstrip("/")
    url = f"{base}/api/v1/coord/principals/{urllib.parse.quote(principal, safe='')}"
    data = json.dumps(body).encode() if body is not None else None
    headers = {"Content-Type": "application/json"} if data is not None else {}
    req = urllib.request.Request(url, data=data, method=method, headers=headers)
    try:
        timeout = float(os.environ.get("CN_COORD_TIMEOUT_SEC", "2"))
        urllib.request.urlopen(req, timeout=timeout).read()
    except Exception:
        pass  # Concord must never block worktree create/clean


def _worktree_principal(slug: str) -> str:
    return f"agent:wt-{slug}"[:134]


# ── commands ───────────────────────────────────────────────────────────────

def create_worktree(slug: str, opts: list[str]) -> None:
    branch = ""
    owns: list[str] = []
    i = 0
    while i < len(opts):
        if opts[i] == "--owns":
            if i + 1 >= len(opts):
                die("--owns requires a path")
            owns.append(opts[i + 1])
            i += 2
        elif opts[i] == "--branch":
            if i + 1 >= len(opts):
                die("--branch requires a name")
            branch = opts[i + 1]
            i += 2
        else:
            die(f"unknown create option: {opts[i]}")
    assert_root()
    safe_slug = sanitize_slug(slug)
    if not branch:
        branch = f"{BRANCH_PREFIX}/{safe_slug}"
    wt = os.path.join(WORKTREES_DIR, safe_slug)

    if owns:
        assert_no_ownership_conflict(safe_slug, owns)
    if os.path.exists(wt):
        die(f"worktree path already exists: {wt}")
    os.makedirs(WORKTREES_DIR, exist_ok=True)

    # Sync to origin/main so the branch starts from the latest published tip.
    git("-C", ROOT, "fetch", "--quiet", "origin", "main", check=False)
    base = git("-C", ROOT, "rev-parse", "--verify", "--quiet", "origin/main",
               check=False, capture=True).stdout.strip()
    if not base:
        base = git("-C", ROOT, "rev-parse", "HEAD", capture=True).stdout.strip()
    # ALLOW_WORKTREE_BRANCH_CREATE=1 satisfies the reference-transaction guard.
    env = {**os.environ, "ALLOW_WORKTREE_BRANCH_CREATE": "1"}
    git("-C", ROOT, "worktree", "add", "-b", branch, wt, base, env=env)

    if owns:
        register_ownership(safe_slug, owns)
        print(f"[mo-worktree] claimed: {' '.join(owns)}", file=sys.stderr)
    _concord("PUT", _worktree_principal(safe_slug), {
        "harness": "worktree", "cwd": wt, "worktree": wt,
        "labels": {"kind": "worktree", "branch": branch,
                   "owns": [normalize_path(c) for c in owns]},
    })
    print(f"[mo-worktree] ready: {wt}  (branch {branch})")


def _patch_id(wt: str) -> str:
    """``git patch-id --stable`` of ``origin/main...HEAD``, or ``""``.

    A standalone duplicate of ``mini_ork.gates.merge_risk.branch_patch_id``:
    this driver keeps its "no top-level mini_ork import" promise (it runs under
    the system ``python3`` that ``make`` resolves), so the same identity is
    computed here rather than imported. The three-dot range is the patch
    ``run_gate`` reviews (``merge-base..HEAD``); a clean rebase leaves it
    unchanged, which is what lets the pre-lock review satisfy the in-lock hook.

    The diff is *piped* into ``patch-id`` exactly as the gate does it. ``Popen``
    rather than the ``git()`` helper keeps this off a caller's ``subprocess.run``
    seam and avoids buffering the whole diff in this process.
    """
    diff = subprocess.Popen(
        ["git", "-C", wt, "diff", "--no-color", "--no-renames",
         "origin/main...HEAD"],
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
    )
    pid = subprocess.Popen(
        ["git", "-C", wt, "patch-id", "--stable"],
        stdin=diff.stdout,
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        text=True,
    )
    if diff.stdout is not None:
        diff.stdout.close()
    out, _ = pid.communicate()
    if diff.wait() != 0 or pid.returncode != 0:
        return ""
    tokens = (out or "").split()
    return tokens[0] if tokens else ""


# Duplicated by value from ``mini_ork/review/gate.py`` (``CACHE_REL`` and
# ``CACHE_TTL_S``): this driver keeps its "no top-level mini_ork import"
# promise, so the cache contract is mirrored here rather than imported.
_REVIEW_CACHE_REL = os.path.join("state", "pre-push-review-cache.json")
_REVIEW_CACHE_TTL_S = 7 * 86400


def _review_cached(pid: str, *, written_since: int | None = None) -> bool:
    """True only when ``pid`` has a fresh terminal review in the gate's cache.

    The gate writes ``<home>/state/pre-push-review-cache.json`` only for a
    review that actually ran and did not degrade (see ``mini_ork/review/
    gate.py``); an entry keyed by the patch-id with a fresh int ``at`` is the
    evidence that the panel reviewed exactly this patch. Anything unreadable or
    malformed means "no cached review" — fail closed, so the push hook runs
    the panel instead of skipping it on an unproven review.

    ``written_since`` (review 166): the entry must have been written at or
    after that epoch, i.e. by the gate run that just finished. The driver
    cannot check the review *mode* the way the gate does, and a stale entry
    for the same patch from an earlier run in another mode (heuristic-only,
    say) would otherwise hand off a review this push never got. A genuine
    cache hit is not rewritten, so it is not handed off either: the in-lock
    hook then finds the same hit itself, mode-checked, without an LLM call.
    """
    home = os.environ.get("MINI_ORK_HOME") or os.path.join(ROOT, ".mini-ork")
    path = os.path.join(home, _REVIEW_CACHE_REL)
    try:
        with open(path, encoding="utf-8") as handle:
            data = json.load(handle)
    except (OSError, ValueError):
        return False
    if not isinstance(data, dict):
        return False
    entry = data.get(pid)
    if not isinstance(entry, dict):
        return False
    # Mirror the gate's own reuse check (``_cache_review_id``) as far as the
    # driver can: a review of this patch for main, with a real review id. The
    # review mode is the gate's to judge; the in-lock hook runs with the same
    # environment, so it resolves the same mode.
    if entry.get("target") != "main" or not isinstance(entry.get("review_id"), int):
        return False
    at = entry.get("at")
    if not isinstance(at, int):
        return False
    if written_since is not None and at < written_since:
        return False
    age = int(time.time()) - at
    return 0 <= age <= _REVIEW_CACHE_TTL_S


def _prereview(wt: str) -> str:
    """Run the pre-push code-review gate *before* the merge lock is taken.

    A review can take minutes (an LLM panel), and ``_merge_lock`` serialises
    every merge on the machine — reviewing inside it would block peers. The
    in-lock push fires the same gate through the hook, which skips it when the
    patch-id it just reviewed is handed to it as
    ``MO_REVIEW_PRECHECKED_PATCH``.

    Returns the reviewed patch-id only when the gate exited 0 *and* the gate's
    cache holds a fresh review of that exact patch, else ``""``. That second
    condition is what makes the handoff sound: the gate also exits 0 when the
    review was unavailable in the simple tier and merely proceeded, so a bare
    rc 0 is not evidence that a review happened. ``rc 1`` means the review
    blocked; any other non-zero code is a reviewer error the push hook will
    surface and retry — no patch-id is returned then either.
    """
    if os.environ.get("MO_REVIEW_SKIP") == "1":
        return ""
    if not os.path.isfile(os.path.join(wt, ".githooks", "pre-push")):
        return ""
    venv_python = os.path.join(ROOT, ".venv", "bin", "python")
    python = venv_python if os.access(venv_python, os.X_OK) else sys.executable
    env = os.environ.copy()
    # An ambient precheck (the operator's shell, or a parent process) must
    # never satisfy the gate this call exists to run: only a review this path
    # actually completes may hand a patch-id to the in-lock hook.
    env.pop("MO_REVIEW_PRECHECKED_PATCH", None)
    existing = env.get("PYTHONPATH", "")
    env["PYTHONPATH"] = os.pathsep.join(part for part in (wt, existing) if part)
    # Two seconds of slack absorbs a clock-second boundary between this read
    # and the gate's own write; a stale entry from an earlier run is older.
    started = int(time.time()) - 2
    rc = subprocess.run(
        [python, "-m", "mini_ork.pre_push_review", "gate",
         "--target", "main", "--cwd", wt],
        cwd=wt,
        env=env,
        check=False,
    ).returncode
    if rc == 1:
        die("pre-push code review blocked the merge (findings above); "
            "fix them, or re-run with MO_REVIEW_SKIP=1 if a human accepts them")
    if rc != 0:
        print(f"[mo-worktree] pre-push review errored (rc={rc}); "
              "the push hook will retry it")
        return ""
    pid = _patch_id(wt)
    if pid and _review_cached(pid, written_since=started):
        return pid
    print("[mo-worktree] pre-push review did not complete a cached review; "
          "the push hook will run it")
    return ""


# Every commit pushed to main must be authored AND committed by ONE operator
# identity. Author and committer are separate slots and a rebase rewrites only
# the second, which is how four commits landed correctly authored and wrongly
# committed.
#
# The identity is NOT hardcoded here: this repo is public and an operator's
# personal address is exactly what the merge scrubber refuses to publish. It is
# read from the environment first (the same GIT_* vars the merge needs anyway),
# then from local git config, which is never committed.
def expected_identity(wt: str | None = None) -> tuple[str, str] | None:
    """The identity every pushed commit must carry, or None when undeclared."""
    name = os.environ.get("MO_IDENTITY_NAME", "").strip()
    email = os.environ.get("MO_IDENTITY_EMAIL", "").strip()
    if not (name and email):
        args = ["-C", wt] if wt else []
        name = name or git(*args, "config", "--get", "mo.identity.name",
                           check=False, capture=True).stdout.strip()
        email = email or git(*args, "config", "--get", "mo.identity.email",
                             check=False, capture=True).stdout.strip()
    if not (name and email):
        return None
    return name, email


def commits_with_wrong_identity(wt: str, rng: str = "origin/main..HEAD") -> list[str]:
    """Commits in the push range whose author or committer is not the operator.

    The range is exactly what ``git push origin HEAD:main`` sends, taken AFTER
    the rebase so it describes the commits that would actually land.
    """
    ident = expected_identity(wt)
    if ident is None:
        return []
    want = f"{ident[0]} <{ident[1]}>"
    out = git("-C", wt, "log", "--format=%h%x1f%an <%ae>%x1f%cn <%ce>", rng,
              capture=True, check=False).stdout.strip()
    wrong = []
    for line in out.splitlines():
        parts = line.split("\x1f")
        if len(parts) != 3:
            continue
        sha, author, committer = parts
        if author != want or committer != want:
            wrong.append(f"{sha}  author={author}  committer={committer}")
    return wrong


def identity_refusal(wrong: list[str], ident: tuple[str, str]) -> str:
    """The operator-facing message. Returned separately so tests can pin it."""
    name, email = ident
    # die() prefixes "[mo-worktree] ", so this string must not repeat it.
    return (
        f"identity guard: REFUSING to push to main — "
        f"{len(wrong)} commit(s) in origin/main..HEAD are not authored AND "
        f"committed by {name} <{email}>:\n"
        + "\n".join(f"    {line}" for line in wrong)
        + "\n\n  Nothing was pushed. Author and committer are separate slots, and"
          "\n  the rebase rewrites only the committer — so the identity has to"
          "\n  cover the WHOLE merge command, not just your `git commit`:"
        f"\n\n    export GIT_AUTHOR_NAME='{name}'"
        f"\n    export GIT_AUTHOR_EMAIL='{email}'"
        f"\n    export GIT_COMMITTER_NAME='{name}'"
        f"\n    export GIT_COMMITTER_EMAIL='{email}'"
        "\n    make worktree-merge SLUG=<slug>"
        "\n\n  Do not edit git config. Do not rewrite history to repair this."
    )


def _identity_guard(wt: str) -> None:
    """Refuse the push when any commit in range carries the wrong identity."""
    if os.environ.get("MO_SKIP_IDENTITY_GUARD") == "1":
        return
    ident = expected_identity(wt)
    if ident is None:
        print("[mo-worktree] identity guard: no operator identity declared "
              "(set MO_IDENTITY_NAME/MO_IDENTITY_EMAIL, or `git config "
              "mo.identity.name` / `mo.identity.email` locally) — check skipped",
              file=sys.stderr)
        return
    wrong = commits_with_wrong_identity(wt)
    if wrong:
        die(identity_refusal(wrong, ident))


def _push_env(reviewed: str) -> dict:
    """The in-lock push's environment.

    An ambient ``MO_REVIEW_PRECHECKED_PATCH`` never reaches the in-lock hook
    (review 147): only the patch-id this merge just had reviewed may let the
    hook skip the panel.
    """
    env = {k: v for k, v in os.environ.items() if k != "MO_REVIEW_PRECHECKED_PATCH"}
    if reviewed:
        env["MO_REVIEW_PRECHECKED_PATCH"] = reviewed
    # A worktree's own `.mini-ork/` carries config, not credentials: the secret
    # store and the state DB live in the engine's home, the checkout the
    # worktree is a branch of. Left unset, the in-lock pre-push hook resolves
    # its store to `<worktree>/.mini-ork`, finds no keys, cannot run the
    # README drift audit, and blocks every push from a worktree.
    if not env.get("MINI_ORK_HOME"):
        env["MINI_ORK_HOME"] = os.path.join(ROOT, ".mini-ork")
    return env


def _touch_reversion_stop(wt: str) -> None:
    """Touch *wt*'s per-worktree reversion-guard stop marker.

    The commit that lands just before a merge spawns a 60 s file-reversion
    watchdog, which is usually still polling when this merge rebases. Its
    per-file guard sees the rebase checkout as a reversion and restores the
    committed blobs over it, wedging the next ``pick``. The merge therefore
    touches the marker the watchdog watches; the watchdog is mtime-gated, so a
    stale marker from an earlier commit is ignored and this must be a *touch*
    (fresh mtime), not merely a create.

    ``git rev-parse --git-path`` resolves the marker per worktree — a linked
    worktree's state lives under the main repo's ``.git/worktrees/<name>/``. A
    relative answer is joined to *wt*.
    """
    out = git("-C", wt, "rev-parse", "--git-path", "reversion-guard.stop",
              capture=True).stdout.strip()
    if not out:
        stop = Path(wt, "reversion-guard.stop")
    else:
        stop = Path(out) if os.path.isabs(out) else Path(wt, out)
    stop.parent.mkdir(parents=True, exist_ok=True)
    stop.write_text("", encoding="utf-8")


def merge_worktree(args: list[str]) -> None:
    if args:
        slug = sanitize_slug(args[0])
        wt = os.path.join(WORKTREES_DIR, slug)
        if not os.path.isdir(wt):
            die(f"no worktree for slug '{slug}' at {wt}")
    else:
        wt = git("rev-parse", "--show-toplevel", capture=True).stdout.strip()
        slug = os.path.basename(wt)
    if wt == ROOT:
        die("refusing to merge from the main checkout; run merge inside a task worktree")
    dirty = git("-C", wt, "status", "--porcelain", capture=True).stdout
    if dirty:
        die(f"worktree is dirty: commit or stash before merging: {wt}")
    branch = git("-C", wt, "rev-parse", "--abbrev-ref", "HEAD", capture=True).stdout.strip()

    # Stand down the reversion watchdog spawned by the commit that landed just
    # before this merge, then give a poll already in flight time to reach its
    # next stop check before the rebase rewrites the tree.
    _touch_reversion_stop(wt)
    time.sleep(int(os.environ.get("MO_REVERSION_GUARD_POLL_S", "5")))
    # Commits the rebase replays run post-commit; without this each would spawn
    # a fresh watchdog that could heal over the very checkout we are writing.
    # Scoped to the rebase subprocesses — never to the push or the gate.
    rebase_env = {**os.environ, "MO_REVERSION_GUARD_DISABLED": "1"}

    git("-C", wt, "fetch", "origin", "main")
    pre_rebase = git("-C", wt, "rev-parse", "HEAD", capture=True).stdout.strip()
    base_before = git("-C", wt, "merge-base", "HEAD", "origin/main", capture=True).stdout.strip()
    git("-C", wt, "rebase", "origin/main", env=rebase_env)
    # Fail fast before the (slower) green gate and before anything is pushed:
    # the branch must stay inside its claims, carry nothing confidential, add
    # no production test-gaming, and — if it is high tier — hold a person's
    # patch-bound approval.
    _oss_guard(wt, slug)
    _gaming_guard(wt)
    high_risk = _risk_guard(wt, slug)
    # Green gate: never push a red branch to main. Override the command per-task
    # with MINI_ORK_TEST_CMD (e.g. a scoped pytest path for a fast, focused gate).
    test_cmd = os.environ.get("MINI_ORK_TEST_CMD", DEFAULT_TEST_CMD)
    rc = subprocess.run(test_cmd, cwd=wt, shell=True, check=False).returncode
    if rc != 0:
        die(f"green gate failed ({test_cmd}) in {wt}; "
            f"{_differential_verdict(wt, test_cmd, pre_rebase, base_before)}")
    # Review here, *before* the lock: a multi-minute review must never hold
    # the merge lock. The reviewed patch-id rides along to the in-lock push so
    # the hook can skip re-running the panel — but only when the gate cached a
    # real review of that exact patch. A clean rc from a degraded or
    # unavailable review is not evidence one happened, so it hands off ``""``
    # and the in-lock hook runs the panel itself.
    reviewed = _prereview(wt)
    push_env = _push_env(reviewed)
    # The gate above runs for minutes, so origin/main has moved since the fetch
    # at the top: pushing now is rejected as non-fast-forward whenever any peer
    # landed during the gate. The tree is green; only the base is stale. Rebase
    # onto the CURRENT main and push inside a lock, retrying a bounded number of
    # times for peers pushing from outside this machine.
    #
    # The green gate is deliberately NOT re-run inside this loop. An earlier
    # version re-gated whenever the rebase rewrote HEAD, which is "correct" and
    # useless: it put a whole gate back between the re-fetch and the push, so
    # the window did not shrink — a peer lost a push to a gate narrowed to 30 s.
    # The lock plus a millisecond rebase→push gap is what actually closes it.
    # The trade: a rebase can combine this branch with upstream commits that
    # landed during the gate. That is accepted — upstream content was gated at
    # its own landing, and should the merged result ever be found red,
    # `_differential_verdict` names the combination.
    attempts = max(1, int(os.environ.get("MO_MERGE_PUSH_ATTEMPTS", "5")))
    with _merge_lock(_merge_lock_path()):
        for attempt in range(1, attempts + 1):
            git("-C", wt, "fetch", "origin", "main")
            main_before = git("-C", wt, "rev-parse", "origin/main",
                              capture=True).stdout.strip()
            git("-C", wt, "rebase", "origin/main", env=rebase_env)
            # An approval is bound to the patch. A rebase that changed the
            # branch's own patch (a conflict resolution, a replayed commit)
            # must be approved again; a clean rebase leaves the patch-id alone.
            if high_risk:
                _risk_guard(wt, slug)
            # After the rebase and before anything leaves the machine: the
            # rebase re-created these commits, so this is the one moment the
            # push range is final. Refuses the whole push; never rewrites.
            _identity_guard(wt)
            push = git("-C", wt, "push", "origin", "HEAD:main",
                       check=False, capture=True, env=push_env)
            if push.returncode == 0:
                if attempt > 1:
                    print(f"[mo-worktree] push won on attempt {attempt}/{attempts} "
                          f"(main had moved {attempt - 1}× since the gate)")
                break
            # Only a moved main is worth another try. Anything else (a hook that
            # refused, an unreachable remote) fails the same way five times, with
            # its reason hidden and the lock held throughout.
            git("-C", wt, "fetch", "origin", "main", check=False, capture=True)
            main_now = git("-C", wt, "rev-parse", "origin/main",
                           check=False, capture=True).stdout.strip()
            if main_now == main_before:
                said = f"{push.stdout or ''}\n{push.stderr or ''}".strip().splitlines()
                die(f"push to origin/main was refused in {wt}, and main has not "
                    "moved, so retrying cannot help. The push said:\n"
                    + "\n".join(f"  {line}" for line in said[-25:]))
            if attempt == attempts:
                last = (push.stderr or "").strip().splitlines()
                die(f"push to origin/main rejected after {attempts} rebase "
                    f"attempts in {wt} — main is moving faster than this loop "
                    f"can win; re-run the merge."
                    + (f" Last error: {last[-1]}" if last else ""))
            time.sleep(0.3)
    short_sha = git("-C", wt, "rev-parse", "--short", "HEAD",
                    check=False, capture=True).stdout.strip()
    closed = _supersede_gates(
        wt, f"superseded: merged to main as {short_sha}")
    if closed:
        print(f"[mo-worktree] closed retry gate(s): {', '.join(closed)}")
    _warn_new_conflicts(wt, slug, main_before)
    print(f"[mo-worktree] merged {branch} -> origin/main. "
          f"Tear down with: scripts/mini_ork_worktree.py clean {slug}")


def _differential_verdict(wt: str, test_cmd: str, pre_rebase: str, base_before: str) -> str:
    """Classify a red green gate (Concord P4, "passes alone, fails together").

    The gate ran on the rebased tree, i.e. this branch COMBINED with whatever
    landed on main meanwhile. When main moved, re-run the same command on the
    pre-rebase commit in a throwaway detached worktree: if it passes there, the
    branch is green alone and the failure comes from combining it with the
    named upstream commits — a semantic conflict that git merged cleanly.
    MO_MERGE_DIFFERENTIAL=0 skips the extra run.
    """
    new_base = git("-C", wt, "rev-parse", "origin/main", capture=True,
                   check=False).stdout.strip()
    if os.environ.get("MO_MERGE_DIFFERENTIAL", "1") == "0" or not base_before \
            or new_base == base_before:
        return "fix before merging"
    upstream = git("-C", wt, "log", "--format=%h %s", f"{base_before}..{new_base}",
                   capture=True, check=False).stdout.strip().splitlines()
    tmp = os.path.join(WORKTREES_DIR, f".differential-{os.getpid()}")
    alone_rc = None
    try:
        if git("-C", ROOT, "worktree", "add", "--detach", tmp, pre_rebase,
               check=False, capture=True).returncode == 0:
            alone_rc = subprocess.run(test_cmd, cwd=tmp, shell=True, check=False,
                                      capture_output=True).returncode
    finally:
        git("-C", ROOT, "worktree", "remove", "--force", tmp, check=False, capture=True)
    shown = "; ".join(upstream[:5]) + (f" (+{len(upstream) - 5} more)" if len(upstream) > 5 else "")
    if alone_rc == 0:
        return (f"SEMANTIC CONFLICT: the branch passes alone (pre-rebase {pre_rebase[:8]}) "
                f"but fails combined with {len(upstream)} upstream commit(s): {shown}. "
                "Reconcile with that work before merging.")
    if alone_rc is None:
        return "fix before merging (differential re-run could not create its worktree)"
    return f"the branch also fails alone (pre-rebase {pre_rebase[:8]}); fix before merging"


def clean_worktree(slug_arg: str) -> None:
    slug = sanitize_slug(slug_arg)
    wt = os.path.join(WORKTREES_DIR, slug)
    assert_root()
    if os.path.isdir(wt):
        branch = git("-C", wt, "rev-parse", "--abbrev-ref", "HEAD",
                     check=False, capture=True).stdout.strip()
        closed = _supersede_gates(
            wt, f"superseded: worktree {slug} removed")
        if closed:
            print(f"[mo-worktree] closed retry gate(s): {', '.join(closed)}")
        rc = git("-C", ROOT, "worktree", "remove", wt, check=False).returncode
        if rc != 0:
            rc = git("-C", ROOT, "worktree", "remove", "--force", wt,
                     check=False).returncode
        if rc != 0:
            # Not a registered worktree any more (its admin dir under
            # .git/worktrees was pruned by another process). Still release the
            # claims and the branch below — a stale claim would refuse every
            # later worktree on the same files — and leave the directory for a
            # human to inspect rather than deleting unknown content.
            print(f"[mo-worktree] warn: {wt} is not a registered worktree; "
                  "releasing its claims and leaving the directory in place",
                  file=sys.stderr)
            if not branch or branch == "HEAD":
                branch = f"wt/{slug}"
        if branch and branch != "main":
            git("-C", ROOT, "branch", "-d", branch, check=False,
                capture=True)
    release_ownership(slug)
    _concord("DELETE", _worktree_principal(slug))
    print(f"[mo-worktree] cleaned {slug}")


def usage() -> None:
    print(_USAGE)


_USAGE = """Usage:
  scripts/mini_ork_worktree.py create <slug> [--owns <path>...] [--branch <name>]
  scripts/mini_ork_worktree.py merge  [<slug>]        # rebase origin/main, test, push HEAD:main
  scripts/mini_ork_worktree.py clean  <slug>          # remove worktree + delete branch + release claims
  scripts/mini_ork_worktree.py owners [--json]        # list active file claims
  scripts/mini_ork_worktree.py release <slug>         # drop a slug's claims
  scripts/mini_ork_worktree.py list                   # git worktree list
  scripts/mini_ork_worktree.py conflicts [--json] [--test-cmd CMD]
                                                      # trial-merge every live branch

Dev loop:
  create → work + commit in the worktree → merge (green-gated push to main) → clean

--owns <path> (repeatable) CLAIMS those paths; creation is refused if a claim
overlaps a live worktree's claim (path-prefix aware). Released on `clean`/`release`
or when the worktree dir disappears."""


# ── trial merges ───────────────────────────────────────────────────────────
# A path claim only sees two branches that name the same file. A rename, a moved
# function or two edits that each work alone are invisible to it, so ask git.

def _live_branches(max_age_days: int = 0) -> dict[str, str]:
    """``{slug: commit}`` for each worktree holding commits main does not have.

    ``max_age_days`` leaves out branches whose last commit is older than that.
    """
    listing = git("worktree", "list", "--porcelain", capture=True).stdout
    live: dict[str, str] = {}
    for block in listing.split("\n\n"):
        info = dict(line.partition(" ")[::2] for line in block.splitlines())
        path, head = info.get("worktree", ""), info.get("HEAD", "")
        if not head or os.path.realpath(path) == os.path.realpath(ROOT):
            continue
        ahead = git("rev-list", "--count", f"origin/main..{head}",
                    check=False, capture=True).stdout.strip()
        if ahead in ("", "0"):
            continue
        if max_age_days:
            stamp = git("log", "-1", "--format=%ct", head, capture=True).stdout
            if time.time() - int(stamp) > max_age_days * 86400:
                continue
        live[os.path.basename(path)] = head
    return live


def _trial_merge(ours: str, theirs: str) -> tuple[str, list[str] | None]:
    """``(merged tree, conflicted files)`` without touching a checkout or a ref.

    The file list is ``None`` when git could not attempt the merge at all, which
    is not the same as a clean merge and is never reported as one.
    """
    done = git("merge-tree", "--write-tree", "--name-only", "--no-messages",
               ours, theirs, check=False, capture=True)
    lines = done.stdout.splitlines()
    if done.returncode not in (0, 1) or not lines:
        return "", None
    return lines[0], sorted({ln for ln in lines[1:] if ln})


def _changed_dirs(commit: str) -> set[str]:
    names = git("diff", "--name-only", f"origin/main...{commit}",
                check=False, capture=True).stdout.splitlines()
    return {os.path.dirname(n) for n in names}


def _test_merged_tree(tree: str, cmd: str) -> int:
    """Run ``cmd`` in a throwaway checkout of ``tree``; its exit code."""
    with tempfile.TemporaryDirectory(prefix="mo-trial-merge-") as tmp:
        tar = os.path.join(tmp, "tree.tar")
        git("archive", "-o", tar, tree)
        out = os.path.join(tmp, "tree")
        os.mkdir(out)
        subprocess.run(["tar", "-xf", tar, "-C", out], check=True)
        return subprocess.run(cmd, cwd=out, shell=True, check=False).returncode


def trial_merges(test_cmd: str = "") -> dict:
    """Merge every live branch with main, then with each other. Writes nothing.

    A branch that already conflicts with main is left out of the pairs: it would
    repeat the same conflict against every branch that is up to date. With
    ``test_cmd``, two branches that merge cleanly but changed the same folder
    are also tested together, because a clean text merge can still be broken.
    """
    live = _live_branches()
    report: dict = {"branches": len(live), "main": [], "pairs": [],
                    "unchecked": [], "tested": []}
    current = []
    for slug, head in sorted(live.items()):
        _tree, files = _trial_merge("origin/main", head)
        if files is None:
            report["unchecked"].append([slug])
        elif files:
            report["main"].append({"branch": slug, "files": files})
        else:
            current.append(slug)
    dirs = {slug: _changed_dirs(live[slug]) for slug in current} if test_cmd else {}
    for a, b in itertools.combinations(current, 2):
        tree, files = _trial_merge(live[a], live[b])
        if files is None:
            report["unchecked"].append([a, b])
        elif files:
            report["pairs"].append({"branches": [a, b], "files": files})
        elif test_cmd and dirs[a] & dirs[b]:
            report["tested"].append(
                {"branches": [a, b], "rc": _test_merged_tree(tree, test_cmd)})
    return report


def conflicts_command(args: list[str]) -> int:
    """``conflicts``: 0 only when every trial merge was tried and came out clean.

    A merge git could not attempt counts as 1 too: nobody checked it, so a
    script reading only the exit code must not take it for a pass.
    """
    as_json, test_cmd = False, ""
    rest = list(args)
    while rest:
        arg = rest.pop(0)
        if arg == "--json":
            as_json = True
        elif arg == "--test-cmd" and rest:
            test_cmd = rest.pop(0)
        else:
            die("usage: conflicts [--json] [--test-cmd CMD]")
    report = trial_merges(test_cmd)
    broken = [t for t in report["tested"] if t["rc"] != 0]
    if as_json:
        print(json.dumps(report, indent=2))
    else:
        print(f"[mo-worktree] {report['branches']} live branch(es) with unmerged "
              "commits (uncommitted work is not checked)")
        for row in report["main"]:
            print(f"  main <-> {row['branch']}: {_name_files(row['files'])}")
        for row in report["pairs"]:
            print(f"  {row['branches'][0]} <-> {row['branches'][1]}: "
                  f"{_name_files(row['files'])}")
        for row in report["tested"]:
            print(f"  {row['branches'][0]} + {row['branches'][1]}: merges cleanly, "
                  f"tests {'pass' if row['rc'] == 0 else 'FAIL'}")
        for names in report["unchecked"]:
            print(f"  {' <-> '.join(names)}: could not be trial-merged")
        if not (report["main"] or report["pairs"] or report["unchecked"]):
            print("  no text conflicts")
    return 1 if (report["main"] or report["pairs"] or report["unchecked"]
                 or broken) else 0


def _name_files(files: list[str], limit: int = 4) -> str:
    more = f" (+{len(files) - limit} more)" if len(files) > limit else ""
    return ", ".join(files[:limit]) + more


def _warn_new_conflicts(wt: str, slug: str, before: str) -> None:
    """After a landing, name the live branches that merged before it and do not now.

    Advice for whoever owns them, while the change is fresh. The push has already
    happened, so this never fails the merge. A branch nobody has committed to for
    two weeks is left to the full ``conflicts`` report.
    """
    try:
        after = git("-C", wt, "rev-parse", "HEAD", capture=True).stdout.strip()
        for other, head in sorted(_live_branches(max_age_days=14).items()):
            if other == slug:
                continue
            files = _trial_merge(after, head)[1]
            if files and not _trial_merge(before, head)[1]:
                print(f"[mo-worktree] heads-up: {other} now conflicts with main in "
                      f"{_name_files(files)}")
    except (OSError, subprocess.SubprocessError) as exc:
        print(f"[mo-worktree] trial-merge check skipped: {exc}", file=sys.stderr)


def main(argv: list[str]) -> int:
    if not argv:
        usage()
        return 2
    cmd, rest = argv[0], argv[1:]
    if cmd == "create":
        if not rest:
            die("usage: create <slug> [--owns <path>...] [--branch <name>]")
        create_worktree(rest[0], rest[1:])
    elif cmd == "merge":
        merge_worktree(rest)
    elif cmd == "clean":
        if len(rest) != 1:
            die("usage: clean <slug>")
        clean_worktree(rest[0])
    elif cmd == "owners":
        list_owners(bool(rest and rest[0] == "--json"))
    elif cmd == "release":
        if len(rest) != 1:
            die("usage: release <slug>")
        release_ownership(sanitize_slug(rest[0]))
        print(f"[mo-worktree] released claims for {rest[0]}")
    elif cmd == "list":
        git("worktree", "list")
    elif cmd == "conflicts":
        return conflicts_command(rest)
    elif cmd in ("-h", "--help", "help"):
        usage()
    else:
        usage()
        return 2
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main(sys.argv[1:]))
    except subprocess.CalledProcessError as exc:
        # Mirror `set -e`: a failed child command aborts with its exit code.
        sys.exit(exc.returncode or 1)
    except KeyboardInterrupt:
        sys.exit(130)

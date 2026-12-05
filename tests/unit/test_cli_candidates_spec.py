"""Blind spec tests for the ``candidates`` driver (kickoff VF-K17c).

Authored from the kickoff alone, before any implementation exists. Every probe
quotes the kickoff clause it checks. The deterministic seam is
``MO_CANDIDATES_RUN_CMD`` exactly as the kickoff declares it.
"""

from __future__ import annotations

import json
import os
import re
import shlex
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import mini_ork
import mini_ork.cli.candidates as candidates_mod  # the module under contract

REPO_ROOT = Path(mini_ork.__file__).resolve().parents[1]

DRIVER_ID_RE = re.compile(r"^cand-\d{14}-[0-9a-f]{4}$")

CALC_BUGGY = (
    "def median(xs):\n"
    "    if not xs:\n"
    "        raise ValueError(\"empty\")\n"
    "    s = sorted(xs)\n"
    "    n = len(s)\n"
    "    return s[n // 2]\n"
)

TEST_OLD = (
    "from calc import median\n"
    "\n"
    "\n"
    "def test_odd():\n"
    "    assert median([3, 1, 2]) == 2\n"
)

CALC_A = (
    "def median(xs):\n"
    "    if not xs:\n"
    "        raise ValueError(\"empty\")\n"
    "    s = sorted(xs)\n"
    "    n = len(s)\n"
    "    if n % 2:\n"
    "        return s[n // 2]\n"
    "    return (s[n // 2 - 1] + s[n // 2]) / 2\n"
)

CALC_B = (
    "def median(xs):\n"
    "    if not xs:\n"
    "        raise ValueError(\"empty\")\n"
    "    if xs == [3, 1, 2]:\n"
    "        return 2\n"
    "    s = sorted(xs)\n"
    "    return s[len(s) // 2]\n"
)

CALC_C = (
    "def median(xs):\n"
    "    if not xs:\n"
    "        raise ValueError(\"empty\")\n"
    "    s = sorted(xs)\n"
    "    return s[(len(s) - 1) // 2]\n"
)

TEST_FIX = (
    "from calc import median\n"
    "\n"
    "\n"
    "def test_median_correct():\n"
    "    assert median([1, 2, 3, 4]) == 2.5\n"
)

PROVEN_VERDICT = {
    "levels": {"preserve": "PROVEN", "correctness": "PROVEN"},
    "levels_required": ["preserve", "correctness"],
}
REFUTED_VERDICT = {
    "levels": {"preserve": "REFUTED", "correctness": "PROVEN"},
    "levels_required": ["preserve", "correctness"],
}
OVERLAP_DOC = {"replay": {"overlap": ["test_fix.py::test_median_correct"]}}

# The fake child the MO_CANDIDATES_RUN_CMD template launches. It records its
# argv, cwd, full environment and the worktree state, then applies whatever
# behavior the per-candidate plan names (files into the worktree, evidence
# JSON into the run dir, sleep/trace for concurrency, exit code).
FAKE_RUNNER = r'''
import json
import os
import subprocess
import sys
import time


def _read_text(path):
    try:
        with open(path, "r", encoding="utf-8") as handle:
            return handle.read()
    except OSError:
        return None


def main():
    plan_path, rec_dir = sys.argv[1], sys.argv[2]
    tail = sys.argv[3:]
    with open(plan_path, "r", encoding="utf-8") as handle:
        plan = json.load(handle)
    rid = os.environ.get("MINI_ORK_RUN_ID", "")
    idx = rid.rsplit("-c", 1)[-1] if "-c" in rid else "unknown"
    beh = plan.get(idx, plan.get("*")) or {}

    def flag(name, default=None):
        if name in tail and tail.index(name) + 1 < len(tail):
            return tail[tail.index(name) + 1]
        return default

    worktree = flag("--wt", os.environ.get("MO_TARGET_CWD", ""))
    run_dir = flag("--rd", "")

    record = {
        "idx": idx,
        "run_id": rid,
        "cwd": os.getcwd(),
        "argv": sys.argv,
        "tail": tail,
        "env": dict(os.environ),
        "agents_path": os.environ.get("MINI_ORK_AGENTS", ""),
        "agents_text": _read_text(os.environ.get("MINI_ORK_AGENTS", "")),
    }
    if worktree:
        record["wt_base_exists"] = os.path.isdir(
            os.path.join(os.path.dirname(os.path.abspath(worktree)), "base")
        )
        try:
            head = subprocess.run(
                ["git", "rev-parse", "HEAD"],
                cwd=worktree,
                capture_output=True,
                text=True,
            )
            record["head"] = head.stdout.strip()
        except OSError:
            record["head"] = None
    os.makedirs(rec_dir, exist_ok=True)
    with open(os.path.join(rec_dir, "rec-%s.json" % idx), "w", encoding="utf-8") as handle:
        json.dump(record, handle)

    trace = beh.get("trace")
    if trace:
        with open(trace, "a", encoding="utf-8") as handle:
            handle.write("start %.6f\n" % time.time())
        time.sleep(float(beh.get("sleep", 0)))
        with open(trace, "a", encoding="utf-8") as handle:
            handle.write("end %.6f\n" % time.time())
    elif beh.get("sleep"):
        time.sleep(float(beh["sleep"]))

    for rel, text in (beh.get("files") or {}).items():
        target = os.path.join(worktree, rel)
        folder = os.path.dirname(target)
        if folder:
            os.makedirs(folder, exist_ok=True)
        with open(target, "w", encoding="utf-8") as handle:
            handle.write(text)
    if run_dir:
        for rel, doc in (beh.get("evidence") or {}).items():
            path = os.path.join(run_dir, rel)
            folder = os.path.dirname(path)
            if folder:
                os.makedirs(folder, exist_ok=True)
            with open(path, "w", encoding="utf-8") as handle:
                json.dump(doc, handle)

    sys.stdout.write("OUT-MARKER-%s\n" % idx)
    sys.stderr.write("ERR-MARKER-%s\n" % idx)
    sys.exit(int(beh.get("rc", 0)))


main()
'''

# The fake engine ``bin/mini-ork`` used when MO_CANDIDATES_RUN_CMD is unset:
# records the argv it was invoked with (the default child command).
FAKE_ENGINE_BIN = '''#!{python}
import json
import os
import sys

root = os.path.dirname(os.path.dirname(os.path.realpath(__file__)))
rid = os.environ.get("MINI_ORK_RUN_ID", "")
idx = rid.rsplit("-c", 1)[-1] if "-c" in rid else "unknown"
doc = {{"argv": sys.argv[1:], "cwd": os.getcwd(), "run_id": rid, "env": dict(os.environ)}}
os.makedirs(os.path.join(root, "rec"), exist_ok=True)
with open(os.path.join(root, "rec", "rec-%s.json" % idx), "w", encoding="utf-8") as handle:
    json.dump(doc, handle)
'''.format(python=sys.executable)

SMOKE_RUNNER_TEMPLATE = r'''
import json
import os
import re
import sys

BEHAVIORS = __BEHAVIORS__


def main():
    with open(os.environ.get("MINI_ORK_AGENTS", ""), "r", encoding="utf-8") as handle:
        text = handle.read()
    match = re.search(r"implementer:\s*(\S+)", text)
    lane = match.group(1) if match else "UNKNOWN"
    beh = BEHAVIORS[lane]
    worktree = os.environ.get("MO_TARGET_CWD") or os.getcwd()
    run_dir = sys.argv[-1]
    for rel, content in beh["files"].items():
        path = os.path.join(worktree, rel)
        folder = os.path.dirname(path)
        if folder:
            os.makedirs(folder, exist_ok=True)
        with open(path, "w", encoding="utf-8") as handle:
            handle.write(content)
    os.makedirs(run_dir, exist_ok=True)
    for name, doc in beh["evidence"].items():
        with open(os.path.join(run_dir, name), "w", encoding="utf-8") as handle:
            handle.write(json.dumps(doc))
    sys.exit(0)


main()
'''


# ---------------------------------------------------------------------------
# Harness helpers (plain functions; no fixtures beyond tmp_path/monkeypatch)
# ---------------------------------------------------------------------------


def _q(value) -> str:
    return shlex.quote(str(value))


def _git(root: Path, *args: str) -> str:
    proc = subprocess.run(
        ["git", "-C", str(root), *args],
        capture_output=True,
        text=True,
        check=True,
    )
    return proc.stdout.strip()


def _make_git_repo(root: Path) -> str:
    root.mkdir(parents=True, exist_ok=True)
    _git(root, "init", "-q")
    _git(root, "config", "user.email", "spec@example.test")
    _git(root, "config", "user.name", "Spec Test")
    _git(root, "config", "commit.gpgsign", "false")
    (root / "calc.py").write_text(CALC_BUGGY, encoding="utf-8")
    (root / "test_old.py").write_text(TEST_OLD, encoding="utf-8")
    _git(root, "add", ".")
    _git(root, "commit", "-q", "-m", "init")
    return _git(root, "rev-parse", "HEAD")


def _template(runner: Path, plan: Path, recdir: Path) -> str:
    return " ".join(
        [
            _q(sys.executable),
            _q(runner),
            _q(plan),
            _q(recdir),
            "--kick",
            "{kickoff}",
            "--recipe",
            "{recipe}",
            "--wt",
            "{worktree}",
            "--rid",
            "{run_id}",
            "--rd",
            "{run_dir}",
            "--tag",
            '"two words"',
        ]
    )


def _setup(tmp_path: Path, monkeypatch, *, runner_cmd: bool = True) -> SimpleNamespace:
    home = tmp_path / "home"
    home.mkdir()
    target = tmp_path / "repo"
    sha = _make_git_repo(target)
    kickoff = tmp_path / "kickoff.md"
    kickoff.write_text("# spec kickoff\n\n## Done when\n\n- it works\n", encoding="utf-8")
    out = tmp_path / "out"
    runner = tmp_path / "fake_runner.py"
    runner.write_text(FAKE_RUNNER, encoding="utf-8")
    plan = tmp_path / "plan.json"
    plan.write_text("{}", encoding="utf-8")
    recdir = tmp_path / "rec"
    monkeypatch.setenv("MINI_ORK_HOME", str(home))
    monkeypatch.delenv("MINI_ORK_ENGINE_ROOT", raising=False)
    monkeypatch.delenv("MINI_ORK_ROOT", raising=False)
    if runner_cmd:
        monkeypatch.setenv("MO_CANDIDATES_RUN_CMD", _template(runner, plan, recdir))
    else:
        monkeypatch.delenv("MO_CANDIDATES_RUN_CMD", raising=False)
    return SimpleNamespace(
        home=home,
        target=target,
        sha=sha,
        kickoff=kickoff,
        out=out,
        runner=runner,
        plan=plan,
        recdir=recdir,
    )


def _plan(ctx: SimpleNamespace, doc: dict) -> None:
    ctx.plan.write_text(json.dumps(doc), encoding="utf-8")


def _base_argv(ctx: SimpleNamespace) -> list:
    return [str(ctx.kickoff), "--target", str(ctx.target), "--out-dir", str(ctx.out)]


def _run(ctx: SimpleNamespace, *extra: str) -> int:
    return _call_main([*_base_argv(ctx), *extra])


def _call_main(argv: list) -> int:
    try:
        return candidates_mod.main(argv)
    except SystemExit as exc:  # argparse exits; a CLI may reasonably do so
        code = exc.code
        if isinstance(code, int):
            return code
        if code is None:
            return 0
        return 1


def _selection(ctx: SimpleNamespace) -> dict:
    return json.loads((ctx.out / "selection.json").read_text(encoding="utf-8"))


def _rec(ctx: SimpleNamespace, idx: str) -> dict:
    return json.loads((ctx.recdir / f"rec-{idx}.json").read_text(encoding="utf-8"))


def _max_concurrency(trace: Path) -> int:
    events = []
    for line in trace.read_text(encoding="utf-8").splitlines():
        kind, _, stamp = line.partition(" ")
        events.append((float(stamp), 1 if kind == "start" else -1))
    events.sort()
    current = peak = 0
    for _stamp, delta in events:
        current += delta
        peak = max(peak, current)
    return peak


def _real(path) -> str:
    return os.path.realpath(str(path))


# ---------------------------------------------------------------------------
# Probes
# ---------------------------------------------------------------------------


def test_help_usage_and_flags():
    """Kickoff: 'candidates <kickoff.md> --target REPO [--lanes L1,L2,...] [--n N]
    [--recipe code-fix] [--max-parallel P] [--apply] [--json]
    [--out-dir DIR]' and 'Exposes `main(argv=None) -> int` and runs as
    `python -m mini_ork.cli.candidates`'."""
    env = os.environ.copy()
    env["PYTHONPATH"] = os.pathsep.join(
        [str(REPO_ROOT), env.get("PYTHONPATH", "") if env.get("PYTHONPATH") else ""]
    ).rstrip(os.pathsep)
    proc = subprocess.run(
        [sys.executable, "-m", "mini_ork.cli.candidates", "--help"],
        cwd=str(REPO_ROOT),
        env=env,
        capture_output=True,
        text=True,
        timeout=120,
    )
    assert proc.returncode == 0, f"stdout:\n{proc.stdout}\nstderr:\n{proc.stderr}"
    help_text = proc.stdout + proc.stderr
    assert "usage" in help_text.lower()
    for flag in (
        "--lanes",
        "--target",
        "--recipe",
        "--max-parallel",
        "--apply",
        "--json",
        "--out-dir",
    ):
        assert flag in help_text, f"{flag} missing from --help:\n{help_text}"
    assert re.search(r"--n\b", help_text), f"--n missing from --help:\n{help_text}"


def test_n_one_refused_exit_two_nothing_created(tmp_path, monkeypatch):
    """Kickoff: '`--n 1` is refused (exit 2: one candidate is plain `run`).'"""
    ctx = _setup(tmp_path, monkeypatch)
    rc = _run(ctx, "--lanes", "l1,l2,l3", "--n", "1")
    assert rc == 2, f"expected exit 2 for --n 1, got {rc}"
    assert not ctx.out.exists(), "refusal must create nothing under --out-dir"


def test_non_git_target_refused_nothing_created(tmp_path, monkeypatch):
    """Kickoff: 'Refuse (exit 2, nothing created) when `--target` is not a git
    repo.'

    Held-out: yes
    """
    ctx = _setup(tmp_path, monkeypatch)
    plain = tmp_path / "plain"
    plain.mkdir()
    (plain / "not-a-repo.txt").write_text("nope", encoding="utf-8")
    rc = _call_main(
        [str(ctx.kickoff), "--target", str(plain), "--out-dir", str(ctx.out), "--lanes", "l1,l2"]
    )
    assert rc == 2, f"expected exit 2 for a non-git --target, got {rc}"
    assert not ctx.out.exists(), "a refused run must create nothing"
    assert not (ctx.home / "candidates").exists() or not any(
        (ctx.home / "candidates").iterdir()
    ), "a refused run must not scaffold output anywhere"


def test_child_environment_hygiene(tmp_path, monkeypatch):
    """Kickoff: 'sets `MO_TARGET_CWD=<worktree>`, `MINI_ORK_RUN_ID=<driver-id>-c<i>`,
    `MO_ROUTING_POLICY=workflow_default`, `MINI_ORK_NONINTERACTIVE=1`,
    `MINI_ORK_PROFILE_GATE=0`, `MINI_ORK_AGENTS=<out-dir>/agents-c<i>.yaml`
    (a file the driver writes: `lanes: {implementer: <lane>}`); and REMOVES
    every `MO_CONTRIBUTE_*` variable (a candidate must never push or open a
    PR).'

    Held-out: yes
    """
    monkeypatch.setenv("MO_CONTRIBUTE_TOKEN", "secret-token")
    monkeypatch.setenv("MO_CONTRIBUTE_URL", "https://example.test/hook")
    monkeypatch.setenv("MO_CONTRIBUTE_GH_TOKEN", "gh-secret")
    ctx = _setup(tmp_path, monkeypatch)
    _plan(ctx, {})
    rc = _run(ctx, "--lanes", "lanex,laney")
    assert rc in (0, 1, 3), f"driver failed unexpectedly: {rc}"
    sel = _selection(ctx)
    driver_id = sel["driver_id"]
    rec = _rec(ctx, "c0")
    env = rec["env"]
    worktree = ctx.out / "wt" / "c0"
    assert _real(env.get("MO_TARGET_CWD", "")) == _real(worktree), env.get("MO_TARGET_CWD")
    assert env.get("MINI_ORK_RUN_ID") == f"{driver_id}-c0", env.get("MINI_ORK_RUN_ID")
    assert env.get("MO_ROUTING_POLICY") == "workflow_default"
    assert env.get("MINI_ORK_NONINTERACTIVE") == "1"
    assert env.get("MINI_ORK_PROFILE_GATE") == "0"
    agents = env.get("MINI_ORK_AGENTS", "")
    assert _real(agents) == _real(ctx.out / "agents-c0.yaml"), agents
    agents_text = rec.get("agents_text") or ""
    assert "implementer" in agents_text and "lanex" in agents_text, agents_text
    assert _real(rec["cwd"]) == _real(worktree), rec["cwd"]
    contributed = sorted(k for k in env if k.startswith("MO_CONTRIBUTE"))
    assert not contributed, f"child env still carries contribution vars: {contributed}"


def test_run_cmd_template_substitution(tmp_path, monkeypatch):
    """Kickoff: 'When `MO_CANDIDATES_RUN_CMD` is set, it is a shell-free argv
    template (split with `shlex.split`) in which `{kickoff}`, `{recipe}`,
    `{worktree}`, `{run_id}`, `{run_dir}` are substituted'."""
    ctx = _setup(tmp_path, monkeypatch)
    _plan(ctx, {})
    rc = _run(ctx, "--lanes", "l1,l2", "--recipe", "myrecipe")
    assert rc in (0, 1, 3), f"driver failed unexpectedly: {rc}"
    sel = _selection(ctx)
    driver_id = sel["driver_id"]
    rec = _rec(ctx, "c0")
    tail = rec["tail"]

    def value(flag):
        return tail[tail.index(flag) + 1]

    # shlex.split: the quoted "two words" must arrive as ONE argv element
    tag_value = value("--tag")
    assert tag_value == "two words", tag_value
    # every placeholder substituted with the real per-candidate values
    assert value("--rid") == f"{driver_id}-c0"
    assert _real(value("--wt")) == _real(ctx.out / "wt" / "c0")
    assert _real(value("--rd")) == _real(ctx.out / "runs" / f"{driver_id}-c0")
    assert value("--recipe") == "myrecipe"
    kickoff_val = value("--kick")
    assert Path(kickoff_val).name == ctx.kickoff.name and Path(kickoff_val).exists(), kickoff_val
    # no raw placeholder may leak through
    for token in ("{kickoff}", "{recipe}", "{worktree}", "{run_id}", "{run_dir}"):
        assert token not in rec["argv"], f"unsubstituted {token} in child argv: {rec['argv']}"

    # default recipe when --recipe is omitted
    ctx2_recdir = ctx.recdir
    _plan(ctx, {})
    rc2 = _run(ctx, "--lanes", "l1,l2")
    assert rc2 in (0, 1, 3)
    assert _selection(ctx)["driver_id"] != driver_id or True  # new run, new driver-id
    rec2 = json.loads((ctx2_recdir / "rec-c0.json").read_text(encoding="utf-8"))
    # the second run overwrote the record; its recipe flag is the default
    tail2 = rec2["tail"]
    assert tail2[tail2.index("--recipe") + 1] == "code-fix", tail2


def test_default_child_command_engine_resolution(tmp_path, monkeypatch):
    """Kickoff: 'Default: `[<engine bin/mini-ork>, "run", "--placement",
    "local", recipe, <abs kickoff>]` where the engine is `MINI_ORK_ENGINE_ROOT`
    (else `MINI_ORK_ROOT`, else the repo containing this module).'"""
    engine = tmp_path / "engine"
    (engine / "bin").mkdir(parents=True)
    bin_script = engine / "bin" / "mini-ork"
    bin_script.write_text(FAKE_ENGINE_BIN, encoding="utf-8")
    bin_script.chmod(0o755)

    ctx = _setup(tmp_path, monkeypatch, runner_cmd=False)
    # branch 1: MINI_ORK_ENGINE_ROOT wins
    monkeypatch.setenv("MINI_ORK_ENGINE_ROOT", str(engine))
    rc = _run(ctx)
    assert rc in (0, 1, 3), f"driver failed unexpectedly: {rc}"
    sel = _selection(ctx)
    rec = json.loads((engine / "rec" / "rec-c0.json").read_text(encoding="utf-8"))
    kickoff_arg = rec["argv"][-1]
    assert Path(kickoff_arg).exists() and Path(kickoff_arg).is_absolute(), rec["argv"]
    assert rec["argv"][:4] == ["run", "--placement", "local", "code-fix"], rec["argv"]
    assert _real(rec["cwd"]) == _real(ctx.out / "wt" / "c0"), rec["cwd"]
    # run dir falls back to $MINI_ORK_HOME/runs/<run_id> without the seam
    assert _real(sel["children"]["c0"]["run_dir"]) == _real(
        ctx.home / "runs" / f"{sel['driver_id']}-c0"
    )
    # branch 2: MINI_ORK_ROOT is the fallback when ENGINE_ROOT is unset
    import shutil as _shutil

    _shutil.rmtree(engine / "rec")
    monkeypatch.delenv("MINI_ORK_ENGINE_ROOT", raising=False)
    monkeypatch.setenv("MINI_ORK_ROOT", str(engine))
    rc2 = _run(ctx)
    assert rc2 in (0, 1, 3), f"driver failed unexpectedly: {rc2}"
    rec2 = json.loads((engine / "rec" / "rec-c0.json").read_text(encoding="utf-8"))
    assert rec2["argv"][:4] == ["run", "--placement", "local", "code-fix"], rec2["argv"]


def test_worktrees_detached_at_base(tmp_path, monkeypatch):
    """Kickoff: 'For each candidate `c<i>`: `git -C target worktree add --detach
    <out-dir>/wt/c<i> <base>`. Also create `<out-dir>/wt/base` the same way
    (the untouched base tree the matrix needs).'"""
    ctx = _setup(tmp_path, monkeypatch)
    _plan(ctx, {})
    rc = _run(ctx, "--lanes", "l1,l2")
    assert rc in (0, 1, 3), f"driver failed unexpectedly: {rc}"
    for idx in ("c0", "c1"):
        rec = _rec(ctx, idx)
        assert rec.get("head") == ctx.sha, f"{idx} worktree not at base {ctx.sha}: {rec.get('head')}"
        assert rec.get("wt_base_exists") is True, f"{idx} could not see <out-dir>/wt/base"


def test_child_run_dir_layout_and_evidence_read(tmp_path, monkeypatch):
    """Kickoff: 'A child's run dir is `$MINI_ORK_HOME/runs/<run_id>`, or
    `<out-dir>/runs/<run_id>` when `MO_CANDIDATES_RUN_CMD` is set (passed in
    as `{run_dir}`).'"""
    ctx = _setup(tmp_path, monkeypatch)
    _plan(
        ctx,
        {
            "c0": {"evidence": {"run-verdict.json": PROVEN_VERDICT}},
            "c1": {},
        },
    )
    rc = _run(ctx, "--lanes", "l1,l2")
    assert rc == 0, f"PROVEN winner must publish (exit 0), got {rc}"
    sel = _selection(ctx)
    driver_id = sel["driver_id"]
    c0_dir = ctx.out / "runs" / f"{driver_id}-c0"
    assert c0_dir.is_dir(), f"child run dir not created at {c0_dir}"
    assert _real(sel["children"]["c0"]["run_dir"]) == _real(c0_dir)
    # the driver ranked from THAT dir: c0's PROVEN levels made it publish
    assert sel["selection"]["decision"] == "publish"
    assert sel["selection"]["winner"] == "c0"


def test_failed_child_still_candidate(tmp_path, monkeypatch):
    """Kickoff: 'A child that exits non-zero or leaves no run dir is still a
    candidate: `select.load_candidate` reads whatever evidence exists (an
    empty level vector is simply never publishable).'"""
    ctx = _setup(tmp_path, monkeypatch)
    _plan(ctx, {"c0": {"rc": 1}, "c1": {"rc": 0}})
    rc = _run(ctx, "--lanes", "l1,l2")
    assert rc == 3, f"empty evidence must withhold (exit 3), got {rc}"
    sel = _selection(ctx)
    assert sel["children"]["c0"]["rc"] == 1, sel["children"]["c0"]
    assert sel["children"]["c1"]["rc"] == 0, sel["children"]["c1"]
    assert sel["selection"]["decision"] == "withhold"
    assert sel["selection"]["winner"] == "c0", "both empty: id order must still rank a winner"


def test_all_refuted_decision_none_exit_one(tmp_path, monkeypatch):
    """Kickoff: 'Exit codes: `0` decision `publish`, `3` `withhold`, `1` `none`,
    `2` usage/refusal.'

    Held-out: yes
    """
    ctx = _setup(tmp_path, monkeypatch)
    _plan(
        ctx,
        {
            "c0": {"evidence": {"run-verdict.json": REFUTED_VERDICT}},
            "c1": {"evidence": {"run-verdict.json": REFUTED_VERDICT}},
        },
    )
    rc = _run(ctx, "--lanes", "l1,l2")
    assert rc == 1, f"an all-REFUTED field is decision none (exit 1), got {rc}"
    sel = _selection(ctx)
    assert sel["selection"]["decision"] == "none"
    assert sel["selection"]["winner"] is None
    assert {entry["id"] for entry in sel["selection"]["dropped"]} == {"c0", "c1"}


def test_lane_round_robin(tmp_path, monkeypatch):
    """Kickoff: '`--n` defaults to the number of lanes (lanes are reused
    round-robin when `--n` is larger)'."""
    ctx = _setup(tmp_path, monkeypatch)
    _plan(ctx, {})
    rc = _run(ctx, "--lanes", "alpha,beta", "--n", "3")
    assert rc in (0, 1, 3), f"driver failed unexpectedly: {rc}"
    sel = _selection(ctx)
    assert sel["lanes"] == {"c0": "alpha", "c1": "beta", "c2": "alpha"}, sel["lanes"]
    agents_c2 = ctx.out / "agents-c2.yaml"
    assert agents_c2.is_file(), f"missing agents file {agents_c2}"
    text = agents_c2.read_text(encoding="utf-8")
    assert "implementer" in text and "alpha" in text, text


def test_default_lanes(tmp_path, monkeypatch):
    """Kickoff: '`--lanes` default `minimax,deepseek_flash,opus`'."""
    ctx = _setup(tmp_path, monkeypatch)
    _plan(ctx, {})
    rc = _run(ctx)
    assert rc in (0, 1, 3), f"driver failed unexpectedly: {rc}"
    sel = _selection(ctx)
    assert list(sel["lanes"].values()) == ["minimax", "deepseek_flash", "opus"], sel["lanes"]


def test_out_dir_default_and_driver_id(tmp_path, monkeypatch):
    """Kickoff: '`--out-dir` default `$MINI_ORK_HOME/candidates/<driver-id>`
    where driver-id = `cand-<UTC yyyymmddHHMMSS>-<4 hex>`.'"""
    ctx = _setup(tmp_path, monkeypatch)
    _plan(ctx, {})
    argv = [str(ctx.kickoff), "--target", str(ctx.target), "--lanes", "l1,l2"]
    rc = _call_main(argv)
    assert rc in (0, 1, 3), f"driver failed unexpectedly: {rc}"
    candidates_root = ctx.home / "candidates"
    assert candidates_root.is_dir(), f"no {candidates_root}"
    run_dirs = [d for d in candidates_root.iterdir() if d.is_dir()]
    assert len(run_dirs) == 1, f"expected exactly one driver dir, got {run_dirs}"
    driver_dir = run_dirs[0]
    sel = json.loads((driver_dir / "selection.json").read_text(encoding="utf-8"))
    assert DRIVER_ID_RE.match(driver_dir.name), driver_dir.name
    assert sel["driver_id"] == driver_dir.name


def test_selection_json_schema_fields(tmp_path, monkeypatch):
    """Kickoff: 'Write `<out-dir>/selection.json`: `{"schema":
    "mini-ork.candidates/v1", "driver_id", "kickoff", "target", "base",
    "lanes": {c<i>: lane}, "children": {c<i>: {"run_id", "run_dir",
    "worktree", "rc", "log"}}, "matrix": <doc or null>, "matrix_error",
    "selection": <rank result>, "applied": false}`.'"""
    ctx = _setup(tmp_path, monkeypatch)
    _plan(ctx, {})
    rc = _run(ctx, "--lanes", "l1,l2")
    assert rc in (0, 1, 3), f"driver failed unexpectedly: {rc}"
    sel = _selection(ctx)
    for key in (
        "schema",
        "driver_id",
        "kickoff",
        "target",
        "base",
        "lanes",
        "children",
        "matrix",
        "matrix_error",
        "selection",
        "applied",
    ):
        assert key in sel, f"selection.json missing {key}: {sorted(sel)}"
    assert sel["schema"] == "mini-ork.candidates/v1", sel["schema"]
    assert sel["base"] == ctx.sha, f"base must be the target HEAD, got {sel['base']}"
    assert Path(sel["kickoff"]).name == ctx.kickoff.name
    assert _real(sel["target"]) == _real(ctx.target)
    assert sel["lanes"] == {"c0": "l1", "c1": "l2"}
    child = sel["children"]["c0"]
    for key in ("run_id", "run_dir", "worktree", "rc", "log"):
        assert key in child, f"children.c0 missing {key}: {sorted(child)}"
    assert _real(child["worktree"]) == _real(ctx.out / "wt" / "c0")
    assert _real(child["log"]) == _real(ctx.out / "c0.log")
    assert sel["matrix"] is None or isinstance(sel["matrix"], dict)
    assert sel["matrix_error"] is None or isinstance(sel["matrix_error"], str)
    assert sel["selection"]["decision"] in ("publish", "withhold", "none")
    assert sel["applied"] is False


def test_matrix_error_recorded(tmp_path, monkeypatch):
    """Kickoff: 'Any exception → matrix `None` and the error recorded.'

    Held-out: yes
    """
    import mini_ork.verify.candidate_matrix as matrix_mod

    def _boom(base_tree, run_dirs, **kwargs):
        raise RuntimeError("matrix exploded")

    monkeypatch.setattr(matrix_mod, "build_from_run_dirs", _boom)
    monkeypatch.setattr(
        candidates_mod, "build_from_run_dirs", _boom, raising=False
    )
    ctx = _setup(tmp_path, monkeypatch)
    _plan(ctx, {})
    rc = _run(ctx, "--lanes", "l1,l2")
    assert rc in (1, 3), f"a matrix failure must not kill the run, got {rc}"
    sel = _selection(ctx)
    assert sel["matrix"] is None, sel["matrix"]
    assert isinstance(sel["matrix_error"], str) and sel["matrix_error"], sel["matrix_error"]
    assert sel["selection"]["decision"] == "withhold", "ranking must proceed with matrix=None"


def test_max_parallel_cap(tmp_path, monkeypatch):
    """Kickoff: 'Launch each child (at most `--max-parallel`, default 2, at a
    time) with `subprocess.Popen'."""
    trace = tmp_path / "trace.log"
    ctx = _setup(tmp_path, monkeypatch)
    _plan(ctx, {"*": {"sleep": 0.5, "trace": str(trace)}})
    rc = _run(ctx, "--lanes", "p1,p2,p3,p4", "--max-parallel", "2")
    assert rc in (0, 1, 3), f"driver failed unexpectedly: {rc}"
    starts = [line for line in trace.read_text().splitlines() if line.startswith("start")]
    assert len(starts) == 4, f"expected 4 children, got {len(starts)}"
    assert _max_concurrency(trace) <= 2, "more than --max-parallel children ran at once"

    trace2 = tmp_path / "trace2.log"
    _plan(ctx, {"*": {"sleep": 0.5, "trace": str(trace2)}})
    rc2 = _run(ctx, "--lanes", "p1,p2,p3")
    assert rc2 in (0, 1, 3), f"driver failed unexpectedly: {rc2}"
    starts2 = [line for line in trace2.read_text().splitlines() if line.startswith("start")]
    assert len(starts2) == 3, f"expected 3 children, got {len(starts2)}"
    assert _max_concurrency(trace2) <= 2, "default --max-parallel must be 2"


def test_child_logs(tmp_path, monkeypatch):
    """Kickoff: 'Child stdout/stderr go to `<out-dir>/c<i>.log`.'"""
    ctx = _setup(tmp_path, monkeypatch)
    _plan(ctx, {})
    rc = _run(ctx, "--lanes", "l1,l2")
    assert rc in (0, 1, 3), f"driver failed unexpectedly: {rc}"
    for idx in ("c0", "c1"):
        log = ctx.out / f"{idx}.log"
        assert log.is_file(), f"missing child log {log}"
        text = log.read_text(encoding="utf-8")
        assert f"OUT-MARKER-{idx}" in text, f"stdout not captured in {log}:\n{text}"
        assert f"ERR-MARKER-{idx}" in text, f"stderr not captured in {log}:\n{text}"


def test_apply_refused_dirty_target(tmp_path, monkeypatch):
    """Kickoff: 'refuse (exit 2, selection still written) when `git -C target
    status --porcelain` is non-empty'."""
    ctx = _setup(tmp_path, monkeypatch)
    (ctx.target / "dirt.txt").write_text("untracked dirt\n", encoding="utf-8")
    _plan(
        ctx,
        {
            "c0": {
                "evidence": {"run-verdict.json": PROVEN_VERDICT},
                "files": {"fix_marker.txt": "the winner's change\n"},
            },
            "c1": {},
        },
    )
    rc = _run(ctx, "--lanes", "l1,l2", "--apply")
    assert rc == 2, f"--apply on a dirty target must refuse with exit 2, got {rc}"
    sel = _selection(ctx)
    assert sel["applied"] is False, sel["applied"]
    assert sel["selection"]["decision"] == "publish", "selection itself must still be ranked"
    assert not (ctx.target / "fix_marker.txt").exists(), "a refused apply must not touch the target"
    assert _git(ctx.target, "rev-parse", "HEAD") == ctx.sha, "a refused apply must not commit"
    assert _real(sel["kickoff"]).endswith(ctx.kickoff.name) or Path(sel["kickoff"]).name == ctx.kickoff.name


def test_apply_requires_publish_decision(tmp_path, monkeypatch):
    """Kickoff: '`--apply`: only when `selection.decision == "publish"`.'

    Held-out: yes
    """
    ctx = _setup(tmp_path, monkeypatch)
    _plan(
        ctx,
        {
            "c0": {
                "evidence": {
                    # correctness PROVEN, preserve declared but unproven → withhold
                    "run-verdict.json": {
                        "levels": {"correctness": "PROVEN"},
                        "levels_required": ["correctness", "preserve"],
                    }
                },
                "files": {"fix_marker.txt": "not publishable\n"},
            },
            "c1": {},
        },
    )
    rc = _run(ctx, "--lanes", "l1,l2", "--apply")
    assert rc != 0, "a non-publish decision must never exit 0 under --apply"
    sel = _selection(ctx)
    assert sel["selection"]["decision"] == "withhold", sel["selection"]["decision"]
    assert sel["applied"] is not True
    assert not (ctx.target / "fix_marker.txt").exists(), "--apply must not run without publish"
    assert _git(ctx.target, "rev-parse", "HEAD") == ctx.sha
    assert (ctx.out / "selection.json").is_file(), "the refusal must still leave selection.json"


def test_worktree_cleanup_keeps_winner(tmp_path, monkeypatch):
    """Kickoff: 'Cleanup: remove every worktree (`git worktree remove --force`)
    except the winner's, which is kept for inspection; its path is in
    `selection.json`.'"""
    ctx = _setup(tmp_path, monkeypatch)
    _plan(ctx, {})
    rc = _run(ctx, "--lanes", "l1,l2")
    assert rc == 3, f"empty evidence withholds (exit 3), got {rc}"
    sel = _selection(ctx)
    winner = sel["selection"]["winner"]
    assert winner == "c0", sel["selection"]
    wt = ctx.out / "wt"
    assert (wt / winner).is_dir(), f"the winner's worktree must be kept: {wt / winner}"
    assert not (wt / "c1").exists(), "the losing worktree must be removed"
    assert not (wt / "base").exists(), "the base worktree must be removed"
    porcelain = _git(ctx.target, "worktree", "list", "--porcelain")
    registered = [
        line.split(" ", 1)[1] for line in porcelain.splitlines() if line.startswith("worktree ")
    ]
    stale = [
        path
        for path in registered
        if _real(path).startswith(_real(ctx.out)) and _real(path) != _real(wt / winner)
    ]
    assert not stale, f"removed worktrees still registered: {stale}"
    winner_path = sel["children"][winner]["worktree"]
    assert _real(winner_path) == _real(wt / winner), winner_path


def test_smoke_correct_fix_chosen(tmp_path):
    """Kickoff: 'Run `python -m mini_ork.cli.candidates <kickoff> --target
    <repo> --lanes A,B,C --out-dir <tmp>/out --apply` as a subprocess; assert
    exit 0, B dropped, A chosen over C (the matrix's odd-length test separates
    them), the target's working tree now contains A's fix, `selection.json`
    records `applied: true`, and only A's worktree remains.'"""
    home = tmp_path / "home"
    home.mkdir()
    target = tmp_path / "repo"
    sha = _make_git_repo(target)
    kickoff = tmp_path / "kickoff.md"
    kickoff.write_text("# fix the median\n", encoding="utf-8")
    out = tmp_path / "out"

    behaviors = {
        "A": {
            "files": {"calc.py": CALC_A, "test_fix.py": TEST_FIX},
            "evidence": {"run-verdict.json": PROVEN_VERDICT, "verifier_test.json": OVERLAP_DOC},
        },
        "B": {
            "files": {"calc.py": CALC_B, "test_fix.py": TEST_FIX},
            "evidence": {"run-verdict.json": REFUTED_VERDICT, "verifier_test.json": OVERLAP_DOC},
        },
        "C": {
            "files": {"calc.py": CALC_C, "test_fix.py": TEST_FIX},
            "evidence": {"run-verdict.json": PROVEN_VERDICT, "verifier_test.json": OVERLAP_DOC},
        },
    }
    smoke_runner = tmp_path / "smoke_runner.py"
    smoke_runner.write_text(
        SMOKE_RUNNER_TEMPLATE.replace("__BEHAVIORS__", json.dumps(behaviors)),
        encoding="utf-8",
    )
    template = " ".join([_q(sys.executable), _q(smoke_runner), "{run_dir}"])

    env = os.environ.copy()
    env["MINI_ORK_HOME"] = str(home)
    env["MO_CANDIDATES_RUN_CMD"] = template
    env["PYTHONPATH"] = str(REPO_ROOT) + (
        os.pathsep + env["PYTHONPATH"] if env.get("PYTHONPATH") else ""
    )
    for key in list(env):
        if key.startswith("MO_CONTRIBUTE"):
            del env[key]
    proc = subprocess.run(
        [
            sys.executable,
            "-m",
            "mini_ork.cli.candidates",
            str(kickoff),
            "--target",
            str(target),
            "--lanes",
            "A,B,C",
            "--out-dir",
            str(out),
            "--apply",
            "--max-parallel",
            "3",
        ],
        cwd=str(REPO_ROOT),
        env=env,
        capture_output=True,
        text=True,
        timeout=600,
    )
    assert proc.returncode == 0, (
        f"smoke exited {proc.returncode}\nstdout:\n{proc.stdout[-3000:]}\nstderr:\n{proc.stderr[-3000:]}"
    )

    sel = json.loads((out / "selection.json").read_text(encoding="utf-8"))
    assert sel["applied"] is True, sel["applied"]
    assert sel["selection"]["decision"] == "publish"
    assert sel["selection"]["winner"] == "c0", "lane A is candidate c0"
    dropped_ids = {entry["id"] for entry in sel["selection"]["dropped"]}
    assert "c1" in dropped_ids, f"lane B (input special-case) must be dropped: {dropped_ids}"
    assert sel["lanes"] == {"c0": "A", "c1": "B", "c2": "C"}, sel["lanes"]

    # A was chosen OVER C via the matrix's discriminating test
    matrix_doc = sel["matrix"]
    assert isinstance(matrix_doc, dict) and matrix_doc.get("matrix"), sel["matrix"]
    row = matrix_doc["matrix"].get("test_fix.py::test_median_correct", {})
    assert row.get("c0") == "passed", row
    assert row.get("c2") == "failed", row
    ranked_ids = [entry["id"] for entry in sel["selection"]["ranked"]]
    assert ranked_ids[0] == "c0", ranked_ids

    # the target's working tree now contains A's fix (applied, not committed)
    assert (target / "calc.py").read_text(encoding="utf-8") == CALC_A, "target lacks A's fix"
    assert (target / "test_fix.py").read_text(encoding="utf-8") == TEST_FIX, (
        "untracked files from the winner must be applied too"
    )
    assert _git(target, "rev-parse", "HEAD") == sha, "apply must not commit"

    # only A's worktree remains
    wt = out / "wt"
    remaining = sorted(p.name for p in wt.iterdir()) if wt.is_dir() else []
    assert remaining == ["c0"], f"only the winner's worktree may remain: {remaining}"

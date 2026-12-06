"""Unit tests for the ``candidates`` driver (VF-K17c).

The deterministic seam is ``MO_CANDIDATES_RUN_CMD``: a small fake runner reads a
per-candidate plan, records its argv/cwd/environment, writes files into the
candidate worktree and evidence into the run directory, then exits with the
planned code. No model and no real pytest are involved here.
"""

from __future__ import annotations

import json
import os
import shlex
import subprocess
import sys
from pathlib import Path

import mini_ork.cli.candidates as candidates_mod

FAKE_RUNNER = r'''
import json
import os
import sys


def main():
    plan_path, rec_dir = sys.argv[1], sys.argv[2]
    tail = sys.argv[3:]
    with open(plan_path, "r", encoding="utf-8") as handle:
        plan = json.load(handle)
    rid = os.environ.get("MINI_ORK_RUN_ID", "")
    idx = rid.rsplit("-", 1)[-1] if "-" in rid else "unknown"
    beh = plan.get(idx, plan.get("*")) or {}

    def flag(name):
        if name in tail and tail.index(name) + 1 < len(tail):
            return tail[tail.index(name) + 1]
        return ""

    worktree = flag("--wt") or os.environ.get("MO_TARGET_CWD", "")
    run_dir = flag("--rd")
    record = {
        "idx": idx,
        "run_id": rid,
        "cwd": os.getcwd(),
        "argv": sys.argv,
        "tail": tail,
        "env": dict(os.environ),
        "agents_text": None,
    }
    agents = os.environ.get("MINI_ORK_AGENTS", "")
    if agents and os.path.isfile(agents):
        with open(agents, "r", encoding="utf-8") as handle:
            record["agents_text"] = handle.read()
    os.makedirs(rec_dir, exist_ok=True)
    with open(os.path.join(rec_dir, "rec-%s.json" % idx), "w", encoding="utf-8") as handle:
        json.dump(record, handle)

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
    sys.exit(int(beh.get("rc", 0)))


main()
'''

PROVEN = {"levels": {"preserve": "PROVEN", "correctness": "PROVEN"},
          "levels_required": ["preserve", "correctness"]}
REFUTED = {"levels": {"preserve": "REFUTED", "correctness": "PROVEN"},
           "levels_required": ["preserve", "correctness"]}


def _git(root: Path, *args: str) -> str:
    proc = subprocess.run(
        ["git", "-C", str(root), *args], capture_output=True, text=True, check=True
    )
    return proc.stdout.strip()


def _make_repo(root: Path) -> str:
    root.mkdir(parents=True, exist_ok=True)
    _git(root, "init", "-q")
    _git(root, "config", "user.email", "unit@example.test")
    _git(root, "config", "user.name", "Unit Test")
    _git(root, "config", "commit.gpgsign", "false")
    (root / "calc.py").write_text("def median(xs):\n    return xs[len(xs) // 2]\n", encoding="utf-8")
    _git(root, "add", ".")
    _git(root, "commit", "-q", "-m", "init")
    return _git(root, "rev-parse", "HEAD")


class Env:
    """tmp_path scaffold shared by the probes."""

    def __init__(self, tmp_path: Path, monkeypatch) -> None:
        self.tmp = tmp_path
        self.home = tmp_path / "home"
        self.home.mkdir()
        self.target = tmp_path / "repo"
        self.base = _make_repo(self.target)
        self.kickoff = tmp_path / "kickoff.md"
        self.kickoff.write_text("# fix it\n", encoding="utf-8")
        self.out = tmp_path / "out"
        self.plan = tmp_path / "plan.json"
        self.plan.write_text("{}", encoding="utf-8")
        self.rec = tmp_path / "rec"
        self.runner = tmp_path / "runner.py"
        self.runner.write_text(FAKE_RUNNER, encoding="utf-8")
        monkeypatch.setenv("MINI_ORK_HOME", str(self.home))
        monkeypatch.delenv("MINI_ORK_ENGINE_ROOT", raising=False)
        monkeypatch.delenv("MINI_ORK_ROOT", raising=False)
        monkeypatch.setenv("MO_CANDIDATES_RUN_CMD", self.template())

    def template(self) -> str:
        q = shlex.quote
        return " ".join(
            [
                q(sys.executable),
                q(str(self.runner)),
                q(str(self.plan)),
                q(str(self.rec)),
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

    def plan_set(self, doc: dict) -> None:
        self.plan.write_text(json.dumps(doc), encoding="utf-8")

    def argv(self, *extra: str) -> list:
        return [str(self.kickoff), "--target", str(self.target), "--out-dir", str(self.out), *extra]

    def run(self, *extra: str) -> int:
        return candidates_mod.main(self.argv(*extra))

    def selection(self) -> dict:
        return json.loads((self.out / "selection.json").read_text(encoding="utf-8"))

    def record(self, idx: str) -> dict:
        return json.loads((self.rec / f"rec-{idx}.json").read_text(encoding="utf-8"))


def _real(value) -> str:
    return os.path.realpath(str(value))


def test_n_one_refused_creates_nothing(tmp_path, monkeypatch):
    env = Env(tmp_path, monkeypatch)
    assert env.run("--lanes", "l1,l2,l3", "--n", "1") == 2
    assert not env.out.exists()


def test_non_git_target_refused_creates_nothing(tmp_path, monkeypatch):
    env = Env(tmp_path, monkeypatch)
    plain = tmp_path / "plain"
    plain.mkdir()
    rc = candidates_mod.main(
        [str(env.kickoff), "--target", str(plain), "--out-dir", str(env.out), "--lanes", "l1,l2"]
    )
    assert rc == 2
    assert not env.out.exists()


def test_lane_round_robin_and_agents_file(tmp_path, monkeypatch):
    env = Env(tmp_path, monkeypatch)
    env.plan_set({})
    assert env.run("--lanes", "alpha,beta", "--n", "3") in (0, 1, 3)
    sel = env.selection()
    assert sel["lanes"] == {"c0": "alpha", "c1": "beta", "c2": "alpha"}
    text = (env.out / "agents-c2.yaml").read_text(encoding="utf-8")
    assert "implementer" in text and "alpha" in text


def test_child_environment_is_set_and_contribution_stripped(tmp_path, monkeypatch):
    monkeypatch.setenv("MO_CONTRIBUTE_TOKEN", "secret")
    monkeypatch.setenv("MO_CONTRIBUTE_GH_TOKEN", "gh")
    env = Env(tmp_path, monkeypatch)
    env.plan_set({})
    assert env.run("--lanes", "lanex,laney") in (0, 1, 3)
    sel = env.selection()
    rec = env.record("c0")
    child_env = rec["env"]
    assert _real(child_env["MO_TARGET_CWD"]) == _real(env.out / "wt" / "c0")
    assert child_env["MINI_ORK_RUN_ID"] == f"{sel['driver_id']}-c0"
    assert child_env["MO_ROUTING_POLICY"] == "workflow_default"
    assert child_env["MINI_ORK_NONINTERACTIVE"] == "1"
    assert child_env["MINI_ORK_PROFILE_GATE"] == "0"
    assert _real(child_env["MINI_ORK_AGENTS"]) == _real(env.out / "agents-c0.yaml")
    assert "implementer" in rec["agents_text"] and "lanex" in rec["agents_text"]
    assert not [key for key in child_env if key.startswith("MO_CONTRIBUTE")]
    assert _real(rec["cwd"]) == _real(env.out / "wt" / "c0")


def test_run_cmd_template_substitution(tmp_path, monkeypatch):
    env = Env(tmp_path, monkeypatch)
    env.plan_set({})
    assert env.run("--lanes", "l1,l2", "--recipe", "myrecipe") in (0, 1, 3)
    sel = env.selection()
    rec = env.record("c0")
    tail = rec["tail"]

    def value(flag: str) -> str:
        return tail[tail.index(flag) + 1]

    assert value("--tag") == "two words"
    assert value("--rid") == f"{sel['driver_id']}-c0"
    assert _real(value("--wt")) == _real(env.out / "wt" / "c0")
    assert _real(value("--rd")) == _real(env.out / "runs" / f"{sel['driver_id']}-c0")
    assert value("--recipe") == "myrecipe"
    assert Path(value("--kick")).name == env.kickoff.name
    for token in ("{kickoff}", "{recipe}", "{worktree}", "{run_id}", "{run_dir}"):
        assert token not in rec["argv"]


def test_child_command_default_and_template(tmp_path, monkeypatch):
    kickoff = tmp_path / "k.md"
    kickoff.write_text("# k\n", encoding="utf-8")

    engine = tmp_path / "engine"
    (engine / "bin").mkdir(parents=True)
    monkeypatch.setenv("MINI_ORK_ENGINE_ROOT", str(engine))
    argv = candidates_mod.child_command(str(kickoff), "code-fix", dict(os.environ))
    assert argv[:5] == [str(engine / "bin" / "mini-ork"), "run", "--placement", "local", "code-fix"]
    assert argv[-1] == os.path.abspath(kickoff)

    monkeypatch.delenv("MINI_ORK_ENGINE_ROOT")
    monkeypatch.setenv("MINI_ORK_ROOT", str(engine))
    argv = candidates_mod.child_command(str(kickoff), "code-fix", dict(os.environ))
    assert argv[0] == str(engine / "bin" / "mini-ork")

    env = {
        "MO_CANDIDATES_RUN_CMD": "py runner {kickoff} {recipe} {worktree} {run_id} {run_dir} \"two words\"",
    }
    templated = candidates_mod.child_command(
        str(kickoff),
        "r1",
        env,
        worktree="/wt/c0",
        run_id="rid-c0",
        run_dir="/runs/rid-c0",
    )
    assert templated == [
        "py",
        "runner",
        os.path.abspath(kickoff),
        "r1",
        "/wt/c0",
        "rid-c0",
        "/runs/rid-c0",
        "two words",
    ]


def test_apply_refused_on_dirty_target(tmp_path, monkeypatch):
    env = Env(tmp_path, monkeypatch)
    (env.target / "dirt.txt").write_text("dirty\n", encoding="utf-8")
    env.plan_set(
        {
            "c0": {"evidence": {"run-verdict.json": PROVEN}, "files": {"fix.txt": "winner\n"}},
            "c1": {},
        }
    )
    assert env.run("--lanes", "l1,l2", "--apply") == 2
    sel = env.selection()
    assert sel["applied"] is False
    assert sel["selection"]["decision"] == "publish"
    assert not (env.target / "fix.txt").exists()
    assert _git(env.target, "rev-parse", "HEAD") == env.base


def test_apply_not_run_without_publish(tmp_path, monkeypatch):
    env = Env(tmp_path, monkeypatch)
    env.plan_set(
        {
            "c0": {
                "evidence": {
                    "run-verdict.json": {
                        "levels": {"correctness": "PROVEN"},
                        "levels_required": ["correctness", "preserve"],
                    }
                },
                "files": {"fix.txt": "not publishable\n"},
            },
            "c1": {},
        }
    )
    rc = env.run("--lanes", "l1,l2", "--apply")
    # `--apply` is only valid for a publish decision; requesting it otherwise is
    # a refusal (exit 2), not the plain withhold (3) the decision alone would
    # produce. selection.json must still be written.
    assert rc == 2
    sel = env.selection()
    assert sel["selection"]["decision"] == "withhold"
    assert sel["applied"] is False
    assert not (env.target / "fix.txt").exists()
    assert (env.out / "selection.json").is_file()


def test_matrix_error_recorded_and_ranking_continues(tmp_path, monkeypatch):
    env = Env(tmp_path, monkeypatch)
    env.plan_set({})

    def boom(base_tree, run_dirs, **kwargs):
        raise RuntimeError("matrix exploded")

    monkeypatch.setattr(candidates_mod, "build_from_run_dirs", boom)
    assert env.run("--lanes", "l1,l2") in (1, 3)
    sel = env.selection()
    assert sel["matrix"] is None
    assert isinstance(sel["matrix_error"], str) and sel["matrix_error"]
    assert sel["selection"]["decision"] == "withhold"


def test_worktrees_removed_except_winner(tmp_path, monkeypatch):
    env = Env(tmp_path, monkeypatch)
    env.plan_set({})
    assert env.run("--lanes", "l1,l2") == 3
    sel = env.selection()
    winner = sel["selection"]["winner"]
    assert winner == "c0"
    wt = env.out / "wt"
    assert (wt / winner).is_dir()
    assert not (wt / "c1").exists()
    assert not (wt / "base").exists()
    porcelain = _git(env.target, "worktree", "list", "--porcelain")
    registered = [
        line.split(" ", 1)[1] for line in porcelain.splitlines() if line.startswith("worktree ")
    ]
    stale = [
        path
        for path in registered
        if _real(path).startswith(_real(env.out)) and _real(path) != _real(wt / winner)
    ]
    assert not stale


# ---------------------------------------------------------------------------
# VF-K17c3: absolute homes, a clean applied patch, safe templates
# ---------------------------------------------------------------------------


def test_unset_home_shared_absolute_and_evidence_found(tmp_path, monkeypatch):
    """With MINI_ORK_HOME unset and the driver on a different cwd than the
    target, every child gets the driver's one absolute home and the driver reads
    the evidence the children wrote there."""
    env = Env(tmp_path, monkeypatch)
    monkeypatch.delenv("MINI_ORK_HOME", raising=False)
    driver_cwd = tmp_path / "driver cwd"
    driver_cwd.mkdir()
    monkeypatch.chdir(driver_cwd)
    env.plan_set(
        {
            "c0": {"evidence": {"run-verdict.json": PROVEN}},
            "c1": {},
        }
    )
    assert env.run("--lanes", "l1,l2") == 0

    sel = env.selection()
    assert sel["selection"]["decision"] == "publish"
    assert sel["selection"]["winner"] == "c0"
    expected_home = _real(driver_cwd / ".mini-ork")
    for idx in ("c0", "c1"):
        child_home = env.record(idx)["env"]["MINI_ORK_HOME"]
        assert os.path.isabs(child_home), child_home
        assert _real(child_home) == expected_home, child_home


def test_out_dir_inside_target_refused_creates_nothing(tmp_path, monkeypatch):
    env = Env(tmp_path, monkeypatch)
    inside = env.target / "inside out"
    rc = candidates_mod.main(
        [
            str(env.kickoff),
            "--target",
            str(env.target),
            "--out-dir",
            str(inside),
            "--lanes",
            "l1,l2",
        ]
    )
    assert rc == 2
    assert not inside.exists(), "the refused out-dir must not be created"
    assert _git(env.target, "status", "--porcelain") == "", "the target must stay clean"
    assert not env.out.exists()


def test_apply_lands_only_real_changes_and_leaves_real_index_untouched(tmp_path, monkeypatch):
    env = Env(tmp_path, monkeypatch)
    (env.target / ".gitignore").write_text("ignored.log\n", encoding="utf-8")
    _git(env.target, "add", ".gitignore")
    _git(env.target, "commit", "-q", "-m", "ignore")
    fixed_calc = "def median(xs):\n    return sorted(xs)[(len(xs) - 1) // 2]\n"
    env.plan_set(
        {
            "c0": {
                "evidence": {"run-verdict.json": PROVEN},
                "files": {
                    "calc.py": fixed_calc,
                    ".mini-ork/state": '{"run": "state"}\n',
                    "__pycache__/x.pyc": "BYTECODE\n",
                    "ignored.log": "ignored\n",
                    "new_source.py": "NEW = 1\n",
                },
            },
            "c1": {},
        }
    )
    assert env.run("--lanes", "l1,l2", "--apply") == 0

    sel = env.selection()
    assert sel["applied"] is True
    applied = set(sel["applied_files"])
    assert applied == {"calc.py", "new_source.py"}, applied

    # only the real change and the real new source file landed
    assert (env.target / "calc.py").read_text(encoding="utf-8") == fixed_calc
    assert (env.target / "new_source.py").is_file()
    assert not (env.target / ".mini-ork" / "state").exists()
    assert not (env.target / "__pycache__" / "x.pyc").exists()
    assert not (env.target / "ignored.log").exists()

    # the winner worktree's real index was never marked intent-to-add
    winner_wt = env.out / "wt" / sel["selection"]["winner"]
    listed = sorted(_git(winner_wt, "ls-files").split())
    assert listed == [".gitignore", "calc.py"], listed


def test_template_placeholder_with_space_stays_one_argv_element(tmp_path, monkeypatch):
    env = Env(tmp_path, monkeypatch)
    env.plan_set({})
    spaced_out = tmp_path / "out dir"
    rc = candidates_mod.main(
        [
            str(env.kickoff),
            "--target",
            str(env.target),
            "--out-dir",
            str(spaced_out),
            "--lanes",
            "l1,l2",
        ]
    )
    assert rc in (0, 1, 3)
    sel = json.loads((spaced_out / "selection.json").read_text(encoding="utf-8"))
    tail = env.record("c0")["tail"]

    def value(flag: str) -> str:
        return tail[tail.index(flag) + 1]

    assert value("--wt") == str(spaced_out / "wt" / "c0"), tail
    assert value("--rd") == str(spaced_out / "runs" / f"{sel['driver_id']}-c0"), tail


def test_default_child_command_passes_workspace_in_place(tmp_path, monkeypatch):
    monkeypatch.delenv("MO_CANDIDATES_RUN_CMD", raising=False)
    monkeypatch.setenv("MINI_ORK_ENGINE_ROOT", str(tmp_path / "engine"))
    kickoff = tmp_path / "k.md"
    kickoff.write_text("# k\n", encoding="utf-8")
    argv = candidates_mod.child_command(str(kickoff), "code-fix", dict(os.environ))
    assert argv[:5] == [
        str(tmp_path / "engine" / "bin" / "mini-ork"),
        "run",
        "--placement",
        "local",
        "code-fix",
    ]
    assert argv[-3:-1] == ["--workspace", "in-place"], argv
    assert argv[-1] == os.path.abspath(kickoff)

    child_env = candidates_mod._child_env("/wt", "rid-c0", "/agents.yaml", "/abs/home")
    assert child_env["MINI_ORK_HOME"] == "/abs/home"
    assert child_env["MO_WORKSPACE_MODE"] == "in-place"

"""The planner-side author's ``## Security fix`` section: materialise + seal.

A ``code-fix`` kickoff that carries a security section names its exploit tests,
functional command and (optionally) deception target; the planner-side author
node may write the same section into ``authored-evidence.md`` when the kickoff
names a vulnerability but no section of its own. These tests pin Done When
1(a)-(d) of the Q3b kickoff:

* (a) an authored section and no kickoff section -> the exploit test lands in
  the target tree, the pins verify, and ``security-fix-source`` says
  ``authored``;
* (b) a kickoff with its own section -> the authored one is ignored;
* (c) a failed authorship separation -> neither section is materialised;
* (d) a second implementer dispatch -> nothing is re-materialised.

Hermetic: a temporary target tree, run dir, engine home, workflow and ledger;
no network, no model call, no provider credential.
"""
from __future__ import annotations

import json
import sqlite3
import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest

from mini_ork.cli import execute
from mini_ork.verify import security_kickoff

EXPLOIT_PATH = "tests/unit/test_authored_exploit.py"
HUMAN_EXPLOIT_PATH = "tests/unit/test_human_exploit.py"
SECURITY_SOURCE = "security-fix-source"
WINDOW_SEAL_KEY = "independent_check_window_closed"

#: The ``## Security fix`` section in the exact format ``security_kickoff.parse``
#: reads: one exploit-test heading with a fenced python block, then a functional
#: command with a fenced bash block.
SECURITY_SECTION = """## Security fix

### Exploit test: {path}

```python
def test_exploit_reproduces_the_vulnerability():
    assert False, "the vulnerability is still exploitable"
```

### Functional command

```bash
python3 -m pytest tests/unit/test_area.py -q
```
"""

INDEPENDENT_SECTION = """## Independent check

### Check test: check_repro_bug.py

```python
def test_reproduces_the_kickoff_bug():
    assert True
```
"""

#: A kickoff that carries its own security section — the human's.
HUMAN_KICKOFF = """# Kickoff

## Security fix

### Exploit test: %s

```python
def test_human_exploit():
    assert False
```

### Functional command

```bash
python3 -m pytest tests/unit/test_area.py -q
```
""" % HUMAN_EXPLOIT_PATH

#: The author lane and the implementer lane resolve to different families, so
#: the authorship separation holds without a network call.
WORKFLOW = """\
version: "0.1.0"
task_class: code_fix
nodes:
  - name: independent_check_author
    type: researcher
    model_lane: spec_author_lane
    prompt_ref: prompts/independent-check-author.md
    dispatch_mode: serial
  - name: implementer
    type: implementer
    model_lane: spec_impl_lane
    prompt_ref: prompts/implementer.md
    dispatch_mode: serial
"""

AGENTS = """\
lanes:
  spec_author_lane: spec_author_family
  spec_impl_lane: spec_impl_family
"""


@pytest.fixture
def authored_env(tmp_path, monkeypatch):
    """A run dir, a target tree, an engine home, a workflow and a ledger."""
    root = tmp_path / "root"
    home = tmp_path / "home"
    run = home / "runs" / "authored-security-run"
    target = tmp_path / "target"
    for path in (root, home, run, target):
        path.mkdir(parents=True)

    for config_dir in (root / "config", home / "config"):
        config_dir.mkdir(parents=True)
        (config_dir / "agents.yaml").write_text(AGENTS, encoding="utf-8")

    workflow = root / "recipes" / "code-fix" / "workflow.yaml"
    workflow.parent.mkdir(parents=True)
    workflow.write_text(WORKFLOW, encoding="utf-8")

    kickoff = tmp_path / "kickoff.md"
    kickoff.write_text("# Kickoff\n\nFix the thing.\n", encoding="utf-8")

    db = home / "state.db"
    con = sqlite3.connect(db)
    try:
        con.execute("CREATE TABLE task_runs (id TEXT PRIMARY KEY, notes TEXT)")
        con.execute("INSERT INTO task_runs (id, notes) VALUES (?, NULL)",
                    (run.name,))
        con.commit()
    finally:
        con.close()

    (run / "run_profile.json").write_text(json.dumps({
        "recipe": "code-fix",
        "task_class": "code_fix",
        "kickoff_path": str(kickoff),
        "roots": {"home": str(home), "run_dir": str(run),
                  "target": str(target), "engine": str(root)},
    }), encoding="utf-8")

    monkeypatch.setenv("MINI_ORK_HOME", str(home))
    monkeypatch.setenv("MINI_ORK_RUN_DIR", str(run))
    monkeypatch.setenv("MINI_ORK_RUN_ID", run.name)
    monkeypatch.setenv("MINI_ORK_ROOT", str(root))
    monkeypatch.setenv("MINI_ORK_DB", str(db))
    monkeypatch.setenv("MINI_ORK_RECIPE", "code-fix")
    monkeypatch.setenv("MINI_ORK_WORKFLOW", str(workflow))
    monkeypatch.setenv("MO_TARGET_CWD", str(target))
    for name in ("MINI_ORK_AGENTS", "MO_LANE_OVERRIDES", "MINI_ORK_KICKOFF"):
        monkeypatch.delenv(name, raising=False)

    return SimpleNamespace(
        tmp=tmp_path, root=root, home=home, run=run, target=target,
        db=db, workflow=workflow)


def _write_authored(run, *sections):
    """Write ``authored-evidence.md`` with the given sections, in order."""
    text = "\n".join(sections)
    (Path(run) / "authored-evidence.md").write_text(text, encoding="utf-8")


def _seal_path(home, run):
    return Path(home) / "state" / "seals" / (Path(run).name + ".json")


def test_the_authored_security_section_lands_in_the_target_tree(authored_env):
    """Done When 1(a): an authored section, no kickoff section -> target tree."""
    run, target = authored_env.run, authored_env.target
    _write_authored(run, INDEPENDENT_SECTION,
                    SECURITY_SECTION.format(path=EXPLOIT_PATH))

    execute._materialize_authored_independent_check(str(run))

    exploit = target / EXPLOIT_PATH
    assert exploit.is_file(), (
        "the authored exploit test was not written into the target tree")
    assert "still exploitable" in exploit.read_text(encoding="utf-8")
    assert security_kickoff.verify_pins(str(run), str(target)) == []
    assert (run / SECURITY_SOURCE).read_text(
        encoding="utf-8").strip() == "authored"
    # The independent check still materialises beside the security section.
    assert (run / "independent-checks" / "check_repro_bug.py").is_file()


def test_the_kickoffs_security_section_wins_over_the_authored_one(
        authored_env):
    """Done When 1(b): a materialised kickoff section means the authored one is
    ignored — the human always wins."""
    run, target = authored_env.run, authored_env.target
    human_spec = security_kickoff.parse(HUMAN_KICKOFF)
    assert human_spec is not None
    security_kickoff.materialize(human_spec, str(run), str(target))
    (run / SECURITY_SOURCE).write_text("kickoff\n", encoding="utf-8")
    _write_authored(run, SECURITY_SECTION.format(path=EXPLOIT_PATH))

    execute._materialize_authored_independent_check(str(run))

    assert not (target / EXPLOIT_PATH).exists(), (
        "the authored section was materialised over the human's section")
    assert (target / HUMAN_EXPLOIT_PATH).is_file()
    assert (run / SECURITY_SOURCE).read_text(
        encoding="utf-8").strip() == "kickoff"
    assert security_kickoff.verify_pins(str(run), str(target)) == []


def test_a_refused_kickoff_section_is_not_overwritten(
        authored_env):
    """Done When 1(b): a kickoff that CARRIES its own security section wins even
    when the kickoff path REFUSED it. The refusal leaves a fail-closed
    ``{"error": ...}`` record and no FIX_SEAL_KEY, so the authored section must
    not materialise over it."""
    run, target = authored_env.run, authored_env.target
    subprocess.run(["git", "init", "-q", str(target)], check=True)
    subprocess.run(
        ["git", "-C", str(target), "-c", "user.email=t@example.invalid",
         "-c", "user.name=T", "commit", "-q", "--allow-empty", "-m", "init"],
        check=True)
    # The kickoff carries its own section; the escaping path is refused by the
    # kickoff materialiser, which records the error and seals nothing.
    (authored_env.tmp / "kickoff.md").write_text(
        HUMAN_KICKOFF.replace(HUMAN_EXPLOIT_PATH, "../outside.py"),
        encoding="utf-8")
    _write_authored(run, SECURITY_SECTION.format(path=EXPLOIT_PATH))

    execute._capture_pre_impl_baseline(str(run))

    record = json.loads((run / "security-fix.json").read_text(encoding="utf-8"))
    assert "error" in record, "the kickoff refusal was not recorded"
    assert security_kickoff._sealed_pin_digest(
        str(run), security_kickoff.FIX_SEAL_KEY) == "", (
        "the refused kickoff section sealed FIX_SEAL_KEY")

    execute._materialize_authored_independent_check(str(run))

    assert json.loads((run / "security-fix.json").read_text(
        encoding="utf-8")) == record, (
        "the authored section overwrote the kickoff's refusal record")
    assert not (target / EXPLOIT_PATH).exists(), (
        "the authored section was materialised over the refused kickoff one")
    source = run / SECURITY_SOURCE
    assert not source.exists() or source.read_text(
        encoding="utf-8").strip() != "authored", (
        "security-fix-source says the authored section won")


def test_a_failed_separation_refuses_both_sections(
        authored_env, monkeypatch, capsys):
    """Done When 1(c): a failed separation materialises neither section, and
    the window still closes."""
    from mini_ork.verify import authorship_separation

    monkeypatch.setattr(
        authorship_separation, "check_separation",
        lambda *args, **kwargs: (
            False, "author_family_is_implementer: x", {}))
    run, target = authored_env.run, authored_env.target
    _write_authored(run, INDEPENDENT_SECTION,
                    SECURITY_SECTION.format(path=EXPLOIT_PATH))

    execute._materialize_authored_independent_check(str(run))

    assert not (target / EXPLOIT_PATH).exists(), (
        "the security section was materialised despite a failed separation")
    assert not (run / "security-fix.json").exists()
    assert not (run / SECURITY_SOURCE).exists()
    assert not (run / "independent-checks").exists()

    seal = json.loads(_seal_path(authored_env.home, run).read_text(
        encoding="utf-8"))
    assert seal.get(WINDOW_SEAL_KEY), (
        "the authoring window stayed open after a refusal")

    refused = [line for line in capsys.readouterr().out.splitlines()
               if "refused" in line.lower()]
    assert len(refused) >= 2, (
        "the two sections were not refused one line each: %r" % (refused,))


def test_a_second_dispatch_materialises_nothing(authored_env):
    """Done When 1(d): a second implementer dispatch is a no-op."""
    run, target = authored_env.run, authored_env.target
    _write_authored(run, INDEPENDENT_SECTION,
                    SECURITY_SECTION.format(path=EXPLOIT_PATH))

    execute._materialize_authored_independent_check(str(run))
    assert (target / EXPLOIT_PATH).is_file()

    # Remove what the first dispatch produced: a no-op puts nothing back.
    (target / EXPLOIT_PATH).unlink()
    (run / "security-fix.json").unlink()
    (run / "exploit-tests").unlink()

    execute._materialize_authored_independent_check(str(run))

    assert not (target / EXPLOIT_PATH).exists(), (
        "the second dispatch re-materialised the exploit test")
    assert not (run / "security-fix.json").exists()
    assert not (run / "exploit-tests").exists()
    assert (run / SECURITY_SOURCE).read_text(
        encoding="utf-8").strip() == "authored"


def test_a_refused_security_section_prints_one_line(authored_env, capsys):
    """Contract 2: a SecurityKickoffError refusal prints one line and the run
    continues without a source file."""
    run = authored_env.run
    _write_authored(run, SECURITY_SECTION.format(path="../escape.py"))

    execute._materialize_authored_independent_check(str(run))

    lines = capsys.readouterr().out.splitlines()
    matching = [line for line in lines
                if line.startswith("[security-kickoff] authored section refused:")]
    assert matching, "no refusal line was printed: %r" % (lines,)
    assert matching[0].split("refused:", 1)[1].strip()
    assert not (authored_env.tmp / "escape.py").exists()
    assert not (run / SECURITY_SOURCE).exists()


def test_the_kickoff_path_records_kickoff_as_the_source(
        authored_env, monkeypatch):
    """Contract 2: the kickoff path writes ``kickoff`` to
    ``security-fix-source`` — the counterpart of the authored write."""
    target = authored_env.tmp / "git-target"
    target.mkdir()
    subprocess.run(["git", "init", "-q", str(target)], check=True)
    subprocess.run(
        ["git", "-C", str(target), "-c", "user.email=t@example.invalid",
         "-c", "user.name=T", "commit", "-q", "--allow-empty", "-m", "init"],
        check=True)

    run = authored_env.tmp / "kickoff-run"
    run.mkdir()
    (run / "run_profile.json").write_text(json.dumps({
        "roots": {"target": str(target), "run_dir": str(run),
                  "home": str(authored_env.home), "engine": str(authored_env.root)},
    }), encoding="utf-8")
    monkeypatch.setenv("MINI_ORK_KICKOFF", HUMAN_KICKOFF)

    execute._capture_pre_impl_baseline(str(run))

    assert (target / HUMAN_EXPLOIT_PATH).is_file(), (
        "the kickoff's own exploit test was not materialised")
    assert (run / SECURITY_SOURCE).read_text(
        encoding="utf-8").strip() == "kickoff"

"""``gen_profile`` stores the kickoff's explicit ``## Verification commands``
section verbatim, and the framework-edit verifier runs every command it finds
without truncation.

Three concrete defects were observed in the wild (run-1791853722-board-k3):

1. ``command_hints()`` regex-scanned the WHOLE kickoff for prose mentions of
   the test runner and produced ``pytest -q …`` in slot 1.
2. ``commands[:3]`` then pushed the kickoff's real ``ruff check …`` past the
   cap.
3. ``_epic_verification_commands`` in
   ``recipes/framework-edit/verifiers/test.py`` added its own silent ``[:4]``
   cap on top.

These tests drive the integration surface the way ``test_verifier_test_env.py``
does: real ``gen_profile`` + the framework-edit verifier's
``_epic_verification_commands`` loaded with a stubbed ``subprocess.run``.
"""
from __future__ import annotations

import importlib.util
import json
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

REPO_ROOT = Path(__file__).resolve().parents[2]
FW_VERIFIER_DIR = REPO_ROOT / "recipes" / "framework-edit" / "verifiers"

sys.path.insert(0, str(REPO_ROOT))
from mini_ork.cli import main as cli


# ── 1. gen_profile stores the explicit section verbatim ──────────────────────


def _kickoff(tmp_path: Path, text: str) -> Path:
    kickoff = tmp_path / "kickoff.md"
    kickoff.write_text(text, encoding="utf-8")
    return kickoff


def _agents(tmp_path: Path) -> Path:
    agents = tmp_path / "agents.yaml"
    agents.write_text("lanes:\n  implementer: codex\n", encoding="utf-8")
    return agents


def _drive_gen_profile(tmp_path: Path, kickoff_text: str) -> dict:
    """Drive the real ``gen_profile`` against a tmp workspace."""
    return cli.gen_profile(
        _kickoff(tmp_path, kickoff_text),
        tmp_path,
        "code-fix",
        "code_fix",
        tmp_path / "run_profile.json",
        _agents(tmp_path),
    )


def test_explicit_section_exact_order_no_prose_leak(tmp_path):
    """Prose that names the test runner must not become a ``verification_command``
    entry. The three explicit bullets reach the profile in order, backticks
    stripped, with no cap. One of them is ``ruff check x.py`` — exactly the
    kind of command the regex scan never knew about."""
    data = _drive_gen_profile(
        tmp_path,
        """# Ship it

## Goal

Remove the unused import of the test runner so the suite below runs cleanly.

## Verification commands
- `pytest tests/unit/test_widget.py`
- `python3.11 -m pytest -q tests/unit/test_widget.py`
- `ruff check x.py`
""",
    )

    assert data["verification_command"] == [
        "pytest tests/unit/test_widget.py",
        "python3.11 -m pytest -q tests/unit/test_widget.py",
        "ruff check x.py",
    ]


def test_five_commands_no_cap(tmp_path):
    """An explicit section with five commands keeps all five in the profile."""
    data = _drive_gen_profile(
        tmp_path,
        """# Do the thing

## Verification commands
- `make c1`
- `make c2`
- `make c3`
- `make c4`
- `make c5`
""",
    )

    assert data["verification_command"] == [
        "make c1", "make c2", "make c3", "make c4", "make c5"]


def test_prose_is_a_hint_never_a_command_when_no_section(tmp_path):
    """A kickoff with no explicit section executes NOTHING it merely mentions
    (RB-09: vg-3 ran `python -m pytest files into`, harvested from prose). The
    regex scan still surfaces the runners the prose names, but only as
    ``verification_hints``, which no verifier executes."""
    data = _drive_gen_profile(
        tmp_path,
        """# No header at all

Run pytest tests/unit/test_widget.py and ruff check mini_ork/cli/main.py when done.
""",
    )

    assert data["verification_command"] == [], (
        "prose must never become an executed verification command")
    joined = " ".join(data["verification_hints"])
    assert "pytest" in joined
    assert "ruff" in joined


def test_explicit_section_dedups_repeated_bullets(tmp_path):
    """Duplicates in the explicit section collapse to a single entry — but the
    first occurrence wins. Surrounding backticks are stripped on each."""
    data = _drive_gen_profile(
        tmp_path,
        """# Repeat

## Verification commands
- `pytest tests/unit/test_widget.py`
- `pytest tests/unit/test_widget.py`
- pytest tests/unit/test_widget.py
""",
    )

    assert data["verification_command"] == ["pytest tests/unit/test_widget.py"]


def test_fenced_block_with_continuations_is_the_explicit_section(tmp_path):
    """A fenced shell block in the section is read command by command, with
    ``\\`` continuations joined. Prose elsewhere naming ``python3.11 -m pytest``
    must not leak in. Before the fix the section looked empty (bullets only),
    the whole-kickoff regex took over, and the verifier ran a bare ``pytest``
    over the full suite until its 300 s timeout (cloud-providers A1/A2)."""
    data = _drive_gen_profile(
        tmp_path,
        """# Epic

## Run rules

- Run tests with `python3.11 -m pytest`.

## Verification command

```bash
python3.11 -m pytest -q tests/unit/test_a.py \\
  tests/unit/test_b.py
ruff check mini_ork/runtime
```

## Acceptance

- it works
""",
    )
    assert data["verification_command"] == [
        "python3.11 -m pytest -q tests/unit/test_a.py tests/unit/test_b.py",
        "ruff check mini_ork/runtime",
    ]


def test_fence_comments_prompts_and_bullets_in_document_order(tmp_path):
    """A ``## comment`` inside the fence is a shell comment, not a heading that
    ends the section; a ``$ `` prompt is dropped; bullets outside the fence keep
    their place in document order."""
    data = _drive_gen_profile(
        tmp_path,
        """# Epic

## Verification commands

- `make lint`

```sh
## unit layer first
$ pytest -q tests/unit/test_a.py

# then the CLI read
MINI_ORK_ROOT=$PWD python3.11 -m mini_ork.cli.main sandbox-gc --dry-run
```

- `ruff check x.py`
""",
    )
    assert data["verification_command"] == [
        "make lint",
        "pytest -q tests/unit/test_a.py",
        "MINI_ORK_ROOT=$PWD python3.11 -m mini_ork.cli.main sandbox-gc --dry-run",
        "ruff check x.py",
    ]


def test_numbered_items_are_commands(tmp_path):
    """A verification section written as a numbered list is extracted exactly
    like a bulleted one: captured text, in document order, both ``1.`` and
    ``2)`` markers accepted (VF-K8)."""
    data = _drive_gen_profile(
        tmp_path,
        """# Numbered verification

## Verification commands

1. `a`
2) `b`
- `c`
""",
    )

    assert data["verification_command"] == ["a", "b", "c"]


def test_numbered_items_outside_verification_section_are_not_commands(tmp_path):
    """Numbered items under ``## Done when`` are acceptance prose, never
    commands: the numbered-item acceptance is local to ``_section_commands``,
    so it must not leak into other sections or the whole document (VF-K8)."""
    data = _drive_gen_profile(
        tmp_path,
        """# Numbered elsewhere

## Done when

1. `make test` passes.
2) `ruff check x.py` passes.

## Verification commands

- `echo ok`
""",
    )

    assert data["verification_command"] == ["echo ok"]


# ── 2. The verifier drops its own silent cap ────────────────────────────────
#
# ``tests/unit/test_verifier_test_env.py`` already loads the framework-edit
# verifier with a stubbed ``subprocess.run`` and a tmp worktree; this harness
# is the canonical pattern, reused here to drive ``_epic_verification_commands``
# against a profile that carries five commands.


def _load_fwedit_verifier(monkeypatch, tmp_path):
    """Import the framework-edit verifier with the same stubbing shape
    ``test_verifier_test_env.py`` uses, so we can drive
    ``_epic_verification_commands`` without spinning up a real git worktree."""
    run_dir = tmp_path / "run"
    run_dir.mkdir()
    work_parent = run_dir / "verifier-test-work"
    worktree = work_parent / "repo"
    worktree.mkdir(parents=True)

    monkeypatch.setenv("MINI_ORK_RUN_DIR", str(run_dir))
    monkeypatch.setenv("MINI_ORK_ROOT", str(tmp_path))
    monkeypatch.setenv("PATH", "/usr/bin")

    sys.path.insert(0, str(FW_VERIFIER_DIR))

    captured: list[dict] = []

    def fake_run(argv, **_kwargs):
        captured.append({"argv": argv})
        if isinstance(argv, list) and "rev-parse" in argv:
            return SimpleNamespace(
                returncode=0,
                stdout=str(worktree.resolve()).encode() + b"\n",
            )
        return SimpleNamespace(returncode=0, stdout=b"", stderr=b"")

    monkeypatch.setattr(subprocess, "run", fake_run)

    spec = importlib.util.spec_from_file_location(
        "_fwedit_test_verifier", FW_VERIFIER_DIR / "test.py"
    )
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    try:
        spec.loader.exec_module(mod)
    except SystemExit:
        pass
    return mod


def _profile(mod, tmp_path, payload: dict) -> None:
    (tmp_path / "run" / "run_profile.json").write_text(json.dumps(payload))


def test_verifier_returns_every_command_when_profile_carries_five(monkeypatch, tmp_path):
    """The verifier's own silent ``[:4]`` cap is removed, so a profile with
    five commands surfaces all five — driven the way
    ``tests/unit/test_verifier_test_env.py`` loads the verifier."""
    mod = _load_fwedit_verifier(monkeypatch, tmp_path)
    cmds = [f"cmd-{i}" for i in range(5)]
    _profile(mod, tmp_path, {"verification_command": cmds})

    assert mod._epic_verification_commands() == cmds


def test_verifier_keeps_dedupe_for_small_lists(monkeypatch, tmp_path):
    """Removing the cap must not change behaviour for profiles with four or
    fewer commands — dedup and ordering stay identical."""
    mod = _load_fwedit_verifier(monkeypatch, tmp_path)
    _profile(mod, tmp_path, {
        "verification_command": ["a", "b", "a", "c", "b"]})

    assert mod._epic_verification_commands() == ["a", "b", "c"]


def test_verifier_drops_surrounding_backticks(monkeypatch, tmp_path):
    """The verifier's backtick-strip + dedup path stays a single-shot for the
    non-truncated case."""
    mod = _load_fwedit_verifier(monkeypatch, tmp_path)
    _profile(mod, tmp_path, {
        "verification_command": ["`make test`", "`make test`", "make lint"]})

    assert mod._epic_verification_commands() == ["make test", "make lint"]


# ── helpers ────────────────────────────────────────────────────────────────
#
# Each gen_profile test takes pytest's ``tmp_path`` fixture directly. The four
# gen_profile tests live at the top of the file so the explicit-section story is
# easy to read end-to-end.
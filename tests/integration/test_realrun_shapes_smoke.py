"""VF-K23 smoke: the three integration bugs a real code-fix run exposed.

Every fixture is built from the shapes that real run produced, not an idealised
one:

1. the publisher signs an envelope on a run dir that has NO verdict file yet,
   because it attests with the level report it just gated on;
2. ``recheck`` reads a real ``verifier_test.json`` whose verdict is one JSON
   object line after ``[test] …`` log lines;
3. facts-only reviewer inputs keep the engine-written ``touched_files`` (and
   ``worktree_path``) while redacting only the narrative pointer.

No model, no provider, no network. Case 1 skips without ``cryptography``.
"""
from __future__ import annotations

import json
import subprocess
from pathlib import Path

import pytest

import mini_ork.cli.publisher as publisher
from mini_ork.certify import attestation
from mini_ork.review import narrative
from mini_ork.verify import recheck

ENVELOPE_NAME = "verdict.intoto.jsonl"
ERROR_NAME = "attest-error.json"
PATCH_TEXT = (
    "diff --git a/mod.py b/mod.py\n"
    "--- a/mod.py\n"
    "+++ b/mod.py\n"
    "@@ -1,2 +1,2 @@\n"
    " context\n"
    "-old\n"
    "+new\n"
)


# ── harness ────────────────────────────────────────────────────────────────


def _w(path, text):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def _wj(path, obj):
    _w(path, json.dumps(obj))


def _pin_gates(monkeypatch, tmp_path):
    home = tmp_path / "attest-home"
    home.mkdir(exist_ok=True)
    monkeypatch.setenv("MINI_ORK_HOME", str(home))
    for key in ("MO_ATTEST", "MO_ATTEST_SIGNER", "MO_ATTEST_KEY_NAME",
                "MO_LEVEL_VECTOR", "MO_TARGET_CWD", "MINI_ORK_RECIPE_ROOT"):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv("MO_PROBE_VALIDITY", "0")
    monkeypatch.setenv("MO_EVIDENCE_LEDGER", "0")
    monkeypatch.setenv("MO_KICKOFF_GUARD", "off")
    monkeypatch.setenv("MO_ORACLE_GATES_AUTO", "0")
    return home


def _git(repo, *args):
    return subprocess.run(["git", "-C", str(repo), *args],
                          check=True, capture_output=True, text=True)


# ── case 1: publisher attests without a verdict file ───────────────────────


def test_publisher_attests_real_publish_path_without_a_verdict_file(
        tmp_path, monkeypatch):
    pytest.importorskip("cryptography")
    home = _pin_gates(monkeypatch, tmp_path)
    monkeypatch.setenv("MO_LEVEL_VECTOR", "1")

    run_dir = tmp_path / "run"
    run_dir.mkdir()
    _w(run_dir / "framework-edit.diff", PATCH_TEXT)
    _wj(run_dir / "verifier_test.json", {"pass": True, "status": "done"})
    assert not (run_dir / "verdict.json").is_file()
    assert not (run_dir / "run-verdict.json").is_file()

    rc, finish = publisher.publisher_node(
        root=str(tmp_path), run_dir=str(run_dir), db=None, run_id=None,
        recipe="smoke-no-contract", task_class="generic")

    assert (rc, finish) == (0, "done")
    assert not (run_dir / ERROR_NAME).is_file()
    envelope = run_dir / ENVELOPE_NAME
    assert envelope.is_file()
    pubkey = (home / "keys" / "certify-ed25519.pub").read_text(
        encoding="utf-8").strip()
    lines = [line for line in envelope.read_text(encoding="utf-8").splitlines()
             if line.strip()]
    assert lines
    for line in lines:
        ok, reason = attestation.verify_envelope(
            json.loads(line), pubkey, run_dir=str(run_dir))
        assert ok, reason


# ── case 2: recheck reads a real verifier_test.json ────────────────────────


def _scratch_run(tmp_path):
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-q")
    _git(repo, "config", "user.email", "smoke@example.com")
    _git(repo, "config", "user.name", "Smoke Test")
    _w(repo / "a.txt", "one\n")
    _git(repo, "add", "a.txt")
    _git(repo, "commit", "-q", "-m", "base")
    base = _git(repo, "rev-parse", "HEAD").stdout.strip()

    _w(repo / "a.txt", "one\ntwo\n")
    patch = _git(repo, "diff").stdout
    _git(repo, "checkout", "--", "a.txt")
    assert patch.strip()

    run_dir = tmp_path / "run"
    run_dir.mkdir()
    _wj(run_dir / "run_profile.json", {"verification_command": ["true"]})
    _w(run_dir / "pre-implementer-ref", base + "\n")
    _w(run_dir / "framework-edit.diff", patch)
    return run_dir, repo


def test_recheck_reads_real_verifier_test_with_leading_log_lines(tmp_path):
    run_dir, repo = _scratch_run(tmp_path)
    _w(run_dir / "verifier_test.json",
       "[test] cmd: python3 -m pytest -q tests/unit/test_mod.py\n"
       "[test] rc=0 in 3.2s\n"
       + json.dumps({"pass": True, "status": "done"}) + "\n")

    report = recheck.recheck(str(run_dir), str(repo))

    assert report["status"] == recheck.REPRODUCED, report["reason"]
    assert report["original"] == {"pass": True, "status": "done"}


# ── case 3: facts mode keeps touched_files ─────────────────────────────────


def test_facts_mode_keeps_touched_files_from_real_summary(tmp_path):
    # The engine-normalised implementer-summary.json a real run writes.
    summary = {
        "status": "implemented",
        "worktree_path": "/worktrees/wt-run-x",
        "files_changed": ["mini_ork/review/narrative.py"],
        "implementation_log": "/runs/run-x/sessions/impl/narrative.md",
        "touched_files": ["mini_ork/review/narrative.py",
                          "tests/unit/test_review_narrative.py"],
        "ready_for_tier1": True,
    }
    path = tmp_path / "implementer-summary.json"
    _wj(path, summary)

    rendered = json.loads(narrative.render_summary(str(path), "facts"))

    assert rendered["touched_files"] == summary["touched_files"]
    assert rendered["worktree_path"] == summary["worktree_path"]
    assert rendered["_redacted"] == ["implementation_log"]

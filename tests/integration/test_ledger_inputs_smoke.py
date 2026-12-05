"""Smoke (real git, real files, no model): ledger rows bind the inputs.

A committed ``uv.lock`` produces a row the gate accepts. Changing the lockfile
and refreshing the row's tree keeps the working-tree hash matching while the
inputs digest goes stale — the row is then void and the gate reports
``inputs_changed``.
"""
from __future__ import annotations

import subprocess

from mini_ork.verify import evidence_ledger as el


def _git(repo, *args: str) -> None:
    subprocess.run(["git", "-C", str(repo), *args], check=True,
                   capture_output=True, text=True)


def _init_repo(path):
    path.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "init", "-q", "-b", "main", str(path)], check=True)
    _git(path, "config", "user.email", "smoke@example.invalid")
    _git(path, "config", "user.name", "smoke")
    return path


def test_ledger_inputs_smoke(tmp_path, monkeypatch):
    monkeypatch.setenv("MO_EVIDENCE_LEDGER", "1")
    monkeypatch.delenv("MO_SANDBOX_IMAGE", raising=False)
    monkeypatch.delenv("MO_SANDBOX_BACKEND", raising=False)

    repo = _init_repo(tmp_path / "repo")
    (repo / "uv.lock").write_text("lock-body-v1\n", encoding="utf-8")
    (repo / "app.py").write_text("print('v1')\n", encoding="utf-8")
    _git(repo, "add", "uv.lock", "app.py")
    _git(repo, "commit", "-q", "-m", "v1")

    run_dir = tmp_path / "run"
    run_dir.mkdir()

    tree = el.tree_hash(str(repo))
    inputs = el.input_digests(str(repo))
    assert tree is not None
    row = el.append_row(str(run_dir), ac_id="ac-1", probe="verifiers/spec.py",
                        verdict="pass", log="log-line", tree=tree, inputs=inputs)
    assert row is not None
    assert row["inputs_digest"] == el.inputs_digest(inputs)

    ok, reason, report = el.publish_gate(run_dir=str(run_dir), target_repo=str(repo))
    assert ok is True, report
    assert reason == ""
    assert report["rows_valid"] == 1

    # The lockfile changes and is committed: the tree moves. Refresh the row's
    # tree to the new one but keep the old inputs digest — the row then fails
    # on the inputs alone, not on the tree.
    (repo / "uv.lock").write_text("lock-body-v2-different\n", encoding="utf-8")
    _git(repo, "add", "uv.lock")
    _git(repo, "commit", "-q", "-m", "v2")
    new_tree = el.tree_hash(str(repo))
    assert new_tree is not None and new_tree != tree
    el.append_row(str(run_dir), ac_id="ac-1", probe="verifiers/spec.py",
                  verdict="pass", log="log-line", tree=new_tree, inputs=inputs)

    ok, reason, report = el.publish_gate(run_dir=str(run_dir), target_repo=str(repo))
    assert ok is False, report
    assert report["rows_valid"] == 0, report
    assert el.INPUTS_CHANGED in report["reasons"], report
    assert " ".join(report["reasons"] + [reason]).strip()

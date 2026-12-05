"""Evidence-ledger inputs binding (VF-K12a).

A row's validity rests on its working-tree hash *and* on the toolchain,
lockfile set and sandbox it was produced under. These tests pin the module API:
:func:`input_digests`, :func:`inputs_digest`, ``append_row(inputs=...)``,
``valid_rows(..., inputs_digest=...)`` and the gate's ``inputs_changed`` reason.
"""
from __future__ import annotations

import hashlib
import json
import platform
import subprocess

from mini_ork.verify import evidence_ledger as el

TREE = "t" * 40


def _git_repo(path):
    path.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "init", "-q", "-b", "main", str(path)], check=True)
    subprocess.run(["git", "-C", str(path), "config", "user.email", "t@example.invalid"],
                   check=True)
    subprocess.run(["git", "-C", str(path), "config", "user.name", "t"], check=True)
    return path


def _sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def test_input_digests_lists_lockfiles_and_python(tmp_path, monkeypatch):
    monkeypatch.delenv("MO_SANDBOX_IMAGE", raising=False)
    monkeypatch.delenv("MO_SANDBOX_BACKEND", raising=False)
    repo = _git_repo(tmp_path / "repo")
    (repo / "uv.lock").write_text("uv-lock-body\n", encoding="utf-8")
    (repo / "Cargo.lock").write_text("cargo-lock-body\n", encoding="utf-8")
    # A lockfile outside LOCKFILE_NAMES and one in a subdirectory are not bound.
    (repo / "composer.lock").write_text("no\n", encoding="utf-8")
    sub = repo / "sub"
    sub.mkdir()
    (sub / "pnpm-lock.yaml").write_text("nested\n", encoding="utf-8")

    digests = el.input_digests(str(repo), environ={})

    assert set(digests) == {"python", "lockfiles", "sandbox_image", "sandbox_backend"}
    assert digests["lockfiles"] == {
        "uv.lock": _sha256_text("uv-lock-body\n"),
        "Cargo.lock": _sha256_text("cargo-lock-body\n"),
    }
    assert digests["python"] == platform.python_version()
    assert digests["sandbox_image"] is None
    assert digests["sandbox_backend"] is None
    # A missing repo is an empty lockfile map, never a crash.
    assert el.input_digests(str(tmp_path / "missing"), environ={})["lockfiles"] == {}


def test_input_digest_is_stable_under_key_order():
    inputs = {"python": "3.12.0",
              "lockfiles": {"uv.lock": "h1", "Cargo.lock": "h2"},
              "sandbox_image": "img:9", "sandbox_backend": None}
    reordered = {"sandbox_backend": None, "sandbox_image": "img:9",
                 "lockfiles": {"Cargo.lock": "h2", "uv.lock": "h1"},
                 "python": "3.12.0"}
    expected = hashlib.sha256(
        json.dumps(inputs, sort_keys=True, separators=(",", ":")).encode("utf-8")
    ).hexdigest()

    assert el.inputs_digest(inputs) == expected
    assert el.inputs_digest(reordered) == expected
    assert el.inputs_digest(dict(inputs, python="3.11.9")) != expected


def test_append_row_without_inputs_is_legacy_shaped(tmp_path):
    run_dir = tmp_path / "run"
    run_dir.mkdir()
    row = el.append_row(str(run_dir), ac_id="ac-1", probe="p", verdict="pass",
                        log="log-line", tree=TREE)
    assert row is not None
    assert set(row) == {"ts", "row_id", "ac_id", "probe", "verdict", "tree", "log"}
    assert set(el.load_rows(str(run_dir))[0]) == set(row)


def test_append_row_with_inputs_records_digest(tmp_path):
    run_dir = tmp_path / "run"
    run_dir.mkdir()
    inputs = {"python": "3.12.0", "lockfiles": {"uv.lock": "h1"},
              "sandbox_image": None, "sandbox_backend": None}
    row = el.append_row(str(run_dir), ac_id="ac-1", probe="p", verdict="pass",
                        log="log-line", tree=TREE, inputs=inputs)
    assert row is not None
    assert row["inputs"] == inputs
    assert row["inputs_digest"] == el.inputs_digest(inputs)
    persisted = el.load_rows(str(run_dir))[0]
    assert persisted["inputs"] == inputs
    assert persisted["inputs_digest"] == el.inputs_digest(inputs)


def test_valid_rows_voids_on_inputs_mismatch():
    current = "d" * 64
    matching = {"tree": TREE, "verdict": "pass", "inputs_digest": current}
    mismatched = {"tree": TREE, "verdict": "pass", "inputs_digest": "e" * 64}
    other_tree = {"tree": "f" * 40, "verdict": "pass", "inputs_digest": current}

    assert el.valid_rows([matching, mismatched, other_tree], TREE,
                         inputs_digest=current) == [matching]
    # No digest argument: the tree is the only binding, exactly as before.
    assert el.valid_rows([matching, mismatched, other_tree], TREE) == [matching, mismatched]


def test_valid_rows_keeps_legacy_rows():
    legacy = {"tree": TREE, "verdict": "pass"}  # no inputs_digest key at all
    assert el.valid_rows([legacy], TREE, inputs_digest="d" * 64) == [legacy]


def test_publish_gate_reports_inputs_changed(tmp_path, monkeypatch):
    monkeypatch.delenv("MO_SANDBOX_IMAGE", raising=False)
    monkeypatch.delenv("MO_SANDBOX_BACKEND", raising=False)
    monkeypatch.setenv("MO_EVIDENCE_LEDGER", "1")
    repo = _git_repo(tmp_path / "repo")
    (repo / "uv.lock").write_text("lock-body-v1\n", encoding="utf-8")
    run_dir = tmp_path / "run"
    run_dir.mkdir()
    stale_inputs = el.input_digests(str(repo), environ={})

    # The lockfile changes but the row's tree is refreshed to the new tree: the
    # only difference is the inputs, so the row is void for that reason alone.
    (repo / "uv.lock").write_text("lock-body-v2-different\n", encoding="utf-8")
    new_tree = el.tree_hash(str(repo))
    el.append_row(str(run_dir), ac_id="ac-1", probe="p", verdict="pass",
                  log="log-line", tree=new_tree, inputs=stale_inputs)

    ok, reason, report = el.publish_gate(run_dir=str(run_dir), target_repo=str(repo))

    assert ok is False, report
    assert report["rows_valid"] == 0
    assert el.INPUTS_CHANGED in report["reasons"], report
    assert "inputs_changed" in " ".join(report["reasons"] + [reason])

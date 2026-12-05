"""VF-K10a smoke: a real withheld run dir yields a verifiable attestation.

Drives ``publisher_node`` on a realistic ``tmp_path`` run dir whose level
vector abstains (``target`` UNVERIFIED), with ``MINI_ORK_HOME`` in ``tmp_path``
and a real git target repo, then checks the emitted envelope with the
attestation module's own verify CLI. Nothing in this test touches operator
state: no real home keys, no DB, no network.
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

import mini_ork
import mini_ork.cli.publisher as publisher

ENVELOPE_NAME = "verdict.intoto.jsonl"
ERROR_NAME = "attest-error.json"
WITHHOLD_RC = (0, "levels_unverified")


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


def _git_target(path):
    """A real, committed git repo under tmp_path for the run to bind to."""
    path = Path(path)
    path.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "init", "-q", str(path)],
                   check=True, capture_output=True)
    subprocess.run(["git", "-C", str(path), "config", "user.email",
                    "spec@example.invalid"], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(path), "config", "user.name", "spec"],
                   check=True, capture_output=True)
    _w(path / "README.md", "# target repo\n")
    subprocess.run(["git", "-C", str(path), "add", "-A"],
                   check=True, capture_output=True)
    subprocess.run(["git", "-C", str(path), "commit", "-q", "-m", "init"],
                   check=True, capture_output=True)
    return path


def _withheld_run(run_dir, target):
    """A realistic withheld run dir: level vector abstains (target UNVERIFIED),
    verdict + patch + pinned target recorded, as a framework-edit run ships."""
    run_dir = Path(run_dir)
    run_dir.mkdir(parents=True, exist_ok=True)
    _wj(run_dir / "implementer-summary.json",
        {"status": "implemented", "files_changed": ["mini_ork/thing.py"]})
    _wj(run_dir / "verifier_test.json",
        {"verifier": "test", "pass": True, "post_rc": 0,
         "replay_unverified": True})
    _wj(run_dir / "verdict.json", {
        "levels": {"applies": "PROVEN", "executes": "PROVEN",
                   "target": "UNVERIFIED", "preserve": "PROVEN",
                   "contract": "n/a"},
        "levels_required": ["applies", "executes", "target", "preserve"],
        "levels_reasons": {"target": "verifier_test.json: target not proven"},
        "levels_decision": "abstain",
    })
    _w(run_dir / "framework-edit.diff",
       "--- a/mini_ork/thing.py\n+++ b/mini_ork/thing.py\n@@ -1 +1 @@\n-x\n+y\n")
    _wj(run_dir / "run_profile.json",
        {"run_id": run_dir.name, "recipe": "code-fix",
         "roots": {"target": str(target)}})
    return run_dir


def _repo_root():
    """The repo root of the mini_ork under test (not the pytest cwd)."""
    return str(Path(mini_ork.__file__).resolve().parents[1])


# ── tests ──────────────────────────────────────────────────────────────────


def test_smoke_withheld_run_envelope_verifies(tmp_path, monkeypatch, capsys):
    pytest.importorskip("cryptography")
    home = _pin_gates(monkeypatch, tmp_path)
    target = _git_target(tmp_path / "target-repo")
    rd = _withheld_run(tmp_path / "run-smoke", target)
    assert publisher.publisher_node(
        str(tmp_path), str(rd), "", "", "code-fix", "code_fix") == WITHHOLD_RC
    out = capsys.readouterr().out
    # withheld exactly as before: same branch, same abstain record
    assert "[ABSTAIN] publisher: level vector not proven" in out
    marker = json.loads((rd / "publish-abstain.json").read_text(encoding="utf-8"))
    assert marker["reason"] == "levels_unverified"
    envelope = rd / ENVELOPE_NAME
    assert envelope.is_file()
    lines = [line for line
             in envelope.read_text(encoding="utf-8").splitlines()
             if line.strip()]
    assert len(lines) == 1  # a withheld run carries no VSA line
    pubkey = home / "keys" / "certify-ed25519.pub"
    assert pubkey.is_file()
    repo_root = _repo_root()
    proc = subprocess.run(
        [sys.executable, "-m", "mini_ork.certify.attestation", "verify",
         "--envelope", str(envelope), "--pubkey-file", str(pubkey),
         "--run-dir", str(rd)],
        capture_output=True, text=True, cwd=repo_root, timeout=180,
        env={**os.environ, "PYTHONPATH": repo_root})
    assert proc.returncode == 0, (proc.returncode, proc.stdout, proc.stderr)


def test_smoke_vault_signer_missing_secret(tmp_path, monkeypatch, capsys):
    _pin_gates(monkeypatch, tmp_path)
    monkeypatch.setenv("MO_ATTEST_SIGNER", "vault")
    target = _git_target(tmp_path / "target-repo")
    rd = _withheld_run(tmp_path / "run-vault", target)
    assert publisher.publisher_node(
        str(tmp_path), str(rd), "", "", "code-fix", "code_fix") == WITHHOLD_RC
    out = capsys.readouterr().out
    assert "[ABSTAIN] publisher: level vector not proven" in out
    marker = json.loads((rd / "publish-abstain.json").read_text(encoding="utf-8"))
    assert marker["reason"] == "levels_unverified"
    error = json.loads((rd / ERROR_NAME).read_text(encoding="utf-8"))
    assert "MO_ATTEST_SIGNING_KEY" in error["error"]  # names the missing secret
    assert error["decision"] == "withhold"
    assert error["signer"] == "vault"
    assert not (rd / ENVELOPE_NAME).is_file()
    assert "decision unchanged" in out

"""VF-K10a: the publisher attests every run it decides on.

``publisher_node`` signs a run's verdict after deciding to publish or withhold
it, via :func:`mini_ork.certify.attestation.attest_run`. Attestation must never
change the decision: a failure lands in ``attest-error.json`` and a warning.

The harness mirrors the existing publisher tests: ``tmp_path`` run dirs with
every gate knob pinned, no DB and no run id, so the drive is decided by the run
dir's evidence alone.
"""
from __future__ import annotations

import base64
import json
import os
import subprocess
from pathlib import Path

import pytest

import mini_ork.cli.publisher as publisher
from mini_ork.certify import attestation
from mini_ork.certify.attestation import verify_envelope

ENVELOPE_NAME = "verdict.intoto.jsonl"
ERROR_NAME = "attest-error.json"
WITHHOLD_RC = (0, "levels_unverified")
PUBLISH_RC = (0, "done")


# ── harness ────────────────────────────────────────────────────────────────


def _w(path, text):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def _wj(path, obj):
    _w(path, json.dumps(obj))


def _pin_gates(monkeypatch, tmp_path):
    """Pin every knob ``publisher_node`` reads; home under tmp_path."""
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


def _withhold_run(run_dir, *, verdict=False, patch=False, profile_target=None):
    """A run dir whose level vector abstains: ``target`` UNVERIFIED.

    ``code_fix`` requires applies/executes/target/preserve, so the unproven
    target withholds on the level-vector branch (not the early toolchain one).
    """
    run_dir = Path(run_dir)
    run_dir.mkdir(parents=True, exist_ok=True)
    _wj(run_dir / "implementer-summary.json",
        {"status": "implemented", "files_changed": ["mini_ork/thing.py"]})
    _wj(run_dir / "verifier_test.json",
        {"verifier": "test", "pass": True, "post_rc": 0,
         "replay_unverified": True})
    if verdict:
        _wj(run_dir / "verdict.json", {
            "levels": {"applies": "PROVEN", "executes": "PROVEN",
                       "target": "UNVERIFIED", "preserve": "PROVEN",
                       "contract": "n/a"},
            "levels_required": ["applies", "executes", "target", "preserve"],
            "levels_reasons": {"target": "verifier_test.json: target not proven"},
            "levels_decision": "abstain",
        })
    if patch:
        _w(run_dir / "framework-edit.diff",
           "--- a/mini_ork/thing.py\n+++ b/mini_ork/thing.py\n@@ -1 +1 @@\n-x\n+y\n")
    if profile_target:
        _wj(run_dir / "run_profile.json",
            {"roots": {"target": str(profile_target)}})
    return run_dir


def _publish_run(tmp_path, monkeypatch, name="attest-publish-run"):
    """A run dir that walks ``publisher_node`` to its final success return."""
    recipe_root = tmp_path / "attest-recipes"
    _w(recipe_root / "recipes" / "attestspec" / "artifact_contract.yaml",
       "source_artifact: synthesis.md\noutputs:\n  - published.txt\n")
    monkeypatch.setenv("MINI_ORK_RECIPE_ROOT", str(recipe_root))
    run_dir = tmp_path / name
    run_dir.mkdir(parents=True, exist_ok=True)
    _w(run_dir / "synthesis.md", "# synthesis\n")
    _w(run_dir / "published.txt", "delivered\n")
    _wj(run_dir / "verdict.json", {
        "levels": {"applies": "n/a", "executes": "n/a", "target": "n/a",
                   "preserve": "n/a", "contract": "n/a"},
        "levels_required": [],
        "levels_reasons": {},
        "levels_decision": "publish",
    })
    _w(run_dir / "framework-edit.diff",
       "--- a/mini_ork/thing.py\n+++ b/mini_ork/thing.py\n@@ -1 +1 @@\n-x\n+y\n")
    return run_dir


def _drive(run_dir, recipe="code-fix", task_class="code_fix", root=None,
           verdict_env=""):
    run_dir = Path(run_dir)
    return publisher.publisher_node(
        root or str(run_dir.parent), str(run_dir), "", "",
        recipe, task_class, "", verdict_env)


def _git(repo, *args):
    env = dict(os.environ,
               GIT_AUTHOR_NAME="test", GIT_AUTHOR_EMAIL="test@example.com",
               GIT_COMMITTER_NAME="test", GIT_COMMITTER_EMAIL="test@example.com")
    return subprocess.run(["git", "-C", str(repo), *args], check=True,
                          capture_output=True, text=True, env=env)


def _real_repo(tmp_path, name="attest-target"):
    """A real git target with one committed file, so the tree hash is real."""
    repo = tmp_path / name
    repo.mkdir()
    _git(repo, "init", "-q")
    _w(repo / "thing.py", "x\n")
    _git(repo, "add", "thing.py")
    _git(repo, "commit", "-q", "-m", "base")
    return repo


def _code_fix_run(tmp_path, monkeypatch, repo, *, contract=True,
                  name="run-code-fix"):
    """A code-fix-shaped run: no ``outputs:``, an implementer-emitted diff.

    ``contract=False`` omits ``artifact_contract.yaml`` entirely (the
    no-contract "finalized as published" path); otherwise the contract declares
    only ``source_artifact``, as ``recipes/code-fix/artifact_contract.yaml`` does.
    """
    recipe_root = tmp_path / "cf-recipes"
    recipe_dir = recipe_root / "recipes" / "codefixspec"
    if contract:
        _w(recipe_dir / "artifact_contract.yaml", "source_artifact: synthesis.md\n")
    else:
        recipe_dir.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("MINI_ORK_RECIPE_ROOT", str(recipe_root))
    monkeypatch.setenv("MO_TARGET_CWD", str(repo))
    run_dir = tmp_path / name
    run_dir.mkdir(parents=True, exist_ok=True)
    log = run_dir / "impl-implementer.log"
    _w(log, "implementer output\n"
            "--- a/thing.py\n+++ b/thing.py\n@@ -1 +1 @@\n-x\n+y\n")
    _wj(run_dir / "implementer-summary.json",
        {"status": "implemented", "files_changed": ["thing.py"],
         "implementation_log": str(log)})
    _wj(run_dir / "verdict.json", {
        "levels": {"applies": "n/a", "executes": "n/a", "target": "n/a",
                   "preserve": "n/a", "contract": "n/a"},
        "levels_required": [],
        "levels_reasons": {},
        "levels_decision": "publish",
    })
    return run_dir


def _verify_all(run_dir, home):
    pubkey = (Path(home) / "keys" / "certify-ed25519.pub").read_text(
        encoding="utf-8").strip()
    lines = _envelope_lines(run_dir)
    for line in lines:
        ok, reason = verify_envelope(json.loads(line), pubkey, run_dir=run_dir)
        assert ok, reason
    return lines


def _patch_attest(monkeypatch, fake):
    """Stub ``attest_run`` on the attestation module (the call resolves there)."""
    monkeypatch.setattr(attestation, "attest_run", fake)
    if hasattr(publisher, "attest_run"):
        monkeypatch.setattr(publisher, "attest_run", fake)


def _envelope_lines(run_dir):
    path = Path(run_dir) / ENVELOPE_NAME
    assert path.is_file(), f"no {ENVELOPE_NAME} in {run_dir}"
    return [line for line
            in path.read_text(encoding="utf-8").splitlines()
            if line.strip()]


# ── tests ──────────────────────────────────────────────────────────────────


def test_attest_constants_declared():
    assert publisher.ATTEST_ENV == "MO_ATTEST"
    assert publisher.ATTEST_ERROR_FILE == "attest-error.json"


def test_withheld_run_writes_one_line_envelope(tmp_path, monkeypatch, capsys):
    pytest.importorskip("cryptography")
    home = _pin_gates(monkeypatch, tmp_path)
    rd = _withhold_run(tmp_path / "run-wh", verdict=True, patch=True)
    assert _drive(rd) == WITHHOLD_RC
    out = capsys.readouterr().out
    assert "[ABSTAIN] publisher: level vector not proven" in out
    lines = _envelope_lines(rd)
    assert len(lines) == 1
    pubkey = (home / "keys" / "certify-ed25519.pub").read_text(
        encoding="utf-8").strip()
    ok, reason = verify_envelope(json.loads(lines[0]), pubkey, run_dir=rd)
    assert ok, reason
    assert not (rd / ERROR_NAME).is_file()
    assert "verdict attested" in out


def test_withheld_attest_failure_writes_error_file(tmp_path, monkeypatch, capsys):
    _pin_gates(monkeypatch, tmp_path)
    calls = []

    def boom(run_dir, home=None, target_repo=None, **kwargs):
        calls.append(os.fspath(run_dir))
        raise RuntimeError("boom from test")

    _patch_attest(monkeypatch, boom)
    rd = _withhold_run(tmp_path / "run-wh-err")
    assert _drive(rd) == WITHHOLD_RC  # nothing raised, return value unchanged
    assert calls == [str(rd)]
    error = json.loads((rd / ERROR_NAME).read_text(encoding="utf-8"))
    assert error["error"] == "RuntimeError: boom from test"
    assert error["decision"] == "withhold"
    assert error["signer"] == "local"
    combined = capsys.readouterr()
    assert "attestation failed (boom from test)" in combined.out + combined.err
    assert "decision unchanged" in combined.out + combined.err
    assert not (rd / ENVELOPE_NAME).is_file()


def test_publish_path_attests_decision_publish(tmp_path, monkeypatch, capsys):
    _pin_gates(monkeypatch, tmp_path)
    rd = _publish_run(tmp_path, monkeypatch)
    calls = []

    def boom(run_dir, home=None, target_repo=None, **kwargs):
        calls.append(os.fspath(run_dir))
        raise attestation.AttestationError("test-nope")

    _patch_attest(monkeypatch, boom)
    assert _drive(rd, recipe="attestspec", task_class="generic",
                  root=str(tmp_path)) == PUBLISH_RC
    assert calls == [str(rd)]
    assert (rd / "published.txt").is_file()  # the delivery really happened
    error = json.loads((rd / ERROR_NAME).read_text(encoding="utf-8"))
    assert error["error"] == "AttestationError: test-nope"
    assert error["decision"] == "publish"
    assert error["signer"] == "local"
    out = capsys.readouterr().out
    assert "1 artifact(s) published" in out
    assert "decision unchanged" in out


def test_publish_path_envelope_verifies(tmp_path, monkeypatch, capsys):
    pytest.importorskip("cryptography")
    home = _pin_gates(monkeypatch, tmp_path)
    rd = _publish_run(tmp_path, monkeypatch)
    assert _drive(rd, recipe="attestspec", task_class="generic",
                  root=str(tmp_path)) == PUBLISH_RC
    out = capsys.readouterr().out
    assert "1 artifact(s) published" in out
    lines = _envelope_lines(rd)
    assert len(lines) == 2  # the verdict Statement plus the publish-only VSA
    pubkey = (home / "keys" / "certify-ed25519.pub").read_text(
        encoding="utf-8").strip()
    for line in lines:
        ok, reason = verify_envelope(json.loads(line), pubkey, run_dir=rd)
        assert ok, reason
    assert "verdict attested" in out
    # attestation comes AFTER delivery: the attested tree is the shipped tree
    assert out.index("artifact(s) published") < out.index("verdict attested")


def test_attest_call_contract_and_ok_line(tmp_path, monkeypatch, capsys):
    home = _pin_gates(monkeypatch, tmp_path)
    calls = []

    def spy(run_dir, home=None, target_repo=None, **kwargs):
        calls.append({
            "run_dir": os.fspath(run_dir),
            "home": os.fspath(home) if home is not None else None,
            "target_repo": target_repo,
        })
        return Path(run_dir) / ENVELOPE_NAME

    _patch_attest(monkeypatch, spy)

    rd_a = _withhold_run(tmp_path / "run-tgt-a",
                         profile_target=tmp_path / "tgt-a")
    assert _drive(rd_a) == WITHHOLD_RC

    rd_b = _withhold_run(tmp_path / "run-tgt-b")
    monkeypatch.setenv("MO_TARGET_CWD", str(tmp_path / "tgt-a"))
    assert _drive(rd_b) == WITHHOLD_RC

    rd_c = _withhold_run(tmp_path / "run-tgt-c")
    monkeypatch.delenv("MO_TARGET_CWD", raising=False)
    assert _drive(rd_c) == WITHHOLD_RC

    # the home DEFAULT ".mini-ork" (cwd moved to tmp so the relative default
    # can never reach the operator's real home during this drive)
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("MINI_ORK_HOME", raising=False)
    rd_d = _withhold_run(tmp_path / "run-tgt-d")
    assert _drive(rd_d) == WITHHOLD_RC

    assert [c["target_repo"] for c in calls] == [
        str(tmp_path / "tgt-a"), str(tmp_path / "tgt-a"), None, None]
    assert calls[0]["run_dir"] == str(rd_a)
    assert calls[1]["run_dir"] == str(rd_b)
    assert calls[2]["run_dir"] == str(rd_c)
    assert calls[3]["run_dir"] == str(rd_d)
    assert [c["home"] for c in calls[:3]] == [str(home)] * 3
    assert calls[3]["home"] == ".mini-ork"
    out = capsys.readouterr().out
    assert "verdict attested →" in out
    assert str(rd_d / ENVELOPE_NAME) in out


def test_attest_noop_when_run_dir_unset(tmp_path, monkeypatch):
    _pin_gates(monkeypatch, tmp_path)
    calls = []

    def spy(run_dir, home=None, target_repo=None, **kwargs):
        calls.append(os.fspath(run_dir))
        return None

    _patch_attest(monkeypatch, spy)
    target = str(tmp_path / "tgt")
    publisher._attest("", target, "publish")
    publisher._attest(None, target, "publish")
    assert calls == []
    publisher._attest(str(tmp_path / "rd"), target, "withhold")
    assert calls == [str(tmp_path / "rd")]


@pytest.mark.parametrize("token", ["0", "off", "false", "no"])
def test_withheld_mo_attest_off_tokens(token, tmp_path, monkeypatch):
    _pin_gates(monkeypatch, tmp_path)
    monkeypatch.setenv("MO_ATTEST", token)
    rd = _withhold_run(tmp_path / "run-off", verdict=True, patch=True)
    assert _drive(rd) == WITHHOLD_RC
    assert not (rd / ENVELOPE_NAME).is_file()
    assert not (rd / ERROR_NAME).is_file()


def test_early_toolchain_abstention_not_attested(tmp_path, monkeypatch, capsys):
    _pin_gates(monkeypatch, tmp_path)
    rd = tmp_path / "run-tc"
    rd.mkdir(parents=True)
    _wj(rd / "verifier_probe.json", {"pass": False, "failure_kind": "toolchain"})
    _wj(rd / "verdict.json", {"levels_decision": "abstain"})
    _w(rd / "framework-edit.diff", "--- a/f\n+++ b/f\n@@ -1 +1 @@\n-x\n+y\n")
    assert _drive(rd) == WITHHOLD_RC
    marker = json.loads((rd / "publish-abstain.json").read_text(encoding="utf-8"))
    assert marker["reason"] == "verifier_abstained"
    out = capsys.readouterr().out
    assert "could not run its tool" in out
    assert not (rd / ENVELOPE_NAME).is_file()
    assert not (rd / ERROR_NAME).is_file()


def test_refute_path_not_attested(tmp_path, monkeypatch, capsys):
    _pin_gates(monkeypatch, tmp_path)
    rd = tmp_path / "run-rf"
    rd.mkdir(parents=True)
    _wj(rd / "implementer-summary.json", {"status": "no_changes"})
    _wj(rd / "verdict.json", {"levels_decision": "refute"})
    _w(rd / "framework-edit.diff", "--- a/f\n+++ b/f\n@@ -1 +1 @@\n-x\n+y\n")
    assert _drive(rd) == (1, "levels_refuted")
    out = capsys.readouterr().out
    assert "REFUTED" in out
    assert not (rd / ENVELOPE_NAME).is_file()
    assert not (rd / ERROR_NAME).is_file()


def test_code_fix_no_outputs_publish_commits_and_attests(tmp_path, monkeypatch, capsys):
    """The empty-outputs path (recipes/code-fix: no ``outputs:``) really commits
    the in-place edit, and that publish is attested after the commit."""
    pytest.importorskip("cryptography")
    home = _pin_gates(monkeypatch, tmp_path)
    repo = _real_repo(tmp_path)
    rd = _code_fix_run(tmp_path, monkeypatch, repo, contract=True)
    assert _drive(rd, recipe="codefixspec", task_class="generic",
                  root=str(tmp_path), verdict_env="approve") == PUBLISH_RC
    combined = capsys.readouterr()
    assert "committed 1 file(s)" in combined.out + combined.err
    assert "verdict attested" in combined.out
    # the commit landed on the real target tree the envelope binds
    assert _git(repo, "show", "HEAD:thing.py").stdout == "y\n"
    _verify_all(rd, home)
    assert not (rd / ERROR_NAME).is_file()


def test_no_contract_publish_attests(tmp_path, monkeypatch, capsys):
    """The no-contract "finalized as published" path is a publish too: it must
    leave a verifying envelope, not just a green rc."""
    pytest.importorskip("cryptography")
    home = _pin_gates(monkeypatch, tmp_path)
    repo = _real_repo(tmp_path)
    rd = _code_fix_run(tmp_path, monkeypatch, repo, contract=False)
    assert _drive(rd, recipe="codefixspec", task_class="generic",
                  root=str(tmp_path)) == PUBLISH_RC
    combined = capsys.readouterr()
    assert "no artifact_contract.yaml" in combined.out + combined.err
    assert "verdict attested" in combined.out
    _verify_all(rd, home)
    assert not (rd / ERROR_NAME).is_file()


def test_publish_on_level_gate_attests_without_a_verdict_file(tmp_path,
                                                              monkeypatch,
                                                              capsys):
    """VF-K23: the REAL publish path has no verdict file yet.

    The publisher attests before ``verdict.json`` / ``run-verdict.json`` is
    written, so the level report it gated on must be the signed verdict source.
    """
    pytest.importorskip("cryptography")
    from mini_ork.verify import levels as _levels

    home = _pin_gates(monkeypatch, tmp_path)
    monkeypatch.setenv("MO_LEVEL_VECTOR", "1")
    rd = tmp_path / "run-no-verdict"
    rd.mkdir()
    _w(rd / "framework-edit.diff",
       "--- a/mini_ork/thing.py\n+++ b/mini_ork/thing.py\n@@ -1 +1 @@\n-x\n+y\n")
    _wj(rd / "verifier_test.json", {"pass": True, "status": "done"})
    assert not (rd / "verdict.json").is_file()
    assert not (rd / "run-verdict.json").is_file()

    # The dict the level gate decides on, snapshotted before the publish.
    expected = _levels.level_report(str(rd), "generic")
    assert expected["levels_decision"] == "publish"

    assert _drive(rd, recipe="spec-no-contract", task_class="generic") == PUBLISH_RC

    assert not (rd / ERROR_NAME).is_file()
    lines = _envelope_lines(rd)
    assert len(lines) == 2  # the verdict Statement plus the publish-only VSA
    _verify_all(rd, home)

    record = json.loads(lines[0])
    predicate = json.loads(
        base64.b64decode(record["payload"]).decode("utf-8"))["predicate"]
    assert predicate["levels"] == expected["levels"]
    assert predicate["levels_required"] == expected["levels_required"]
    assert predicate["levels_decision"] == "publish"
    out = capsys.readouterr().out
    assert "verdict attested" in out


def test_no_db_attempt_lookup_writes_no_file(tmp_path, monkeypatch):
    """VF-K23: ``db=None`` must not materialise a file named ``None``.

    ``sqlite3.connect(str(None))`` creates a database file literally called
    ``None`` in the process cwd. The spec suite drives the publisher with
    ``db=None, run_id=None``; the verifier's own pytest run then deposited that
    file inside ``spec-tests/``, where the next run's tamper fence read it as a
    post-author edit and failed the gate.
    """
    cwd = tmp_path / "cwd"
    cwd.mkdir()
    monkeypatch.chdir(cwd)

    assert publisher._current_attempt_number(None, None) == 1
    assert list(cwd.iterdir()) == []

"""End-to-end smoke for the waiver register: real files, no model.

Every ``MINI_ORK_HOME`` is a ``tmp_path`` scratch directory and every CLI call is
a subprocess with that home exported, so the operator's real register is never
read or written.
"""
from __future__ import annotations

import os
import subprocess
import sys

import pytest

import mini_ork

REPO_ROOT = os.path.abspath(os.path.join(os.path.dirname(mini_ork.__file__), os.pardir))

FUTURE = "2099-01-01T00:00:00Z"
PAST = "2001-01-01T00:00:00Z"
REMEDIATION = "2027-06-01T00:00:00Z"

VECTOR = {
    "applies": "PROVEN",
    "executes": "PROVEN",
    "target": "UNVERIFIED",
    "preserve": "PROVEN",
    "contract": "n/a",
}
REQ4 = ["applies", "executes", "target", "preserve"]

ADD_TARGET = [
    "add", "--run", "run-x", "--level", "target", "--approver", "op-lead",
    "--rationale", "accepted gap for this run", "--expires", FUTURE,
    "--remediation-due", REMEDIATION,
]


def _env(home, **extra):
    env = dict(os.environ)
    env["MINI_ORK_HOME"] = str(home)
    for key in list(env):
        if key.startswith("MINI_ORK_") and key != "MINI_ORK_HOME":
            env.pop(key, None)
    env.pop("MO_WAIVER_REQUIRE_SIGNATURE", None)
    env["PYTHONPATH"] = os.pathsep.join(
        [REPO_ROOT, env.get("PYTHONPATH", "")]).rstrip(os.pathsep)
    env.update(extra)
    return env


def _cli(home, *args, env_extra=None):
    return subprocess.run(
        [sys.executable, "-m", "mini_ork.verify.waivers"] + list(args),
        cwd=str(home), env=_env(home, **(env_extra or {})),
        capture_output=True, text=True, timeout=180)


def _covers(home, vector=VECTOR, required=REQ4, environ=None):
    from mini_ork.verify import waivers
    covered, _covering, _rejected = waivers.covers_all(
        home, run_id="run-x", kickoff_sha256=None, vector=vector,
        required=required, environ=environ)
    return covered


def _ed25519_keypair():
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

    key = Ed25519PrivateKey.generate()
    priv = key.private_bytes(
        serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
        serialization.NoEncryption())
    pub = key.public_key().public_bytes(
        serialization.Encoding.PEM, serialization.PublicFormat.SubjectPublicKeyInfo)
    return priv, pub


def _write_approvers(home, name, pub_pem):
    config = home / "config"
    config.mkdir(parents=True, exist_ok=True)
    lines = [name + ": |"]
    lines += ["  " + line for line in pub_pem.decode("utf-8").splitlines()]
    (config / "waiver-approvers.yaml").write_text("\n".join(lines) + "\n",
                                                  encoding="utf-8")


# ── simple tier ─────────────────────────────────────────────────────────────


def test_cli_add_covers_then_revoke_stops_covering(tmp_path):
    proc = _cli(tmp_path, *ADD_TARGET)
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert _covers(tmp_path) is True

    from mini_ork.verify import waivers
    waiver_id = waivers.load_all(tmp_path)[0]["id"]

    proc = _cli(tmp_path, "revoke", waiver_id)
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert _covers(tmp_path) is False


def test_expired_waiver_is_refused_by_add(tmp_path):
    args = list(ADD_TARGET)
    args[args.index("--expires") + 1] = PAST
    proc = _cli(tmp_path, *args)
    assert proc.returncode == 2, proc.stdout + proc.stderr
    from mini_ork.verify import waivers
    assert waivers.load_all(tmp_path) == []


def test_refuted_level_is_rejected_with_a_why(tmp_path):
    args = add_args_for("preserve")
    proc = _cli(tmp_path, *args)
    assert proc.returncode == 0, proc.stdout + proc.stderr

    from mini_ork.verify import waivers
    vector = dict(VECTOR, preserve="REFUTED")
    covering, rejected = waivers.valid_for(
        tmp_path, run_id="run-x", kickoff_sha256=None, vector=vector,
        required=REQ4)
    assert covering == []
    assert len(rejected) == 1
    assert rejected[0]["level"] == "preserve"
    assert "not waivable" in rejected[0]["why"]
    assert _covers(tmp_path, vector=vector) is False


def add_args_for(level):
    args = list(ADD_TARGET)
    args[args.index("--level") + 1] = level
    return args


# ── secure tier ─────────────────────────────────────────────────────────────


def test_secure_tier_signed_covers_unsigned_does_not(tmp_path):
    pytest.importorskip("cryptography")
    priv_pem, pub_pem = _ed25519_keypair()

    signed_home = tmp_path / "signed"
    signed_home.mkdir()
    _write_approvers(signed_home, "ada", pub_pem)
    key_path = signed_home / "ada.pem"
    key_path.write_bytes(priv_pem)
    args = list(ADD_TARGET)
    args[args.index("--approver") + 1] = "ada"
    args += ["--sign-key", str(key_path)]
    proc = _cli(signed_home, *args)
    assert proc.returncode == 0, proc.stdout + proc.stderr

    secure = {"MO_WAIVER_REQUIRE_SIGNATURE": "1"}
    assert _covers(signed_home, environ=secure) is True
    assert _covers(signed_home) is True  # simple tier ignores the signature

    unsigned_home = tmp_path / "unsigned"
    unsigned_home.mkdir()
    _write_approvers(unsigned_home, "ada", pub_pem)
    args = list(ADD_TARGET)
    args[args.index("--approver") + 1] = "ada"
    proc = _cli(unsigned_home, *args)
    assert proc.returncode == 0, proc.stdout + proc.stderr

    from mini_ork.verify import waivers
    covered, _covering, rejected = waivers.covers_all(
        unsigned_home, run_id="run-x", kickoff_sha256=None, vector=VECTOR,
        required=REQ4, environ=secure)
    assert covered is False
    assert len(rejected) == 1
    assert "unsigned" in rejected[0]["why"]
    assert _covers(unsigned_home, environ=secure) is False

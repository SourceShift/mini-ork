"""Unit tests for the waiver register (``mini_ork.verify.waivers``).

Every test points the waiver home at ``tmp_path``; the operator's real register
is never read. Cryptography-dependent cases are skipped when the optional extra
is not installed, so the simple tier always runs.
"""
from __future__ import annotations

import base64
import json
import re

import pytest

from mini_ork.verify import waivers

NOW = "2026-12-05T00:00:00Z"
PAST_NOW = "2019-12-01T00:00:00Z"
FUTURE = "2030-01-01T00:00:00Z"
EXPIRED = "2020-01-01T00:00:00Z"
REMEDIATION = "2027-06-01T00:00:00Z"

VECTOR = {
    "applies": "PROVEN",
    "executes": "PROVEN",
    "target": "UNVERIFIED",
    "preserve": "PROVEN",
    "contract": "n/a",
}
REQ4 = ["applies", "executes", "target", "preserve"]
SECURE_ENV = {"MO_WAIVER_REQUIRE_SIGNATURE": "1"}


def _add(home, **overrides):
    params = {
        "scope": {"run_id": "run-1"},
        "level": "target",
        "approver": "op-lead",
        "rationale": "replay instrument disabled for this window",
        "expires_at": FUTURE,
        "remediation_due": REMEDIATION,
        "now": NOW,
    }
    params.update(overrides)
    return waivers.add(home, **params)


def _ids(records):
    return [record.get("id") for record in records]


def _ed25519_pems():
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
    cfg = home / "config"
    cfg.mkdir(parents=True, exist_ok=True)
    lines = [name + ": |"]
    lines += ["  " + line for line in pub_pem.decode("utf-8").splitlines()]
    (cfg / "waiver-approvers.yaml").write_text("\n".join(lines) + "\n", encoding="utf-8")


# ── add(): persistence and record shape ─────────────────────────────────────


def test_add_persists_atomically_under_home_waivers(tmp_path):
    record = _add(tmp_path)
    path = tmp_path / "waivers" / f"{record['id']}.json"
    assert path.is_file()
    assert json.loads(path.read_text(encoding="utf-8")) == record
    assert _add(tmp_path)["id"] != record["id"]


def test_add_record_shape(tmp_path):
    record = _add(tmp_path, owner="platform-team")
    assert record["schema"] == waivers.SCHEMA == "mini-ork.waiver/v1"
    assert re.fullmatch(r"[0-9a-f]{12}", record["id"])
    assert record["scope"] == {"run_id": "run-1"}
    assert record["level"] == "target"
    assert record["approver"] == "op-lead"
    assert record["rationale"]
    assert record["created_at"]
    assert record["expires_at"] == FUTURE
    assert record["remediation_due"] == REMEDIATION
    assert record["owner"] == "platform-team"
    assert record["revoked_at"] is None
    assert record["signature"] is None


# ── add(): refusals ─────────────────────────────────────────────────────────


@pytest.mark.parametrize("overrides", [
    {"approver": "   "},
    {"rationale": ""},
    {"rationale": "   "},
    {"level": "whole-run"},
    {"expires_at": NOW},
    {"expires_at": "2001-06-01T00:00:00Z"},
    {"remediation_due": None},
    {"remediation_due": ""},
    {"scope": {"run_id": "run-1", "kickoff_sha256": "ab" * 32}},
    {"scope": {}},
    {"scope": {"build_id": "b-7"}},
    {"scope": {"run_id": "  "}},
])
def test_add_refuses_incomplete_or_invalid(tmp_path, overrides):
    with pytest.raises(waivers.WaiverError):
        _add(tmp_path, **overrides)


# ── revoke / load_all ───────────────────────────────────────────────────────


def test_revoke_stamps_and_persists(tmp_path):
    record = _add(tmp_path)
    revoked = waivers.revoke(tmp_path, record["id"], now=NOW)
    assert revoked["revoked_at"]
    loaded = waivers.load_all(tmp_path)
    assert _ids(loaded) == [record["id"]]
    assert loaded[0]["revoked_at"]


def test_revoke_unknown_id_raises(tmp_path):
    with pytest.raises(waivers.WaiverError):
        waivers.revoke(tmp_path, "000000000000", now=NOW)


def test_load_all_skips_unreadable_and_counts_them(tmp_path):
    good = _add(tmp_path)
    directory = tmp_path / "waivers"
    (directory / "aaaaaaaaaaaa.json").write_text("not json {{{", encoding="utf-8")
    (directory / "bbbbbbbbbbbb.json").write_text("[1, 2, 3]", encoding="utf-8")
    records, skipped = waivers.load_all_counted(tmp_path)
    assert _ids(records) == [good["id"]]
    assert skipped == 2
    assert _ids(waivers.load_all(tmp_path)) == [good["id"]]


# ── valid_for(): per-rule ───────────────────────────────────────────────────


def test_valid_for_covering(tmp_path):
    record = _add(tmp_path)
    covering, rejected = waivers.valid_for(
        tmp_path, run_id="run-1", kickoff_sha256=None, vector=VECTOR,
        required=REQ4, now=NOW)
    assert _ids(covering) == [record["id"]]
    assert rejected == []


def test_valid_for_expired_rejected_with_why(tmp_path):
    record = _add(tmp_path, expires_at=EXPIRED, now=PAST_NOW)
    covering, rejected = waivers.valid_for(
        tmp_path, run_id="run-1", kickoff_sha256=None, vector=VECTOR,
        required=REQ4, now=NOW)
    assert covering == []
    assert _ids(rejected) == [record["id"]]
    assert "expired" in rejected[0]["why"]


def test_valid_for_revoked_rejected_with_why(tmp_path):
    record = _add(tmp_path)
    waivers.revoke(tmp_path, record["id"], now=NOW)
    covering, rejected = waivers.valid_for(
        tmp_path, run_id="run-1", kickoff_sha256=None, vector=VECTOR,
        required=REQ4, now=NOW)
    assert covering == []
    assert _ids(rejected) == [record["id"]]
    assert "revoked" in rejected[0]["why"]


def test_valid_for_wrong_scope_in_neither_list(tmp_path):
    _add(tmp_path)
    covering, rejected = waivers.valid_for(
        tmp_path, run_id="run-elsewhere", kickoff_sha256=None, vector=VECTOR,
        required=REQ4, now=NOW)
    assert covering == []
    assert rejected == []


def test_valid_for_level_not_required_rejected(tmp_path):
    record = _add(tmp_path, level="preserve")
    covering, rejected = waivers.valid_for(
        tmp_path, run_id="run-1", kickoff_sha256=None,
        vector=dict(VECTOR, preserve="UNVERIFIED"), required=["target"], now=NOW)
    assert covering == []
    assert _ids(rejected) == [record["id"]]
    assert "not required" in rejected[0]["why"]


def test_valid_for_refuted_level_never_waivable(tmp_path):
    record = _add(tmp_path, level="preserve")
    covering, rejected = waivers.valid_for(
        tmp_path, run_id="run-1", kickoff_sha256=None,
        vector=dict(VECTOR, preserve="REFUTED"),
        required=["target", "preserve"], now=NOW)
    assert covering == []
    assert _ids(rejected) == [record["id"]]
    assert "not waivable" in rejected[0]["why"]


def test_valid_for_na_level_never_waivable(tmp_path):
    record = _add(tmp_path, level="contract")
    covering, rejected = waivers.valid_for(
        tmp_path, run_id="run-1", kickoff_sha256=None,
        vector=dict(VECTOR, contract="n/a"),
        required=["target", "contract"], now=NOW)
    assert covering == []
    assert _ids(rejected) == [record["id"]]
    assert "not waivable" in rejected[0]["why"]


def test_valid_for_proven_level_needs_nothing(tmp_path):
    _add(tmp_path)
    covering, _rejected = waivers.valid_for(
        tmp_path, run_id="run-1", kickoff_sha256=None,
        vector=dict(VECTOR, target="PROVEN"), required=REQ4, now=NOW)
    assert covering == []


def test_valid_for_kickoff_sha_scope(tmp_path):
    sha = "ab" * 32
    record = _add(tmp_path, scope={"kickoff_sha256": sha})
    covering, rejected = waivers.valid_for(
        tmp_path, run_id="run-other", kickoff_sha256=sha, vector=VECTOR,
        required=REQ4, now=NOW)
    assert _ids(covering) == [record["id"]]
    assert rejected == []
    mismatch, _ = waivers.valid_for(
        tmp_path, run_id="run-other", kickoff_sha256="cd" * 32, vector=VECTOR,
        required=REQ4, now=NOW)
    assert mismatch == []


def test_timestamps_with_utc_offset_compare_correctly(tmp_path):
    good = _add(tmp_path, expires_at="2030-01-01T00:00:00+00:00")
    gone = _add(tmp_path, level="preserve",
                expires_at="2020-01-01T00:00:00+00:00", now=PAST_NOW)
    covering, rejected = waivers.valid_for(
        tmp_path, run_id="run-1", kickoff_sha256=None,
        vector=dict(VECTOR, preserve="UNVERIFIED"), required=REQ4, now=NOW)
    assert _ids(covering) == [good["id"]]
    assert _ids(rejected) == [gone["id"]]


# ── covers_all() ────────────────────────────────────────────────────────────


def test_covers_all_full_coverage_true(tmp_path):
    target = _add(tmp_path, level="target")
    preserve = _add(tmp_path, level="preserve")
    vector = dict(VECTOR, target="UNVERIFIED", preserve="UNVERIFIED")
    ok, covering, rejected = waivers.covers_all(
        tmp_path, run_id="run-1", kickoff_sha256=None, vector=vector,
        required=["target", "preserve"])
    assert ok is True
    assert sorted(_ids(covering)) == sorted([target["id"], preserve["id"]])
    assert rejected == []


def test_covers_all_partial_coverage_false(tmp_path):
    _add(tmp_path, level="target")
    vector = dict(VECTOR, target="UNVERIFIED", preserve="UNVERIFIED")
    ok, covering, rejected = waivers.covers_all(
        tmp_path, run_id="run-1", kickoff_sha256=None, vector=vector,
        required=["target", "preserve"])
    assert ok is False
    assert len(covering) == 1
    assert rejected == []


def test_covers_all_empty_required_is_not_covered(tmp_path):
    _add(tmp_path)
    ok, covering, _rejected = waivers.covers_all(
        tmp_path, run_id="run-1", kickoff_sha256=None,
        vector={"applies": "PROVEN", "executes": "PROVEN"}, required=[])
    assert ok is False
    assert covering == []


# ── secure tier ─────────────────────────────────────────────────────────────


def test_secure_valid_signature_covers(tmp_path):
    pytest.importorskip("cryptography")
    priv, pub = _ed25519_pems()
    _write_approvers(tmp_path, "ada", pub)
    record = _add(tmp_path, approver="ada", sign_key_pem=priv)
    covering, rejected = waivers.valid_for(
        tmp_path, run_id="run-1", kickoff_sha256=None, vector=VECTOR,
        required=REQ4, now=NOW, environ=SECURE_ENV)
    assert _ids(covering) == [record["id"]]
    assert rejected == []


def test_secure_unsigned_rejected(tmp_path):
    pytest.importorskip("cryptography")
    _priv, pub = _ed25519_pems()
    _write_approvers(tmp_path, "ada", pub)
    record = _add(tmp_path, approver="ada")
    covering, rejected = waivers.valid_for(
        tmp_path, run_id="run-1", kickoff_sha256=None, vector=VECTOR,
        required=REQ4, now=NOW, environ=SECURE_ENV)
    assert covering == []
    assert _ids(rejected) == [record["id"]]
    assert rejected[0]["why"]


def test_secure_wrong_key_rejected(tmp_path):
    pytest.importorskip("cryptography")
    _good_priv, good_pub = _ed25519_pems()
    bad_priv, _bad_pub = _ed25519_pems()
    _write_approvers(tmp_path, "ada", good_pub)
    record = _add(tmp_path, approver="ada", sign_key_pem=bad_priv)
    covering, rejected = waivers.valid_for(
        tmp_path, run_id="run-1", kickoff_sha256=None, vector=VECTOR,
        required=REQ4, now=NOW, environ=SECURE_ENV)
    assert covering == []
    assert _ids(rejected) == [record["id"]]
    assert "does not verify" in rejected[0]["why"]


def test_secure_unlisted_approver_rejected(tmp_path):
    pytest.importorskip("cryptography")
    _ada_priv, ada_pub = _ed25519_pems()
    sam_priv, _sam_pub = _ed25519_pems()
    _write_approvers(tmp_path, "ada", ada_pub)
    record = _add(tmp_path, approver="sam", sign_key_pem=sam_priv)
    covering, rejected = waivers.valid_for(
        tmp_path, run_id="run-1", kickoff_sha256=None, vector=VECTOR,
        required=REQ4, now=NOW, environ=SECURE_ENV)
    assert covering == []
    assert _ids(rejected) == [record["id"]]
    assert "not listed" in rejected[0]["why"]


def test_secure_missing_approvers_file_fails_closed(tmp_path):
    pytest.importorskip("cryptography")
    priv, _pub = _ed25519_pems()
    record = _add(tmp_path, approver="ada", sign_key_pem=priv)
    covering, rejected = waivers.valid_for(
        tmp_path, run_id="run-1", kickoff_sha256=None, vector=VECTOR,
        required=REQ4, now=NOW, environ=SECURE_ENV)
    assert covering == []
    assert _ids(rejected) == [record["id"]]
    assert "approver file missing" in rejected[0]["why"]


def test_secure_tier_selected_by_env_var(tmp_path, monkeypatch):
    pytest.importorskip("cryptography")
    _priv, pub_ = _ed25519_pems()
    _write_approvers(tmp_path, "ada", pub_)
    record = _add(tmp_path, approver="ada")
    monkeypatch.setenv("MO_WAIVER_REQUIRE_SIGNATURE", "1")
    covering, rejected = waivers.valid_for(
        tmp_path, run_id="run-1", kickoff_sha256=None, vector=VECTOR,
        required=REQ4, now=NOW)
    assert covering == []
    assert _ids(rejected) == [record["id"]]


def test_simple_tier_is_the_default(tmp_path, monkeypatch):
    monkeypatch.delenv("MO_WAIVER_REQUIRE_SIGNATURE", raising=False)
    record = _add(tmp_path, approver="ada")
    covering, rejected = waivers.valid_for(
        tmp_path, run_id="run-1", kickoff_sha256=None, vector=VECTOR,
        required=REQ4, now=NOW)
    assert _ids(covering) == [record["id"]]
    assert rejected == []


def test_signature_is_canonical_json_minus_signature(tmp_path):
    pytest.importorskip("cryptography")
    priv, pub_pem = _ed25519_pems()
    _write_approvers(tmp_path, "ada", pub_pem)
    record = _add(tmp_path, approver="ada", sign_key_pem=priv)
    signature = record["signature"]
    assert signature["alg"] == "ed25519"
    raw = base64.b64decode(signature["sig"], validate=True)
    assert len(raw) == 64
    payload = {k: v for k, v in record.items() if k != "signature"}
    message = json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")
    from cryptography.hazmat.primitives import serialization
    serialization.load_pem_public_key(pub_pem).verify(raw, message)


# ── CLI exit codes ──────────────────────────────────────────────────────────


def _main(monkeypatch, home, *argv):
    monkeypatch.setenv("MINI_ORK_HOME", str(home))
    monkeypatch.delenv("MO_WAIVER_REQUIRE_SIGNATURE", raising=False)
    return waivers.main(list(argv))


_ADD_ARGS = [
    "add", "--run", "run-x", "--level", "target", "--approver", "op-lead",
    "--rationale", "accepted gap", "--expires", FUTURE,
    "--remediation-due", REMEDIATION,
]


def test_cli_add_then_revoke_exit_codes(tmp_path, monkeypatch, capsys):
    assert _main(monkeypatch, tmp_path, *_ADD_ARGS) == 0
    record = waivers.load_all(tmp_path)[0]
    assert _main(monkeypatch, tmp_path, "revoke", record["id"]) == 0
    assert waivers.load_all(tmp_path)[0]["revoked_at"]


def test_cli_refusals_exit_2(tmp_path, monkeypatch, capsys):
    expired = list(_ADD_ARGS)
    expired[expired.index("--expires") + 1] = EXPIRED
    assert _main(monkeypatch, tmp_path, *expired) == 2
    blank = list(_ADD_ARGS)
    blank[blank.index("--approver") + 1] = "   "
    assert _main(monkeypatch, tmp_path, *blank) == 2
    assert _main(monkeypatch, tmp_path, "revoke", "000000000000") == 2


def test_cli_kickoff_sha_scope(tmp_path, monkeypatch, capsys):
    sha = "ab" * 32
    args = ["add", "--kickoff-sha", sha, "--level", "target",
            "--approver", "op-lead", "--rationale", "accepted gap",
            "--expires", FUTURE, "--remediation-due", REMEDIATION]
    assert _main(monkeypatch, tmp_path, *args) == 0
    covering, _rejected = waivers.valid_for(
        tmp_path, run_id="whatever", kickoff_sha256=sha, vector=VECTOR,
        required=REQ4, now=NOW)
    assert len(covering) == 1

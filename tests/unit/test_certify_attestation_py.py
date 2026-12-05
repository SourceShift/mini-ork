"""Unit tests for VF-K6: the in-process contract of ``mini_ork.certify.attestation``.

The signing tests need the optional ``cryptography`` extra and skip cleanly
without it. Everything that only shapes JSON (the PAE vector, the Statement
builder) runs without it.
"""

from __future__ import annotations

import base64
import hashlib
import json
import subprocess
from pathlib import Path

import pytest

from mini_ork.certify import attestation, seal
from mini_ork.verify.evidence_ledger import tree_hash

LEVELS = {"applies": "PROVEN", "exec": "UNVERIFIED", "target": "n/a"}


# ── helpers ────────────────────────────────────────────────────────────────


def crypto():
    return pytest.importorskip("cryptography")


def new_key():
    """A fresh Ed25519 key as ``(pem_text, raw_public_bytes)``."""
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

    key = Ed25519PrivateKey.generate()
    pem = key.private_bytes(
        serialization.Encoding.PEM,
        serialization.PrivateFormat.PKCS8,
        serialization.NoEncryption(),
    ).decode("ascii")
    raw = key.public_key().public_bytes(
        serialization.Encoding.Raw, serialization.PublicFormat.Raw
    )
    return pem, raw


def sha256_of(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def populate(run_dir, *, decision="withhold", patch=True, profile=True, plan=True):
    (run_dir / "run-verdict.json").write_text(
        json.dumps(
            {
                "verdict": "pass",
                "levels": LEVELS,
                "levels_required": ["applies", "exec"],
                "levels_reasons": {
                    "applies": "the recipe contract holds",
                    "exec": "no independent evidence was produced",
                },
                "levels_decision": decision,
            }
        ),
        encoding="utf-8",
    )
    (run_dir / "verifier_test.json").write_text(
        json.dumps({"verifier": "static-check", "verdict": "PASS"}), encoding="utf-8"
    )
    if profile:
        (run_dir / "run_profile.json").write_text(
            json.dumps(
                {"run_id": "run-unit-001", "recipe": "framework-edit"}
            ),
            encoding="utf-8",
        )
    else:
        (run_dir / "run_profile.json").unlink(missing_ok=True)
    if plan:
        (run_dir / "plan.json").write_text(
            json.dumps({"decomposition": []}), encoding="utf-8"
        )
    else:
        (run_dir / "plan.json").unlink(missing_ok=True)
    if patch:
        (run_dir / "framework-edit.diff").write_text("diff\n", encoding="utf-8")
    else:
        (run_dir / "framework-edit.diff").unlink(missing_ok=True)


@pytest.fixture
def home(tmp_path):
    path = tmp_path / "home"
    path.mkdir()
    return path


@pytest.fixture
def run_dir(tmp_path):
    path = tmp_path / "run"
    path.mkdir()
    return path


# ── constants and PAE ──────────────────────────────────────────────────────


def test_constants_match_the_spec():
    assert attestation.STATEMENT_TYPE == "https://in-toto.io/Statement/v1"
    assert attestation.PREDICATE_TYPE == "https://miniork.dev/verdict/v1"
    assert attestation.VSA_PREDICATE_TYPE == "https://slsa.dev/verification_summary/v1"
    assert attestation.PAYLOAD_TYPE == "application/vnd.in-toto+json"
    assert attestation.ENVELOPE_FILE == "verdict.intoto.jsonl"
    assert attestation.SIGNER_ENV == "MO_ATTEST_SIGNER"
    assert attestation.KEY_NAME_ENV == "MO_ATTEST_KEY_NAME"
    assert attestation.DEFAULT_VAULT_KEY == "MO_ATTEST_SIGNING_KEY"
    assert tuple(attestation.PATCH_FILES) == (
        "framework-edit.diff",
        "candidate.diff",
        "review-diff.patch",
    )
    assert issubclass(attestation.AttestationError, Exception)


def test_pae_matches_the_dsse_spec_vector():
    assert attestation.pae("http://example.com/HelloWorld", b"hello world") == (
        b"DSSEv1 29 http://example.com/HelloWorld 11 hello world"
    )


def test_pae_counts_utf8_bytes_not_characters():
    payload_type = "application/vnd.in-toto+json"
    payload = "é".encode("utf-8")
    expected = (
        f"DSSEv1 {len(payload_type)} {payload_type} {len(payload)} ".encode("ascii")
        + payload
    )
    assert attestation.pae(payload_type, payload) == expected


# ── build_statement ────────────────────────────────────────────────────────


def test_statement_carries_the_three_valued_levels_verbatim(run_dir):
    populate(run_dir)
    statement = attestation.build_statement(run_dir)
    predicate = statement["predicate"]
    assert statement["_type"] == attestation.STATEMENT_TYPE
    assert statement["predicateType"] == attestation.PREDICATE_TYPE
    assert predicate["levels"] == LEVELS
    assert predicate["levels"]["exec"] == "UNVERIFIED"
    assert predicate["levels"]["target"] == "n/a"
    assert predicate["levels_required"] == ["applies", "exec"]
    assert predicate["levels_decision"] == "withhold"


def test_absent_level_fields_become_null(run_dir):
    (run_dir / "verdict.json").write_text(json.dumps({"verdict": "pass"}), encoding="utf-8")
    (run_dir / "framework-edit.diff").write_text("diff\n", encoding="utf-8")
    predicate = attestation.build_statement(run_dir)["predicate"]
    for key in ("levels", "levels_required", "levels_reasons", "levels_decision"):
        assert predicate.get(key) is None


def test_statement_names_the_run_and_recipe(run_dir):
    populate(run_dir)
    predicate = attestation.build_statement(run_dir)["predicate"]
    assert predicate["run_id"] == "run-unit-001"
    assert predicate["recipe"] == "framework-edit"

    populate(run_dir, profile=False)
    predicate = attestation.build_statement(run_dir)["predicate"]
    assert predicate["run_id"] == run_dir.name
    assert predicate["recipe"] is None


def test_statement_binds_the_patch_digest(run_dir):
    populate(run_dir)
    (run_dir / "candidate.diff").write_text("candidate\n", encoding="utf-8")
    subjects = attestation.build_statement(run_dir)["subject"]
    assert len(subjects) == 1
    assert Path(subjects[0]["name"]).name == "framework-edit.diff"
    assert subjects[0]["digest"]["sha256"] == sha256_of(run_dir / "framework-edit.diff")


def test_statement_binds_the_git_tree_when_a_target_repo_is_given(run_dir, tmp_path):
    populate(run_dir)
    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / "README.md").write_text("scratch\n", encoding="utf-8")
    subprocess.run(["git", "init", "-q", str(repo)], check=True)
    subprocess.run(["git", "-C", str(repo), "add", "-A"], check=True)
    subprocess.run(
        [
            "git", "-C", str(repo),
            "-c", "user.email=unit@example.com",
            "-c", "user.name=Unit",
            "commit", "-qm", "scratch",
        ],
        check=True,
    )
    subjects = attestation.build_statement(run_dir, target_repo=str(repo))["subject"]
    tree = next(subject for subject in subjects if subject["name"] == "git-tree")
    assert tree["digest"]["gitTree"] == tree_hash(str(repo))


def test_statement_without_a_subject_is_refused(run_dir):
    populate(run_dir, patch=False)
    with pytest.raises(attestation.AttestationError):
        attestation.build_statement(run_dir)


def test_statement_without_a_verdict_is_refused(run_dir):
    (run_dir / "framework-edit.diff").write_text("diff\n", encoding="utf-8")
    with pytest.raises(attestation.AttestationError):
        attestation.build_statement(run_dir)


def test_statement_lists_sorted_evidence_digests(run_dir):
    populate(run_dir)
    (run_dir / "verifier_alpha.json").write_text(json.dumps({"v": 1}), encoding="utf-8")
    evidence = attestation.build_statement(run_dir)["predicate"]["evidence"]
    names = [entry["name"] for entry in evidence]
    assert names == sorted(names)
    for wanted in (
        "verifier_alpha.json",
        "verifier_test.json",
        "run-verdict.json",
        "run_profile.json",
    ):
        assert wanted in names
    for entry in evidence:
        assert entry["sha256"] == sha256_of(run_dir / entry["name"])


def test_statement_carries_policy_and_engine(run_dir):
    populate(run_dir)
    predicate = attestation.build_statement(run_dir)["predicate"]
    assert predicate["policy"]["plan_sha256"] == sha256_of(run_dir / "plan.json")
    engine = predicate["engine"]
    assert isinstance(engine["version"], str) and engine["version"]
    assert engine["commit"] is None or isinstance(engine["commit"], str)
    assert isinstance(predicate["created_at"], str) and predicate["created_at"]

    populate(run_dir, plan=False)
    assert attestation.build_statement(run_dir)["predicate"]["policy"] is None


def test_statement_uses_a_given_verdict_without_a_verdict_file(run_dir):
    """VF-K23: the publisher holds the level report it gated on.

    A run that publishes before any verdict file exists must sign that dict
    verbatim — an UNVERIFIED level survives as itself.
    """
    populate(run_dir)
    (run_dir / "run-verdict.json").unlink()
    (run_dir / "verdict.json").unlink(missing_ok=True)
    report = {
        "levels": {"executes": "PROVEN", "target": "UNVERIFIED"},
        "levels_reasons": {"executes": "verifier_test.json: envelope pass=true"},
        "levels_required": ["executes"],
        "levels_ok": False,
        "levels_decision": "publish",
    }

    predicate = attestation.build_statement(run_dir, verdict=report)["predicate"]

    assert predicate["levels"] == report["levels"]
    assert predicate["levels"]["target"] == "UNVERIFIED"
    assert predicate["levels_required"] == report["levels_required"]
    assert predicate["levels_reasons"] == report["levels_reasons"]
    assert predicate["levels_decision"] == "publish"


# ── build_vsa ──────────────────────────────────────────────────────────────


def test_vsa_is_none_unless_published(run_dir):
    populate(run_dir, decision="withhold")
    assert attestation.build_vsa(attestation.build_statement(run_dir)) is None


def test_vsa_is_a_slsa_summary_with_only_proven_levels(run_dir):
    populate(run_dir, decision="publish")
    statement = attestation.build_statement(run_dir)
    vsa = attestation.build_vsa(statement)
    assert vsa is not None
    assert vsa["predicateType"] == attestation.VSA_PREDICATE_TYPE
    assert vsa["subject"] == statement["subject"]
    predicate = vsa["predicate"]
    assert predicate["verifier"]["id"] == "https://miniork.dev/verifier"
    assert predicate["timeVerified"] == statement["predicate"]["created_at"]
    assert predicate["resourceUri"] == statement["subject"][0]["name"]
    assert predicate["verificationResult"] == "PASSED"
    assert predicate["verifiedLevels"] == ["MINIORK_APPLIES_PROVEN"]
    assert predicate["policy"]["digest"]["sha256"] == (
        statement["predicate"]["policy"]["plan_sha256"]
    )


# ── signers ────────────────────────────────────────────────────────────────


def test_local_signer_round_trips_and_exposes_the_keyid(home):
    crypto()
    signer = attestation.LocalSigner(home)
    raw = base64.b64decode(signer.public_b64)
    assert len(raw) == 32
    assert signer.keyid == hashlib.sha256(raw).hexdigest()
    assert isinstance(signer.sign(b"payload"), bytes)
    assert signer.public_b64 == seal.load_or_create_signing_key(home)[1]


def test_vault_signer_accepts_a_pem_from_the_environment(home, monkeypatch):
    crypto()
    pem, raw = new_key()
    monkeypatch.setenv("MO_ATTEST_SIGNING_KEY", pem)
    environ = {"MINI_ORK_HOME": str(home), "MO_ATTEST_SIGNING_KEY": pem}
    signer = attestation.VaultSigner("MO_ATTEST_SIGNING_KEY", environ=environ)
    assert signer.public_b64 == base64.b64encode(raw).decode("ascii")
    assert isinstance(signer.sign(b"payload"), bytes)


def test_vault_signer_accepts_base64_of_a_pem(home, monkeypatch):
    crypto()
    pem, raw = new_key()
    encoded = base64.b64encode(pem.encode("ascii")).decode("ascii")
    monkeypatch.setenv("MO_ATTEST_SIGNING_KEY", encoded)
    signer = attestation.VaultSigner(
        "MO_ATTEST_SIGNING_KEY",
        environ={"MINI_ORK_HOME": str(home), "MO_ATTEST_SIGNING_KEY": encoded},
    )
    assert signer.public_b64 == base64.b64encode(raw).decode("ascii")


@pytest.mark.parametrize("value", [None, "   "])
def test_vault_signer_fails_closed_when_the_secret_is_absent_or_blank(
    home, monkeypatch, value
):
    crypto()
    monkeypatch.delenv("MO_ATTEST_SIGNING_KEY", raising=False)
    monkeypatch.setenv("MINI_ORK_HOME", str(home))
    environ = {"MINI_ORK_HOME": str(home)}
    if value is not None:
        monkeypatch.setenv("MO_ATTEST_SIGNING_KEY", value)
        environ["MO_ATTEST_SIGNING_KEY"] = value
    with pytest.raises(attestation.AttestationError) as excinfo:
        attestation.VaultSigner("MO_ATTEST_SIGNING_KEY", environ=environ)
    assert "MO_ATTEST_SIGNING_KEY" in str(excinfo.value)


def test_select_signer_rejects_an_unknown_tier(home):
    with pytest.raises(attestation.AttestationError):
        attestation.select_signer(home, environ={attestation.SIGNER_ENV: "openbao"})


def test_select_signer_defaults_to_local(home):
    crypto()
    assert isinstance(attestation.select_signer(home, environ={}), attestation.LocalSigner)


def test_select_signer_reads_the_attestation_config(home, monkeypatch):
    crypto()
    pem, _raw = new_key()
    (home / "config").mkdir()
    (home / "config" / "attestation.yaml").write_text(
        "signer: vault\nkey_name: MO_ATTEST_CUSTOM_KEY\n", encoding="utf-8"
    )
    monkeypatch.setenv("MO_ATTEST_CUSTOM_KEY", pem)
    environ = {"MINI_ORK_HOME": str(home), "MO_ATTEST_CUSTOM_KEY": pem}
    assert isinstance(
        attestation.select_signer(home, environ=environ), attestation.VaultSigner
    )


# ── envelope + verify ──────────────────────────────────────────────────────


def test_envelope_is_canonical_and_verifies(run_dir, home):
    crypto()
    populate(run_dir)
    statement = attestation.build_statement(run_dir)
    signer = attestation.LocalSigner(home)
    env = attestation.envelope(statement, signer)

    assert env["payloadType"] == attestation.PAYLOAD_TYPE
    canonical = json.dumps(
        statement, sort_keys=True, separators=(",", ":")
    ).encode("utf-8")
    assert base64.b64decode(env["payload"]) == canonical
    assert env["signatures"][0]["keyid"] == signer.keyid

    assert attestation.verify_envelope(env, signer.public_b64) == (True, "ok")


def test_verify_rejects_tampering(run_dir, home):
    crypto()
    populate(run_dir)
    signer = attestation.LocalSigner(home)
    env = attestation.envelope(attestation.build_statement(run_dir), signer)

    payload = bytearray(base64.b64decode(env["payload"]))
    payload[0] ^= 0x01
    flipped = dict(env, payload=base64.b64encode(bytes(payload)).decode("ascii"))
    assert attestation.verify_envelope(flipped, signer.public_b64)[0] is False

    _pem, other_raw = new_key()
    other = base64.b64encode(other_raw).decode("ascii")
    assert attestation.verify_envelope(env, other)[0] is False

    wrong_type = dict(env)
    wrong_type["payloadType"] = "text/plain"
    assert attestation.verify_envelope(wrong_type, signer.public_b64)[0] is False


def test_verify_rejects_changed_or_missing_evidence(run_dir, home):
    crypto()
    populate(run_dir)
    signer = attestation.LocalSigner(home)
    env = attestation.envelope(attestation.build_statement(run_dir), signer)
    assert attestation.verify_envelope(env, signer.public_b64, run_dir=run_dir)[0] is True

    (run_dir / "verifier_test.json").write_text(
        json.dumps({"verdict": "FAIL"}), encoding="utf-8"
    )
    changed = attestation.verify_envelope(env, signer.public_b64, run_dir=run_dir)
    assert changed[0] is False and changed[1]

    (run_dir / "verifier_test.json").unlink()
    missing = attestation.verify_envelope(env, signer.public_b64, run_dir=run_dir)
    assert missing[0] is False and missing[1]


def test_verify_never_raises_on_malformed_input():
    crypto()
    bad_envelopes = [
        None,
        "not-an-envelope",
        42,
        [],
        {},
        {"payloadType": 1},
        {"payloadType": "x", "payload": "!!!"},
        {"payloadType": "x", "payload": "e30=", "signatures": []},
        {"payloadType": "x", "payload": "e30=", "signatures": [{"sig": "?"}]},
    ]
    for bad in bad_envelopes:
        result = attestation.verify_envelope(bad, "not-base64!!")
        assert isinstance(result, tuple) and len(result) == 2
        assert result[0] is False
        assert isinstance(result[1], str) and result[1]


# ── attest_run ─────────────────────────────────────────────────────────────


def envelopes(path: Path) -> list[dict]:
    out = []
    for line in path.read_text(encoding="utf-8").strip().splitlines():
        record = json.loads(line)
        out.append(json.loads(base64.b64decode(record["payload"]).decode("utf-8")))
    return out


def test_attest_run_withholds_to_one_line(run_dir, home):
    crypto()
    populate(run_dir, decision="withhold")
    path = attestation.attest_run(run_dir, home=home, environ={})
    assert Path(path) == run_dir / attestation.ENVELOPE_FILE
    statements = envelopes(Path(path))
    assert len(statements) == 1
    assert statements[0]["predicateType"] == attestation.PREDICATE_TYPE


def test_attest_run_publishes_to_two_lines_with_a_vsa(run_dir, home):
    crypto()
    populate(run_dir, decision="publish")
    path = attestation.attest_run(run_dir, home=home, environ={})
    statements = envelopes(Path(path))
    assert len(statements) == 2
    assert statements[0]["predicateType"] == attestation.PREDICATE_TYPE
    assert statements[1]["predicateType"] == attestation.VSA_PREDICATE_TYPE
    assert statements[1]["predicate"]["verifiedLevels"] == ["MINIORK_APPLIES_PROVEN"]


def test_attest_run_writes_nothing_when_a_step_raises(run_dir, home):
    crypto()
    populate(run_dir, patch=False)
    before = {path.name for path in run_dir.iterdir()}
    with pytest.raises(attestation.AttestationError):
        attestation.attest_run(run_dir, home=home, environ={})
    assert not (run_dir / attestation.ENVELOPE_FILE).exists()
    assert {path.name for path in run_dir.iterdir()} == before


def test_attest_run_fails_closed_without_cryptography(run_dir, home, monkeypatch):
    populate(run_dir)
    monkeypatch.setattr(seal, "_crypto", lambda: None)
    monkeypatch.setattr(attestation, "_crypto", lambda: None)
    with pytest.raises(attestation.AttestationError):
        attestation.attest_run(run_dir, home=home, environ={})
    assert not (run_dir / attestation.ENVELOPE_FILE).exists()


# ── CLI ────────────────────────────────────────────────────────────────────


def test_cli_attest_exits_zero_and_prints_the_path(run_dir, home, monkeypatch, capsys):
    crypto()
    populate(run_dir)
    monkeypatch.delenv(attestation.SIGNER_ENV, raising=False)
    rc = attestation.main(["attest", "--run-dir", str(run_dir), "--home", str(home)])
    assert rc == 0
    assert attestation.ENVELOPE_FILE in capsys.readouterr().out
    assert (run_dir / attestation.ENVELOPE_FILE).is_file()


def test_cli_attest_exits_two_without_a_verdict(run_dir, home, monkeypatch):
    crypto()
    (run_dir / "framework-edit.diff").write_text("diff\n", encoding="utf-8")
    monkeypatch.delenv(attestation.SIGNER_ENV, raising=False)
    rc = attestation.main(["attest", "--run-dir", str(run_dir), "--home", str(home)])
    assert rc == 2
    assert not (run_dir / attestation.ENVELOPE_FILE).exists()


def test_cli_verify_exits_zero_then_one_after_tampering(run_dir, home, monkeypatch):
    crypto()
    populate(run_dir)
    monkeypatch.delenv(attestation.SIGNER_ENV, raising=False)
    assert attestation.main(["attest", "--run-dir", str(run_dir), "--home", str(home)]) == 0
    key = attestation.LocalSigner(home).public_b64
    envelope = run_dir / attestation.ENVELOPE_FILE

    assert (
        attestation.main(
            ["verify", "--envelope", str(envelope), "--pubkey", key, "--run-dir", str(run_dir)]
        )
        == 0
    )

    (run_dir / "verifier_test.json").write_text(
        json.dumps({"verdict": "FAIL"}), encoding="utf-8"
    )
    assert (
        attestation.main(
            ["verify", "--envelope", str(envelope), "--pubkey", key, "--run-dir", str(run_dir)]
        )
        == 1
    )


def test_cli_verify_exits_two_without_a_public_key(run_dir, home, monkeypatch):
    crypto()
    populate(run_dir)
    monkeypatch.delenv(attestation.SIGNER_ENV, raising=False)
    assert attestation.main(["attest", "--run-dir", str(run_dir), "--home", str(home)]) == 0
    envelope = run_dir / attestation.ENVELOPE_FILE
    assert attestation.main(["verify", "--envelope", str(envelope)]) == 2


# ── the example config ─────────────────────────────────────────────────────


def test_example_config_documents_both_tiers():
    import mini_ork

    candidates = [
        Path(mini_ork.__file__).resolve().parent.parent / "config" / "attestation.example.yaml",
        Path.cwd() / "config" / "attestation.example.yaml",
    ]
    example = next((path for path in candidates if path.is_file()), None)
    assert example is not None, candidates
    text = example.read_text(encoding="utf-8")
    assert "signer: local" in text
    assert "signer: vault" in text
    assert "key_name" in text
    assert "MO_ATTEST_SIGNING_KEY" in text
    assert "openssl genpkey -algorithm ed25519" in text
    assert "$MINI_ORK_HOME/config/attestation.yaml" in text

"""End-to-end smoke for VF-K6: a real git repo and real CLI subprocesses.

No model, no network. The run directory is a realistic framework-edit run; the
target is a scratch git repository; every command runs
``python -m mini_ork.certify.attestation`` in a hermetic environment with
``MINI_ORK_HOME`` pointing inside ``tmp_path``.
"""

from __future__ import annotations

import base64
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

import mini_ork

pytest.importorskip("cryptography")

REPO_ROOT = Path(mini_ork.__file__).resolve().parent.parent


# ── fixtures ───────────────────────────────────────────────────────────────


@pytest.fixture
def home(tmp_path):
    path = tmp_path / "home"
    path.mkdir()
    return path


@pytest.fixture
def repo(tmp_path):
    path = tmp_path / "repo"
    path.mkdir()
    (path / "README.md").write_text("scratch\n", encoding="utf-8")
    subprocess.run(["git", "init", "-q", str(path)], check=True)
    subprocess.run(["git", "-C", str(path), "add", "-A"], check=True)
    subprocess.run(
        [
            "git", "-C", str(path),
            "-c", "user.email=smoke@example.com",
            "-c", "user.name=Smoke",
            "commit", "-qm", "scratch",
        ],
        check=True,
    )
    return path


@pytest.fixture
def run_dir(tmp_path):
    path = tmp_path / "run"
    path.mkdir()
    return path


# ── helpers ────────────────────────────────────────────────────────────────


def write_run(run_dir: Path, *, decision: str = "withhold") -> None:
    (run_dir / "run-verdict.json").write_text(
        json.dumps(
            {
                "verdict": "pass",
                "levels": {
                    "applies": "PROVEN",
                    "exec": "UNVERIFIED",
                    "target": "n/a",
                },
                "levels_required": ["applies", "exec"],
                "levels_reasons": {
                    "applies": "the recipe contract holds",
                    "exec": "no independent evidence was produced",
                    "target": "the replay instrument does not apply",
                },
                "levels_decision": decision,
            }
        ),
        encoding="utf-8",
    )
    (run_dir / "verifier_test.json").write_text(
        json.dumps({"verifier": "static-check", "verdict": "PASS"}), encoding="utf-8"
    )
    (run_dir / "run_profile.json").write_text(
        json.dumps(
            {
                "run_id": "run-smoke-001",
                "recipe": "framework-edit",
                "task_class": "framework_edit",
            }
        ),
        encoding="utf-8",
    )
    (run_dir / "plan.json").write_text(
        json.dumps({"decomposition": [{"id": "implement-attestation-slice"}]}),
        encoding="utf-8",
    )
    (run_dir / "framework-edit.diff").write_text(
        "--- a/mini_ork/certify/attestation.py\n"
        "+++ b/mini_ork/certify/attestation.py\n"
        "@@ -0,0 +1 @@\n"
        "+new line\n",
        encoding="utf-8",
    )


def cli(args, *, home: Path, env: dict | None = None, cwd: Path | None = None):
    environ = dict(os.environ)
    for name in ("MO_ATTEST_SIGNER", "MO_ATTEST_KEY_NAME", "MO_ATTEST_SIGNING_KEY"):
        environ.pop(name, None)
    environ["MINI_ORK_HOME"] = str(home)
    if env:
        environ.update(env)
    pythonpath = [str(REPO_ROOT)]
    if environ.get("PYTHONPATH"):
        pythonpath.append(environ["PYTHONPATH"])
    environ["PYTHONPATH"] = os.pathsep.join(pythonpath)
    return subprocess.run(
        [sys.executable, "-m", "mini_ork.certify.attestation", *args],
        capture_output=True,
        text=True,
        env=environ,
        cwd=str(cwd) if cwd is not None else None,
    )


def envelopes(run_dir: Path) -> list[dict]:
    text = (run_dir / "verdict.intoto.jsonl").read_text(encoding="utf-8")
    statements = []
    for line in text.strip().splitlines():
        record = json.loads(line)
        statements.append(json.loads(base64.b64decode(record["payload"]).decode("utf-8")))
    return statements


def public_key_of(stdout: str) -> str | None:
    for token in stdout.replace(",", " ").split():
        try:
            raw = base64.b64decode(token, validate=True)
        except Exception:  # noqa: BLE001 - not a base64 token
            continue
        if len(raw) == 32:
            return token
    return None


def attested(run_dir: Path, home: Path, repo: Path, tmp_path: Path, env=None):
    return cli(
        ["attest", "--run-dir", str(run_dir), "--target-repo", str(repo)],
        home=home,
        env=env,
        cwd=tmp_path,
    )


# ── withheld run ───────────────────────────────────────────────────────────


def test_a_withheld_run_attests_to_one_line_and_verifies(run_dir, home, repo, tmp_path):
    write_run(run_dir, decision="withhold")

    result = attested(run_dir, home, repo, tmp_path)
    assert result.returncode == 0, (result.stdout, result.stderr)

    envelope = run_dir / "verdict.intoto.jsonl"
    assert envelope.is_file()
    assert len(envelope.read_text(encoding="utf-8").strip().splitlines()) == 1

    statement = envelopes(run_dir)[0]
    predicate = statement["predicate"]
    assert statement["predicateType"] == "https://miniork.dev/verdict/v1"
    assert predicate["levels"] == {
        "applies": "PROVEN",
        "exec": "UNVERIFIED",
        "target": "n/a",
    }
    assert predicate["levels_decision"] == "withhold"
    names = [subject["name"] for subject in statement["subject"]]
    assert "git-tree" in names
    assert any(name.endswith("framework-edit.diff") for name in names)

    published = cli(["pubkey"], home=home, cwd=tmp_path)
    assert published.returncode == 0, published.stderr
    key = public_key_of(published.stdout)
    assert key is not None

    verified = cli(
        ["verify", "--envelope", str(envelope), "--pubkey", key, "--run-dir", str(run_dir)],
        home=home,
        cwd=tmp_path,
    )
    assert verified.returncode == 0, (verified.stdout, verified.stderr)


# ── published run ──────────────────────────────────────────────────────────


def test_a_published_run_attests_to_two_lines_with_a_vsa(run_dir, home, repo, tmp_path):
    write_run(run_dir, decision="withhold")
    first = attested(run_dir, home, repo, tmp_path)
    assert first.returncode == 0, (first.stdout, first.stderr)
    assert len((run_dir / "verdict.intoto.jsonl").read_text().strip().splitlines()) == 1

    write_run(run_dir, decision="publish")
    second = attested(run_dir, home, repo, tmp_path)
    assert second.returncode == 0, (second.stdout, second.stderr)
    lines = (run_dir / "verdict.intoto.jsonl").read_text(encoding="utf-8").strip().splitlines()
    assert len(lines) == 2

    statements = envelopes(run_dir)
    assert statements[0]["predicateType"] == "https://miniork.dev/verdict/v1"
    assert statements[1]["predicateType"] == "https://slsa.dev/verification_summary/v1"
    assert statements[1]["predicate"]["verificationResult"] == "PASSED"
    assert statements[1]["predicate"]["verifiedLevels"] == ["MINIORK_APPLIES_PROVEN"]


# ── tampering ──────────────────────────────────────────────────────────────


def test_a_tampered_evidence_file_fails_verification(run_dir, home, repo, tmp_path):
    write_run(run_dir, decision="withhold")
    assert attested(run_dir, home, repo, tmp_path).returncode == 0
    envelope = run_dir / "verdict.intoto.jsonl"
    key = public_key_of(cli(["pubkey"], home=home, cwd=tmp_path).stdout)
    assert key is not None

    (run_dir / "verifier_test.json").write_text(
        json.dumps({"verifier": "static-check", "verdict": "FAIL"}), encoding="utf-8"
    )
    verified = cli(
        ["verify", "--envelope", str(envelope), "--pubkey", key, "--run-dir", str(run_dir)],
        home=home,
        cwd=tmp_path,
    )
    assert verified.returncode == 1, (verified.stdout, verified.stderr)


# ── vault tier ─────────────────────────────────────────────────────────────


def test_the_vault_tier_fails_closed_and_rewrites_nothing(run_dir, home, repo, tmp_path):
    write_run(run_dir, decision="withhold")
    assert attested(run_dir, home, repo, tmp_path).returncode == 0

    envelope = run_dir / "verdict.intoto.jsonl"
    before = envelope.stat()
    before_bytes = envelope.read_bytes()

    refused = attested(run_dir, home, repo, tmp_path, env={"MO_ATTEST_SIGNER": "vault"})
    assert refused.returncode == 2, (refused.stdout, refused.stderr)

    after = envelope.stat()
    assert after.st_mtime_ns == before.st_mtime_ns
    assert after.st_size == before.st_size
    assert envelope.read_bytes() == before_bytes


def test_the_vault_tier_signs_and_verifies_when_the_key_is_present(
    run_dir, home, repo, tmp_path
):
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
    public_b64 = base64.b64encode(raw).decode("ascii")

    write_run(run_dir, decision="withhold")
    result = attested(
        run_dir,
        home,
        repo,
        tmp_path,
        env={"MO_ATTEST_SIGNER": "vault", "MO_ATTEST_SIGNING_KEY": pem},
    )
    assert result.returncode == 0, (result.stdout, result.stderr)

    verified = cli(
        [
            "verify", "--envelope", str(run_dir / "verdict.intoto.jsonl"),
            "--pubkey", public_b64, "--run-dir", str(run_dir),
        ],
        home=home,
        env={"MO_ATTEST_SIGNER": "vault", "MO_ATTEST_SIGNING_KEY": pem},
        cwd=tmp_path,
    )
    assert verified.returncode == 0, (verified.stdout, verified.stderr)


# ── containment ────────────────────────────────────────────────────────────


def test_nothing_is_written_outside_the_tmp_home(run_dir, home, repo, tmp_path):
    write_run(run_dir, decision="publish")
    before = {path.name for path in run_dir.iterdir()}
    home_before = {path.name for path in home.iterdir()}

    assert attested(run_dir, home, repo, tmp_path).returncode == 0

    after = {path.name for path in run_dir.iterdir()}
    assert after - before == {"verdict.intoto.jsonl"}
    assert {path.name for path in home.iterdir()} - home_before <= {"keys"}
    assert not (repo / "verdict.intoto.jsonl").exists()

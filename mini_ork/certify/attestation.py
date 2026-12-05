"""Signed, portable run verdicts: an in-toto Statement in a DSSE envelope.

Inside mini-ork a verdict is trusted because the runtime produced it. Outside,
``verdict.json`` is just JSON and its level vector is unsigned, so nobody can
tell whether a publisher changed it. This module gives a run an artifact an
outsider can check against a public key they obtained independently: an
in-toto Statement whose predicate is mini-ork's own three-valued verdict,
wrapped in a DSSE envelope.

Two predicates ride here:

* the mini-ork verdict predicate (``https://miniork.dev/verdict/v1``), which
  carries ``levels``, ``levels_required``, ``levels_reasons`` and
  ``levels_decision`` verbatim — ``UNVERIFIED`` and ``n/a`` survive as
  themselves and are never coerced to pass/fail;
* a SLSA Verification Summary Attestation, emitted only for a run whose
  ``levels_decision`` is ``publish`` and listing only the levels that were
  actually proven. SLSA's VSA has no word for "inconclusive", which is why the
  first predicate exists and why the second is conditional.

Two tiers, chosen by one setting:

* **local** (simple tier, default) — the existing Ed25519 key under
  ``$MINI_ORK_HOME/keys/`` via :func:`mini_ork.certify.seal.load_or_create_signing_key`.
  No setup; anything that can read the home can sign.
* **vault** (secure tier) — a PEM private key from
  :func:`mini_ork.dispatch.vault.vault_environment`, so the key can live in
  OpenBao, a ``command`` backend, SOPS, or anywhere an agent's sandbox cannot
  reach. A missing key is an error, never a fallback to the local key.

Signing needs the optional ``cryptography`` extra (``mini-ork[integrations]``).
It is imported lazily, the way :mod:`mini_ork.certify.seal` does it, so the
rest of the module (and the CLI's ``--help``) works without it; every entry
point that must sign or verify turns its absence into ``AttestationError``.

``verify_envelope`` never raises on malformed input: it returns
``(False, reason)`` for every bad-shape case, because a verifier that crashes
on a hostile envelope is a verifier an attacker can steer.
"""
from __future__ import annotations

import argparse
import base64
import hashlib
import json
import os
import subprocess
import sys
import tempfile
from contextlib import suppress
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from mini_ork.certify import seal

STATEMENT_TYPE = "https://in-toto.io/Statement/v1"
PREDICATE_TYPE = "https://miniork.dev/verdict/v1"
VSA_PREDICATE_TYPE = "https://slsa.dev/verification_summary/v1"
PAYLOAD_TYPE = "application/vnd.in-toto+json"
ENVELOPE_FILE = "verdict.intoto.jsonl"     # one DSSE envelope per line
SIGNER_ENV = "MO_ATTEST_SIGNER"            # local | vault
KEY_NAME_ENV = "MO_ATTEST_KEY_NAME"        # vault secret name override
DEFAULT_VAULT_KEY = "MO_ATTEST_SIGNING_KEY"
PATCH_FILES = ("framework-edit.diff", "candidate.diff", "review-diff.patch")

_VERIFIER_ID = "https://miniork.dev/verifier"


class AttestationError(Exception):
    """Every refusal from this module, with a message naming the cause."""


# ── optional cryptography, imported lazily like seal._crypto ────────────────


def _crypto():
    """``(serialization, Ed25519PrivateKey, Ed25519PublicKey)`` or ``None``."""
    try:
        from cryptography.hazmat.primitives import serialization
        from cryptography.hazmat.primitives.asymmetric.ed25519 import (
            Ed25519PrivateKey,
            Ed25519PublicKey,
        )
    except ImportError:
        return None
    return serialization, Ed25519PrivateKey, Ed25519PublicKey


def _require_crypto() -> tuple[Any, Any, Any]:
    crypto = _crypto()
    if crypto is None:
        raise AttestationError(
            "signing requires the 'cryptography' package "
            "(pip install 'mini-ork[integrations]')"
        )
    return crypto


# ── DSSE pre-authentication encoding ───────────────────────────────────────


def pae(payload_type: str, payload: bytes) -> bytes:
    """The DSSE pre-authentication encoding.

    ``b"DSSEv1 " + len(type) + b" " + type + b" " + len(payload) + b" " +
    payload``, with both lengths as ASCII decimal *byte* counts.
    """
    type_bytes = payload_type.encode("utf-8")
    return (
        b"DSSEv1 "
        + str(len(type_bytes)).encode("ascii")
        + b" "
        + type_bytes
        + b" "
        + str(len(payload)).encode("ascii")
        + b" "
        + payload
    )


def _canonical_bytes(obj: Any) -> bytes:
    return json.dumps(obj, sort_keys=True, separators=(",", ":")).encode("utf-8")


def _sha256_file(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


# ── building the statements ────────────────────────────────────────────────


def _utc_now(now: Any = None) -> str:
    if now is None:
        return datetime.now(timezone.utc).isoformat()
    if isinstance(now, str):
        return now
    if isinstance(now, datetime):
        if now.tzinfo is None:
            now = now.replace(tzinfo=timezone.utc)
        return now.isoformat()
    if callable(now):
        return _utc_now(now())
    return str(now)


def _load_json(path: Path) -> Any:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except OSError as exc:
        raise AttestationError(f"cannot read {path}: {exc}") from exc
    except json.JSONDecodeError as exc:
        raise AttestationError(f"{path} is not valid JSON: {exc}") from exc


def _load_optional_json(path: Path) -> Any:
    """A JSON sidecar, or ``None`` when it is absent or unreadable."""
    if not path.is_file():
        return None
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None


def _engine_version() -> str | None:
    try:
        from mini_ork.version import __version__
    except ImportError:
        return None
    return __version__


def _engine_commit() -> str | None:
    """The git HEAD of the engine checkout, or ``None`` outside git."""
    repo_root = Path(__file__).resolve().parents[2]
    try:
        proc = subprocess.run(
            ["git", "-C", str(repo_root), "rev-parse", "HEAD"],
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if proc.returncode != 0:
        return None
    commit = proc.stdout.strip()
    return commit or None


def _verdict_path(run_dir: Path) -> Path:
    for name in ("run-verdict.json", "verdict.json"):
        candidate = run_dir / name
        if candidate.is_file():
            return candidate
    raise AttestationError(
        f"no verdict in {run_dir}: expected run-verdict.json or verdict.json"
    )


def build_statement(
    run_dir: str | os.PathLike,
    *,
    target_repo: str | None = None,
    now: Any = None,
    verdict: dict | None = None,
) -> dict:
    """Build the mini-ork in-toto Statement for a run directory.

    ``verdict`` lets a caller that already holds the run's verdict dict sign it
    without a ``run-verdict.json`` / ``verdict.json`` on disk: the publisher
    gates on the level report before any verdict file is written, and passes
    that same report here. When ``verdict`` is ``None`` the verdict is read from
    the run dir exactly as before (the file is required).
    """
    run_dir = Path(run_dir)
    if verdict is None:
        verdict = _load_json(_verdict_path(run_dir))
    if not isinstance(verdict, dict):
        raise AttestationError(f"verdict in {run_dir} is not a JSON object")

    subjects: list[dict] = []
    if target_repo:
        from mini_ork.verify.evidence_ledger import tree_hash

        tree = tree_hash(str(target_repo))
        if tree:
            subjects.append({"name": "git-tree", "digest": {"gitTree": tree}})
    for name in PATCH_FILES:
        patch = run_dir / name
        if patch.is_file():
            subjects.append({"name": name, "digest": {"sha256": _sha256_file(patch)}})
            break
    if not subjects:
        raise AttestationError(f"no subject: no patch among {PATCH_FILES} in {run_dir}")

    profile = _load_optional_json(run_dir / "run_profile.json")
    profile = profile if isinstance(profile, dict) else {}
    plan = run_dir / "plan.json"
    policy = {"plan_sha256": _sha256_file(plan)} if plan.is_file() else None

    evidence_names: set[str] = {p.name for p in run_dir.glob("verifier_*.json")}
    for name in ("verdict.json", "run-verdict.json", "run_profile.json"):
        if (run_dir / name).is_file():
            evidence_names.add(name)
    evidence = [
        {"name": name, "sha256": _sha256_file(run_dir / name)}
        for name in sorted(evidence_names)
    ]

    predicate = {
        "run_id": profile.get("run_id") or run_dir.name,
        "recipe": profile.get("recipe"),
        # Copied verbatim: UNVERIFIED stays UNVERIFIED, n/a stays n/a.
        "levels": verdict.get("levels"),
        "levels_required": verdict.get("levels_required"),
        "levels_reasons": verdict.get("levels_reasons"),
        "levels_decision": verdict.get("levels_decision"),
        "evidence": evidence,
        "policy": policy,
        "engine": {"version": _engine_version(), "commit": _engine_commit()},
        "created_at": _utc_now(now),
    }
    return {
        "_type": STATEMENT_TYPE,
        "predicateType": PREDICATE_TYPE,
        "subject": subjects,
        "predicate": predicate,
    }


def build_vsa(statement: dict) -> dict | None:
    """The SLSA Verification Summary Attestation, only for a published run."""
    predicate = statement.get("predicate") or {}
    if predicate.get("levels_decision") != "publish":
        return None

    levels = predicate.get("levels")
    levels = levels if isinstance(levels, dict) else {}
    verified_levels = [
        f"MINIORK_{name.upper()}_PROVEN"
        for name in sorted(levels)
        if levels[name] == "PROVEN"
    ]

    engine = predicate.get("engine") or {}
    policy = predicate.get("policy") or {}
    plan_sha256 = policy.get("plan_sha256")

    vsa_predicate: dict[str, Any] = {
        "verifier": {
            "id": _VERIFIER_ID,
            "version": {"mini-ork": engine.get("version")},
        },
        "timeVerified": predicate.get("created_at"),
        "resourceUri": statement["subject"][0]["name"],
        "verificationResult": "PASSED",
        "verifiedLevels": verified_levels,
    }
    if plan_sha256:
        vsa_predicate["policy"] = {"digest": {"sha256": plan_sha256}}
    return {
        "_type": STATEMENT_TYPE,
        "predicateType": VSA_PREDICATE_TYPE,
        "subject": statement["subject"],
        "predicate": vsa_predicate,
    }


# ── signers ────────────────────────────────────────────────────────────────


def _key_id(public_b64: str) -> str:
    return hashlib.sha256(base64.b64decode(public_b64)).hexdigest()


def _public_bytes(private_key, serialization) -> tuple[str, str]:
    raw = private_key.public_key().public_bytes(
        serialization.Encoding.Raw, serialization.PublicFormat.Raw
    )
    return base64.b64encode(raw).decode("ascii"), hashlib.sha256(raw).hexdigest()


class LocalSigner:
    """Signs with the house Ed25519 key under ``<home>/keys/``."""

    def __init__(self, home: str | os.PathLike) -> None:
        _require_crypto()
        loaded = seal.load_or_create_signing_key(home)
        if loaded is None:
            raise AttestationError(
                "signing requires the 'cryptography' package "
                "(pip install 'mini-ork[integrations]')"
            )
        self._private_key, self.public_b64 = loaded
        self.keyid = _key_id(self.public_b64)

    def sign(self, data: bytes) -> bytes:
        return self._private_key.sign(data)


class VaultSigner:
    """Signs with a PEM private key read from the secret vault."""

    def __init__(self, name: str, environ: dict | None = None) -> None:
        environ = os.environ if environ is None else environ
        value = self._lookup(name, environ)
        if value is None or not value.strip():
            raise AttestationError(
                f"secret {name} is not set; the vault tier fails closed "
                "rather than falling back to the local key"
            )
        private_key, serialization = self._load_key(value, name)
        self._private_key = private_key
        self.public_b64, self.keyid = _public_bytes(private_key, serialization)

    @staticmethod
    def _lookup(name: str, environ) -> str | None:
        try:
            from mini_ork.dispatch.vault import vault_environment
        except ImportError as exc:  # pragma: no cover - vault ships with mini-ork
            raise AttestationError(f"cannot read vault secret {name}: {exc}") from exc
        try:
            return vault_environment(environ).get(name)
        except Exception as exc:  # noqa: BLE001 - any vault failure is a refusal
            raise AttestationError(f"cannot read vault secret {name}: {exc}") from exc

    @staticmethod
    def _load_key(value: str, name: str):
        serialization, Ed25519PrivateKey, _ = _require_crypto()
        candidate = value.strip()
        pem_bytes: bytes | None = None
        if "BEGIN" in candidate:
            pem_bytes = candidate.encode("utf-8")
        else:
            try:
                decoded = base64.b64decode(candidate, validate=True)
            except Exception:  # noqa: BLE001 - both shapes failed
                decoded = b""
            if b"BEGIN" in decoded:
                pem_bytes = decoded
        if pem_bytes is None:
            raise AttestationError(
                f"secret {name} is neither a PEM private key nor base64 of one"
            )
        try:
            private_key = serialization.load_pem_private_key(pem_bytes, password=None)
        except Exception as exc:  # noqa: BLE001 - an unparsable key is a refusal
            raise AttestationError(f"secret {name} is not a usable PEM private key") from exc
        if not isinstance(private_key, Ed25519PrivateKey):
            raise AttestationError(f"secret {name} is not an Ed25519 private key")
        return private_key, serialization

    def sign(self, data: bytes) -> bytes:
        return self._private_key.sign(data)


def _read_config(home: str | os.PathLike) -> dict:
    path = Path(home) / "config" / "attestation.yaml"
    if not path.is_file():
        return {}
    try:
        import yaml
    except ImportError as exc:  # pragma: no cover - PyYAML is a hard dependency
        raise AttestationError(f"cannot read {path}: PyYAML is not installed") from exc
    try:
        document = yaml.safe_load(path.read_text(encoding="utf-8"))
    except (OSError, yaml.YAMLError) as exc:
        raise AttestationError(f"cannot read attestation config {path}: {exc}") from exc
    return document if isinstance(document, dict) else {}


def select_signer(home: str | os.PathLike, environ: dict | None = None):
    """Pick the signer from the environment, then the config, then ``local``."""
    environ = os.environ if environ is None else environ
    config = _read_config(home)
    kind = str(environ.get(SIGNER_ENV) or config.get("signer") or "local").strip().lower()
    if kind == "local":
        return LocalSigner(home)
    if kind == "vault":
        name = str(
            environ.get(KEY_NAME_ENV) or config.get("key_name") or DEFAULT_VAULT_KEY
        ).strip()
        return VaultSigner(name, environ=environ)
    raise AttestationError(
        f"unknown attestation signer {kind!r}; expected 'local' or 'vault'"
    )


# ── envelopes ──────────────────────────────────────────────────────────────


def envelope(statement: dict, signer) -> dict:
    """Wrap a Statement in a signed DSSE envelope."""
    payload = _canonical_bytes(statement)
    signature = signer.sign(pae(PAYLOAD_TYPE, payload))
    return {
        "payloadType": PAYLOAD_TYPE,
        "payload": base64.b64encode(payload).decode("ascii"),
        "signatures": [
            {
                "keyid": signer.keyid,
                "sig": base64.b64encode(signature).decode("ascii"),
            }
        ],
    }


def _check_run_dir(statement: dict, run_dir: Path) -> str | None:
    """Recompute every digest the envelope claims about files in ``run_dir``."""
    subjects = statement.get("subject")
    if isinstance(subjects, list):
        for subject in subjects:
            if not isinstance(subject, dict):
                continue
            digest = subject.get("digest")
            if not isinstance(digest, dict):
                continue
            expected = digest.get("sha256")
            if not expected:
                continue
            name = subject.get("name")
            if not isinstance(name, str) or not name:
                return "subject has no name"
            basename = Path(name).name
            path = run_dir / basename
            if not path.is_file():
                return f"missing subject file {basename}"
            if _sha256_file(path) != expected:
                return f"subject digest mismatch for {basename}"

    predicate = statement.get("predicate")
    evidence = predicate.get("evidence") if isinstance(predicate, dict) else None
    if isinstance(evidence, list):
        for entry in evidence:
            if not isinstance(entry, dict):
                continue
            name = entry.get("name")
            expected = entry.get("sha256")
            if not isinstance(name, str) or not name or not expected:
                continue
            basename = Path(name).name
            path = run_dir / basename
            if not path.is_file():
                return f"missing evidence file {basename}"
            if _sha256_file(path) != expected:
                return f"evidence digest mismatch for {basename}"
    return None


def verify_envelope(
    env: Any, public_b64: str, *, run_dir: str | os.PathLike | None = None
) -> tuple[bool, str]:
    """Check a DSSE envelope. Never raises: returns ``(ok, reason)``."""
    try:
        if not isinstance(env, dict):
            return False, "envelope is not a JSON object"
        if env.get("payloadType") != PAYLOAD_TYPE:
            return False, f"unexpected payloadType {env.get('payloadType')!r}"

        payload_b64 = env.get("payload")
        if not isinstance(payload_b64, str) or not payload_b64:
            return False, "envelope has no payload"
        try:
            payload = base64.b64decode(payload_b64, validate=True)
        except Exception:  # noqa: BLE001 - any decode error is a refusal
            return False, "payload is not base64"

        signatures = env.get("signatures")
        if not isinstance(signatures, list) or not signatures:
            return False, "envelope has no signatures"

        crypto = _crypto()
        if crypto is None:
            return False, "cryptography is not installed; cannot verify the signature"
        serialization, _, Ed25519PublicKey = crypto

        if not isinstance(public_b64, str):
            return False, "public key is not a base64 string"
        try:
            key_bytes = base64.b64decode(public_b64.strip(), validate=True)
        except Exception:  # noqa: BLE001 - a bad key encoding is a refusal
            return False, "public key is not base64"
        try:
            public_key = Ed25519PublicKey.from_public_bytes(key_bytes)
        except Exception:  # noqa: BLE001 - a bad key is a failed verification
            return False, "public key is not a 32-byte Ed25519 key"

        message = pae(PAYLOAD_TYPE, payload)
        verified = False
        for entry in signatures:
            if not isinstance(entry, dict):
                continue
            sig_b64 = entry.get("sig")
            if not isinstance(sig_b64, str):
                continue
            try:
                public_key.verify(base64.b64decode(sig_b64, validate=True), message)
            except Exception:  # noqa: BLE001 - this signature simply did not verify
                continue
            verified = True
            break
        if not verified:
            return False, "signature does not verify"

        try:
            statement = json.loads(payload.decode("utf-8"))
        except Exception:  # noqa: BLE001 - undecodable payload is a refusal
            return False, "payload is not valid JSON"
        if not isinstance(statement, dict):
            return False, "payload is not a Statement object"
        if statement.get("_type") != STATEMENT_TYPE:
            return False, f"unexpected Statement _type {statement.get('_type')!r}"

        if run_dir is not None:
            mismatch = _check_run_dir(statement, Path(run_dir))
            if mismatch is not None:
                return False, mismatch
        return True, "ok"
    except Exception as exc:  # noqa: BLE001 - the contract is "never raises"
        return False, f"cannot verify envelope: {exc}"


def _atomic_write(path: Path, text: str) -> None:
    fd, tmp_name = tempfile.mkstemp(
        prefix=f".{path.name}.", suffix=".tmp", dir=str(path.parent)
    )
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(text)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_name, path)
    except BaseException:
        with suppress(OSError):
            os.unlink(tmp_name)
        raise


def attest_run(
    run_dir: str | os.PathLike,
    *,
    home: str | os.PathLike,
    target_repo: str | None = None,
    environ: dict | None = None,
    verdict: dict | None = None,
) -> Path:
    """Sign a run's verdict into ``<run_dir>/verdict.intoto.jsonl`` atomically.

    ``verdict`` is the publisher's level report when it holds one; it is the
    verdict source instead of a file, so a run that publishes before any verdict
    file exists still leaves a signed envelope.
    """
    run_dir = Path(run_dir)
    statement = build_statement(run_dir, target_repo=target_repo, verdict=verdict)
    signer = select_signer(home, environ=environ)

    records = [envelope(statement, signer)]
    vsa = build_vsa(statement)
    if vsa is not None:
        records.append(envelope(vsa, signer))

    text = "\n".join(json.dumps(record) for record in records) + "\n"
    target = run_dir / ENVELOPE_FILE
    _atomic_write(target, text)
    return target


# ── CLI ────────────────────────────────────────────────────────────────────


def _resolve_home(explicit: str | None) -> str:
    return explicit or os.environ.get("MINI_ORK_HOME") or ".mini-ork"


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m mini_ork.certify.attestation",
        description="Sign a run verdict as an in-toto Statement in a DSSE envelope.",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    attest = sub.add_parser("attest", help="sign a run directory's verdict")
    attest.add_argument("--run-dir", required=True)
    attest.add_argument("--home", default=None)
    attest.add_argument("--target-repo", default=None)

    verify = sub.add_parser("verify", help="verify an envelope file")
    verify.add_argument("--envelope", required=True)
    verify.add_argument("--pubkey", default=None)
    verify.add_argument("--pubkey-file", dest="pubkey_file", default=None)
    verify.add_argument("--run-dir", default=None)

    pubkey = sub.add_parser("pubkey", help="print the active signer's public key")
    pubkey.add_argument("--home", default=None)
    return parser


def _verify_cli(args: argparse.Namespace) -> int:
    public_b64 = args.pubkey
    if public_b64 is None and args.pubkey_file:
        try:
            public_b64 = Path(args.pubkey_file).read_text(encoding="utf-8").strip()
        except OSError as exc:
            print(f"cannot read public key file: {exc}", file=sys.stderr)
            return 2
    if not public_b64:
        print("verify needs --pubkey or --pubkey-file", file=sys.stderr)
        return 2

    try:
        text = Path(args.envelope).read_text(encoding="utf-8")
    except OSError as exc:
        print(f"cannot read envelope file: {exc}", file=sys.stderr)
        return 2

    run_dir = Path(args.run_dir) if args.run_dir else None
    saw_line = False
    failed = False
    for number, line in enumerate(text.splitlines(), 1):
        if not line.strip():
            continue
        saw_line = True
        try:
            record = json.loads(line)
        except json.JSONDecodeError:
            print(f"line {number}: FAIL cannot parse envelope")
            failed = True
            continue
        ok, reason = verify_envelope(record, public_b64, run_dir=run_dir)
        print(f"line {number}: {'OK' if ok else 'FAIL'} {reason}")
        if not ok:
            failed = True
    if not saw_line:
        print("envelope file is empty", file=sys.stderr)
        return 2
    return 1 if failed else 0


def main(argv: list[str] | None = None) -> int:
    parser = _build_parser()
    args = parser.parse_args(argv)
    try:
        if args.command == "attest":
            path = attest_run(
                args.run_dir,
                home=_resolve_home(args.home),
                target_repo=args.target_repo,
            )
            print(path)
            return 0
        if args.command == "pubkey":
            signer = select_signer(_resolve_home(args.home))
            print(signer.public_b64)
            return 0
        if args.command == "verify":
            return _verify_cli(args)
    except AttestationError as exc:
        print(f"attestation error: {exc}", file=sys.stderr)
        return 2
    return 2


if __name__ == "__main__":  # pragma: no cover - exercised through subprocesses
    raise SystemExit(main())


__all__ = [
    "AttestationError",
    "DEFAULT_VAULT_KEY",
    "ENVELOPE_FILE",
    "KEY_NAME_ENV",
    "LocalSigner",
    "PATCH_FILES",
    "PAYLOAD_TYPE",
    "PREDICATE_TYPE",
    "SIGNER_ENV",
    "STATEMENT_TYPE",
    "VSA_PREDICATE_TYPE",
    "VaultSigner",
    "attest_run",
    "build_statement",
    "build_vsa",
    "envelope",
    "main",
    "pae",
    "select_signer",
    "verify_envelope",
]

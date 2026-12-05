"""Waiver register: recorded, scoped, expiring exceptions to the level vector.

The publisher's level-vector gate withholds a run whose required level is not
PROVEN. The only way past it used to be the ``MO_ALLOW_UNPROVEN_TARGET``
environment variable — no approver, no expiry, no reason, no remediation date,
and it applies to every run while it is set. A waiver is the better shape: a
SEPARATE record with a named approver, a rationale, an expiry and a remediation
date. It never rewrites the computed verdict; it only lets an ``abstain``
decision publish, and the publish is recorded as ``publish_with_waiver``.

Two tiers, one switch:

* **simple** (default): waiver records are JSON files under
  ``$MINI_ORK_HOME/waivers/``; ``approver`` is a name the operator types.
* **secure** (``MO_WAIVER_REQUIRE_SIGNATURE=1``): a waiver counts only if it
  carries an Ed25519 signature that verifies against a public key listed for
  its approver in ``$MINI_ORK_HOME/config/waiver-approvers.yaml``. An unsigned
  or badly signed waiver is ignored (fail closed) and the run stays withheld.

Fail closed everywhere: a missing approver file, an unlisted approver, a
missing ``cryptography`` install, or a signature that does not verify all reject
the waiver (with a ``why``) rather than cover anything. ``cryptography`` and
PyYAML are imported lazily inside the sign/verify paths, so importing this
module — and ``python -m mini_ork.verify.waivers --help`` — works on an install
without the optional extras.
"""
from __future__ import annotations

import argparse
import base64
import json
import os
import sys
import uuid
from datetime import datetime, timezone
from pathlib import Path

from mini_ork.context import context_env
from mini_ork.verify import knobs
from mini_ork.verify.levels import LEVELS, NA, PROVEN

SCHEMA = "mini-ork.waiver/v1"
REQUIRE_SIG_ENV = "MO_WAIVER_REQUIRE_SIGNATURE"
WAIVABLE_VALUES = ("UNVERIFIED",)  # a REFUTED or n/a level is never waivable

_SCOPE_KEYS = ("run_id", "kickoff_sha256")
_SIGN_ALG = "ed25519"


class WaiverError(ValueError):
    """A waiver was refused: incomplete, already expired, unknown, or unusable."""


# ── timestamps ──────────────────────────────────────────────────────────────


def _parse_ts(value):
    """Parse a UTC ISO-8601 timestamp, accepting a ``Z`` suffix or ``+00:00``.

    Naive input is treated as UTC. Python 3.9's ``fromisoformat`` does not accept
    the ``Z`` suffix, so it is normalised to an explicit offset first.
    """
    if isinstance(value, datetime):
        stamp = value
    else:
        text = str(value).strip()
        if not text:
            raise WaiverError("timestamp is blank")
        if text[-1] in ("Z", "z"):
            text = text[:-1] + "+00:00"
        try:
            stamp = datetime.fromisoformat(text)
        except ValueError as exc:
            raise WaiverError(f"not an ISO-8601 timestamp: {value!r}") from exc
    if stamp.tzinfo is None:
        stamp = stamp.replace(tzinfo=timezone.utc)
    return stamp


def _utc_now(now=None):
    return _parse_ts(now) if now is not None else datetime.now(timezone.utc)


def _iso(stamp):
    return stamp.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


# ── record storage ──────────────────────────────────────────────────────────


def _waivers_dir(home):
    return Path(home) / "waivers"


def _write_json_atomic(path, record):
    """Write ``record`` to ``path`` atomically (temp file in the same dir)."""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f"{path.name}.tmp-{os.getpid()}-{uuid.uuid4().hex[:8]}")
    tmp.write_text(json.dumps(record, indent=1) + "\n", encoding="utf-8")
    os.replace(tmp, path)


def _canonical(record):
    """The signed bytes: canonical JSON of the record minus ``signature``."""
    payload = {k: v for k, v in record.items() if k != "signature"}
    return json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")


def _load_record(path):
    """The waiver record at ``path``; :class:`WaiverError` when unreadable."""
    try:
        with open(path, encoding="utf-8") as fh:
            data = json.load(fh)
    except (OSError, ValueError) as exc:
        raise WaiverError(f"unreadable waiver file {path}: {exc}") from exc
    if not isinstance(data, dict):
        raise WaiverError(f"waiver file {path} does not hold an object")
    return data


def _validate_scope(scope):
    """Exactly one of ``run_id`` / ``kickoff_sha256``, with a non-empty value."""
    if not isinstance(scope, dict) or len(scope) != 1:
        raise WaiverError("scope must name exactly one of run_id / kickoff_sha256")
    key = next(iter(scope))
    value = scope[key]
    if key not in _SCOPE_KEYS:
        raise WaiverError(
            f"scope key {key!r} is not one of {', '.join(_SCOPE_KEYS)}")
    if not isinstance(value, str) or not value.strip():
        raise WaiverError(f"scope {key!r} must be a non-empty string")
    return {key: value.strip()}


# ── signing (secure tier) ───────────────────────────────────────────────────


def _as_bytes(pem):
    return pem.encode("utf-8") if isinstance(pem, str) else pem


def _sign(record, sign_key_pem):
    """An Ed25519 ``{"alg", "sig"}`` block over the record minus ``signature``."""
    try:
        from cryptography.hazmat.primitives import serialization
    except Exception as exc:  # fallback-guard: allow: add() refuses rather than writing an unsigned record
        raise WaiverError(f"cannot sign: cryptography is not installed ({exc})") from exc
    try:
        key = serialization.load_pem_private_key(_as_bytes(sign_key_pem), password=None)
        raw = key.sign(_canonical(record))
    except WaiverError:
        raise
    except Exception as exc:
        raise WaiverError(f"cannot sign waiver: {exc}") from exc
    return {"alg": _SIGN_ALG, "sig": base64.b64encode(raw).decode("ascii")}


def require_signature(environ=None):
    """True when ``MO_WAIVER_REQUIRE_SIGNATURE`` selects the secure tier."""
    if environ is not None:
        raw = environ.get(REQUIRE_SIG_ENV)
    else:
        raw = context_env(REQUIRE_SIG_ENV)
    return knobs.flag(REQUIRE_SIG_ENV, raw, False)


def _load_approvers(home):
    """``(mapping, why)`` — approver name → PEM key(s); ``mapping`` None on error."""
    path = Path(home) / "config" / "waiver-approvers.yaml"
    if not path.is_file():
        return None, f"approver file missing: {path}"
    try:
        import yaml
    except Exception as exc:  # fallback-guard: allow: secure tier fails closed without PyYAML
        return None, f"cannot read approvers: PyYAML is not installed ({exc})"
    try:
        data = yaml.safe_load(path.read_text(encoding="utf-8"))
    except Exception as exc:  # fallback-guard: allow: an unreadable approver file rejects the waiver
        return None, f"approver file unreadable ({exc})"
    if not isinstance(data, dict):
        return None, "approver file is not a mapping of name -> public key"
    return data, ""


def _verify_signature(home, record):
    """``(ok, why)`` for the record's Ed25519 signature in the secure tier."""
    try:
        from cryptography.hazmat.primitives import serialization
    except Exception as exc:  # fallback-guard: allow: secure tier fails closed without cryptography
        return False, f"cryptography is not installed ({exc})"

    signature = record.get("signature")
    if (not isinstance(signature, dict)
            or signature.get("alg") != _SIGN_ALG
            or not signature.get("sig")):
        return False, "unsigned waiver in secure tier"

    approvers, why = _load_approvers(home)
    if approvers is None:
        return False, why

    name = record.get("approver")
    keys = approvers.get(name)
    if keys is None:
        return False, f"approver {name!r} is not listed in waiver-approvers.yaml"
    if isinstance(keys, str):
        keys = [keys]
    if not isinstance(keys, (list, tuple)) or not keys:
        return False, f"no public key listed for approver {name!r}"

    try:
        raw = base64.b64decode(str(signature["sig"]), validate=True)
    except Exception:  # fallback-guard: allow: an unparseable signature rejects the waiver
        return False, "signature is not valid base64"

    message = _canonical(record)
    for pem in keys:
        try:
            key = serialization.load_pem_public_key(_as_bytes(pem))
            key.verify(raw, message)
            return True, ""
        except Exception:  # fallback-guard: allow: try the approver's next listed key
            continue
    return False, f"signature does not verify for approver {name!r}"


# ── add / revoke / load ─────────────────────────────────────────────────────


def add(home, *, scope, level, approver, rationale, expires_at, remediation_due,
        owner=None, now=None, sign_key_pem=None):
    """Validate and persist a waiver record; return it.

    Refuses (raises :class:`WaiverError`) a scope that is not exactly one of
    ``run_id`` / ``kickoff_sha256``, a blank approver, a blank rationale, an
    ``expires_at`` that is not after ``now``, a missing ``remediation_due``, or a
    level outside :data:`mini_ork.verify.levels.LEVELS`.
    """
    scope = _validate_scope(scope)

    if not isinstance(level, str) or level not in LEVELS:
        raise WaiverError(
            f"unknown level {level!r}; expected one of {', '.join(LEVELS)}")
    approver = approver.strip() if isinstance(approver, str) else ""
    if not approver:
        raise WaiverError("approver is required")
    rationale = rationale.strip() if isinstance(rationale, str) else ""
    if not rationale:
        raise WaiverError("rationale is required")
    if not isinstance(remediation_due, str) or not remediation_due.strip():
        raise WaiverError("remediation_due is required")

    now_dt = _utc_now(now)
    expires_dt = _parse_ts(expires_at)
    if expires_dt <= now_dt:
        raise WaiverError(
            f"expires_at ({expires_at}) must be after now ({_iso(now_dt)})")

    record = {
        "schema": SCHEMA,
        "id": uuid.uuid4().hex[:12],
        "scope": scope,
        "level": level,
        "approver": approver,
        "rationale": rationale,
        "created_at": _iso(now_dt),
        "expires_at": _iso(expires_dt),
        "remediation_due": remediation_due.strip(),
        "owner": owner,
        "revoked_at": None,
        "signature": None,
    }
    if sign_key_pem is not None:
        record["signature"] = _sign(record, sign_key_pem)

    _write_json_atomic(_waivers_dir(home) / f"{record['id']}.json", record)
    return record


def revoke(home, waiver_id, *, now=None):
    """Stamp ``revoked_at`` on an existing waiver; :class:`WaiverError` if absent."""
    path = _waivers_dir(home) / f"{waiver_id}.json"
    if not path.is_file():
        raise WaiverError(f"no waiver with id {waiver_id!r}")
    record = _load_record(path)
    if not record.get("revoked_at"):
        record["revoked_at"] = _iso(_utc_now(now))
        _write_json_atomic(path, record)
    return record


def load_all_counted(home):
    """``(records, skipped)`` — readable records, and how many files were skipped."""
    records = []
    skipped = 0
    directory = _waivers_dir(home)
    if not directory.is_dir():
        return records, skipped
    for path in sorted(directory.glob("*.json")):
        try:
            record = _load_record(path)
        except WaiverError:
            skipped += 1
            print(f"[waivers] skipping unreadable waiver file {path}", file=sys.stderr)
            continue
        records.append(record)
    return records, skipped


def load_all(home):
    """Every readable waiver record under ``home``; unreadable files are skipped."""
    return load_all_counted(home)[0]


# ── matching ────────────────────────────────────────────────────────────────


def _scope_matches(scope, run_id, kickoff_sha256):
    """True when ``scope`` selects this run (run id, or a non-empty kickoff sha)."""
    if not isinstance(scope, dict):
        return False
    scoped_run = scope.get("run_id")
    if isinstance(scoped_run, str) and scoped_run and scoped_run == run_id:
        return True
    scoped_sha = scope.get("kickoff_sha256")
    return bool(
        isinstance(scoped_sha, str) and scoped_sha
        and kickoff_sha256 and scoped_sha == kickoff_sha256)


def _rejection(record, *, vector, required, now_dt, secure, home):
    """Why ``record`` does not cover its level, or ``""`` when it does."""
    if record.get("revoked_at"):
        return f"revoked at {record['revoked_at']}"
    try:
        expires = _parse_ts(record.get("expires_at"))
    except WaiverError as exc:
        return f"unreadable expires_at ({exc})"
    if now_dt >= expires:
        return f"expired at {record.get('expires_at')}"
    level = record.get("level")
    if level not in required:
        return f"level {level!r} is not required by this run"
    value = vector.get(level)
    if value not in WAIVABLE_VALUES:
        return f"level {level!r} is {value!r}, not waivable"
    if secure:
        ok, why = _verify_signature(home, record)
        if not ok:
            return why
    return ""


def valid_for(home, *, run_id, kickoff_sha256, vector, required, now=None,
              environ=None):
    """``(covering, rejected)`` waivers for this run and level vector.

    A waiver covers a level when its scope matches the run, it is not revoked,
    ``now < expires_at``, the level is in ``required``, ``vector[level]`` is in
    :data:`WAIVABLE_VALUES`, and (secure tier) its signature verifies. A waiver
    whose scope did not match is in neither list; one that matched but failed a
    rule goes to ``rejected`` with a ``why``.
    """
    now_dt = _utc_now(now)
    secure = require_signature(environ)
    required = list(required or [])
    vector = vector or {}
    covering = []
    rejected = []
    for record in load_all(home):
        if not _scope_matches(record.get("scope"), run_id, kickoff_sha256):
            continue
        why = _rejection(record, vector=vector, required=required, now_dt=now_dt,
                         secure=secure, home=home)
        if why:
            annotated = dict(record)
            annotated["why"] = why
            rejected.append(annotated)
        else:
            covering.append(record)
    return covering, rejected


def covers_all(home, *, run_id, kickoff_sha256, vector, required, now=None,
               environ=None):
    """``(covered, covering, rejected)``.

    ``covered`` is true only when EVERY required level whose value is not
    ``PROVEN``/``n/a`` is covered. An empty set of such levels is NOT covered:
    there is nothing a waiver could have approved, so the abstain must keep
    withholding (and levels.py never emits abstain with an empty required list).
    """
    required = list(required or [])
    vector = vector or {}
    covering, rejected = valid_for(
        home, run_id=run_id, kickoff_sha256=kickoff_sha256, vector=vector,
        required=required, now=now, environ=environ)
    unproven = [lvl for lvl in required if vector.get(lvl) not in (PROVEN, NA)]
    if not unproven:
        return False, covering, rejected
    covered_levels = {record.get("level") for record in covering}
    return all(lvl in covered_levels for lvl in unproven), covering, rejected


# ── CLI ─────────────────────────────────────────────────────────────────────


def _build_parser():
    parser = argparse.ArgumentParser(
        prog="python -m mini_ork.verify.waivers",
        description="Record, list and revoke level-vector waivers.")
    sub = parser.add_subparsers(dest="command", required=True)

    add_p = sub.add_parser("add", help="record a waiver")
    scope = add_p.add_mutually_exclusive_group(required=True)
    scope.add_argument("--run", dest="run_id", metavar="RUN",
                       help="scope the waiver to one run id")
    scope.add_argument("--kickoff-sha", dest="kickoff_sha", metavar="SHA",
                       help="scope the waiver to every run with this kickoff sha")
    add_p.add_argument("--level", required=True)
    add_p.add_argument("--approver", required=True)
    add_p.add_argument("--rationale", required=True)
    add_p.add_argument("--expires", required=True, metavar="ISO")
    add_p.add_argument("--remediation-due", required=True, metavar="ISO")
    add_p.add_argument("--owner", default=None)
    add_p.add_argument("--sign-key", default=None, metavar="PEM_FILE")

    list_p = sub.add_parser("list", help="list recorded waivers")
    list_p.add_argument("--json", action="store_true")

    revoke_p = sub.add_parser("revoke", help="revoke a waiver by id")
    revoke_p.add_argument("id")
    return parser


def main(argv=None):
    """``add`` / ``list`` / ``revoke``; exit 0 on success, 2 on any refusal."""
    args = _build_parser().parse_args(argv)
    home = context_env("MINI_ORK_HOME", ".mini-ork")
    try:
        if args.command == "add":
            scope = ({"run_id": args.run_id} if args.run_id
                     else {"kickoff_sha256": args.kickoff_sha})
            sign_key = (Path(args.sign_key).read_bytes()
                        if args.sign_key else None)
            record = add(home, scope=scope, level=args.level,
                         approver=args.approver, rationale=args.rationale,
                         expires_at=args.expires, remediation_due=args.remediation_due,
                         owner=args.owner, sign_key_pem=sign_key)
            print(record["id"])
            return 0
        if args.command == "list":
            records = load_all(home)
            if args.json:
                print(json.dumps(records, indent=1))
            else:
                for record in records:
                    state = "revoked" if record.get("revoked_at") else "active"
                    print(f"{record.get('id')}  {record.get('level')}  "
                          f"{state}  expires {record.get('expires_at')}  "
                          f"approver {record.get('approver')}")
            return 0
        record = revoke(home, args.id)
        print(f"revoked {record['id']}")
        return 0
    except WaiverError as exc:
        print(f"waivers: {exc}", file=sys.stderr)
        return 2
    except OSError as exc:
        print(f"waivers: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())

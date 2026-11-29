"""A tamper-evident, append-only ledger of run decisions.

Every run already leaves its verdict scattered across files: ``run-verdict.json``
(the executor's ``verdict`` / ``levels_decision`` / ``levels_ok``),
``verify-result.json``, ``review-verdict.json``, ``verifier-*.log``, and
``task_runs.status`` / ``task_runs.verdict`` in ``state.db``. None of that
proves later that a decision was not edited, or which evidence it rested on —
and it conflates two questions that deserve separate answers:

* *was the run proven?* — ``verdict: pass|fail`` from ``run-verdict.json``;
* *may its output be acted on?* — :data:`ADMIT` or :data:`DENY`.

The two disagree in practice: a run whose code change was withheld from publish
still ends ``verdict: fail`` with ``levels_decision: publish`` (66 of the last
400 runs in this repo). Recording only the first number, or only the status,
loses the distinction.

This module is the proof surface. It is a **pull-based** reader of state that
already exists: :func:`sync` walks terminal ``task_runs`` rows, writes one JSON
record per run into ``<home>/ledger/verdicts.jsonl`` (mode 0600, appended under
an ``fcntl.flock`` on ``<home>/ledger/.lock``), and each record carries

* the admission decision and the reasons for it,
* the evidence list it rested on, and

  - the ``proof_ref`` — a SHA-256 commitment to that evidence,

* ``prev_hash`` / ``record_hash`` — a hash chain, so editing, deleting or
  reordering a line is detectable by :func:`verify`,
* in the secure tier, an HMAC-SHA256 ``signature`` over ``record_hash``.

Two tiers, chosen by ``<home>/config/ledger.yaml`` (a missing file means
``simple``): the simple tier is the hash chain only and needs no secret; the
secure tier signs every record with ``MO_LEDGER_SIGNING_KEY`` and **fails
closed** — a missing key, or a secret chain that offers no at-rest protection,
raises :class:`LedgerConfigError` *before* anything is appended.

Ideas (not code) borrowed from QWED's Verification Context spec
(QWED-AI/qwed-verification, Apache-2.0): verdict ≠ admission, and every decision
carries a ``proof_ref``. See ``docs/operator/verdict-ledger.md``.
"""
from __future__ import annotations

import contextlib
import datetime as _dt
import fcntl
import hashlib
import hmac
import json
import os
import sqlite3
from pathlib import Path

from mini_ork import run_status
from mini_ork.sqlite_read import connect_readonly

__all__ = [
    "ADMIT",
    "DENY",
    "GENESIS_PREV_HASH",
    "LedgerConfigError",
    "admission",
    "ledger_path",
    "read_records",
    "sync",
    "verify",
]

#: The two admission decisions.
ADMIT = "ADMIT"
DENY = "DENY"

#: ``prev_hash`` of the first record: 64 zero hex characters.
GENESIS_PREV_HASH = "0" * 64

#: Evidence files larger than this are hashed in full and noted in the entry.
EVIDENCE_OVERSIZE_BYTES = 64 * 1024 * 1024

#: Exact-name evidence candidates, relative to a run dir.
_EVIDENCE_EXACT = (
    "run-verdict.json",
    "verdict.json",
    "verify-result.json",
    "review-verdict.json",
    "framework-edit.diff",
    "kickoff.md",
    "plan.json",
)

#: Glob evidence candidates (direct children of the run dir only).
_EVIDENCE_GLOBS = ("verifier-*.log", "verifier_*.json")

#: Tier names accepted in ``config/ledger.yaml``.
_TIERS = ("simple", "secure")

#: The vault / environment key that signs secure-tier records.
SIGNING_KEY = "MO_LEDGER_SIGNING_KEY"

_TIER_FILE = ("config", "ledger.yaml")
_LEDGER_DIR = "ledger"
_LEDGER_FILE = "verdicts.jsonl"
_LOCK_FILE = ".lock"
_RUNS_DIR = "runs"


class LedgerConfigError(RuntimeError):
    """A ledger configuration problem a person has to fix.

    Raised for an unreadable or unknown tier file, and — in the secure tier —
    for a missing signing key or an unprotected secret chain. It is raised
    before the ledger is opened for append, so a misconfigured vault leaves
    ``verdicts.jsonl`` untouched.
    """


# ── paths ────────────────────────────────────────────────────────────────────

def ledger_path(home) -> Path:
    """``<home>/ledger/verdicts.jsonl``."""
    return Path(home) / _LEDGER_DIR / _LEDGER_FILE


def _lock_path(home) -> Path:
    return Path(home) / _LEDGER_DIR / _LOCK_FILE


def _runs_dir(home) -> Path:
    return Path(home) / _RUNS_DIR


def _run_dir(home, run_id) -> Path:
    return _runs_dir(home) / str(run_id)


# ── canonical encoding ───────────────────────────────────────────────────────

def _canonical(obj) -> str:
    """The one canonical form: sorted keys, no whitespace, ASCII-safe."""
    return json.dumps(obj, sort_keys=True, separators=(",", ":"))


def _sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _hash_file(path: Path) -> tuple[str, int]:
    """(sha256 hex, size in bytes) — the file is read in full, never truncated."""
    digest = hashlib.sha256()
    size = 0
    with open(path, "rb") as handle:
        for chunk in iter(lambda: handle.read(1 << 20), b""):
            digest.update(chunk)
            size += len(chunk)
    return digest.hexdigest(), size


def _record_hash(record) -> str:
    """SHA-256 over the canonical JSON without ``record_hash`` / ``signature``."""
    stripped = {key: value for key, value in record.items()
                if key not in ("record_hash", "signature")}
    return _sha256_text(_canonical(stripped))


def _sign(key: str, record_hash: str) -> str:
    """HMAC-SHA256(key, record_hash) as lowercase hex."""
    return hmac.new(key.encode("utf-8"),
                    record_hash.encode("utf-8"),
                    hashlib.sha256).hexdigest()


def _utc_now_iso() -> str:
    return _dt.datetime.now(_dt.timezone.utc).isoformat()


# ── tier config + signing key ────────────────────────────────────────────────

def _load_tier(home) -> str:
    """``simple`` or ``secure`` from ``<home>/config/ledger.yaml``.

    A missing file means ``simple``: the laptop tier must work with no config.
    An unreadable file, a non-mapping document, or an unknown tier value is a
    :class:`LedgerConfigError` naming the file — silently falling back to
    ``simple`` there would drop the signature the operator asked for.
    """
    target = Path(home) / _TIER_FILE[0] / _TIER_FILE[1]
    if not target.is_file():
        return "simple"
    import yaml  # local import: keep this module's cold import light

    try:
        document = yaml.safe_load(target.read_text(encoding="utf-8"))
    except (OSError, yaml.YAMLError) as exc:
        raise LedgerConfigError(f"cannot read {target}: {exc}") from exc
    if document is None:
        document = {}
    if not isinstance(document, dict):
        raise LedgerConfigError(f"{target}: expected a mapping at the top level")
    tier = document.get("tier", "simple")
    if tier not in _TIERS:
        raise LedgerConfigError(
            f"unknown ledger tier {tier!r} in {target}; expected "
            "'simple' or 'secure'")
    return tier


def _vault_env():
    """The seam tests monkeypatch; the real chain resolves via the vault."""
    from mini_ork.dispatch.vault import vault_environment

    return vault_environment()


def _signing_key() -> str:
    """The secure tier's key, or a :class:`LedgerConfigError` — fail closed.

    Checked in the same order as ``eval_report._signing_key``: an unprotected
    chain is refused first (signing from it would be a false sense of
    protection), then the key must resolve through the vault seam.
    """
    env = _vault_env()
    gap = env.protection_gap() if hasattr(env, "protection_gap") else None
    if gap is not None:
        raise LedgerConfigError(
            "MO_LEDGER_SIGNING_KEY: the secure tier refuses to append while "
            f"the secret chain is unprotected — {gap}")
    key = env.get(SIGNING_KEY) if hasattr(env, "get") else None
    if not key:
        raise LedgerConfigError(
            "MO_LEDGER_SIGNING_KEY is required for the secure tier; set it in "
            "the vault config or the environment")
    return key


def _tier_and_key(home) -> tuple[str, str | None]:
    """Resolve the tier and (secure only) the key before any append happens."""
    tier = _load_tier(home)
    if tier == "secure":
        return tier, _signing_key()
    return tier, None


# ── evidence ─────────────────────────────────────────────────────────────────

def _evidence_paths(run_dir: Path) -> list[Path]:
    """Existing evidence files, sorted by their name relative to ``run_dir``."""
    found: dict[str, Path] = {}
    for name in _EVIDENCE_EXACT:
        candidate = run_dir / name
        if candidate.is_file():
            found[name] = candidate
    for pattern in _EVIDENCE_GLOBS:
        for candidate in run_dir.glob(pattern):
            if candidate.is_file():
                found[candidate.name] = candidate
    return [found[name] for name in sorted(found)]


def collect_evidence(run_dir) -> list[dict]:
    """``[{"path", "sha256"}, …]`` for the evidence files present in ``run_dir``.

    Paths are relative to the run dir, sorted, and every file is hashed in full
    — an oversize file is noted, never truncated, so the ``proof_ref`` still
    covers it.
    """
    run_dir = Path(run_dir)
    entries = []
    for path in _evidence_paths(run_dir):
        digest, size = _hash_file(path)
        entry = {"path": path.name, "sha256": digest}
        if size > EVIDENCE_OVERSIZE_BYTES:
            entry["note"] = "hashed in full; file exceeds the 64 MiB threshold"
        entries.append(entry)
    return entries


def proof_ref(evidence) -> str:
    """SHA-256 over the canonical JSON of the evidence list."""
    return _sha256_text(_canonical(evidence))


# ── admission ────────────────────────────────────────────────────────────────

def _load_run_verdict(run_dir: Path) -> dict | None:
    """The ``run-verdict.json`` mapping, or ``None`` when absent/unreadable."""
    path = run_dir / "run-verdict.json"
    if not path.is_file():
        return None
    try:
        document = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return document if isinstance(document, dict) else None


def admission(task_status, run_verdict) -> tuple[str, list[str]]:
    """The ADMIT/DENY decision and one reason per failed condition.

    ADMIT iff the run was published **and** its verdict is ``pass`` **and** the
    level vector did not refute **and** nothing marked it not-ok. Every other
    combination is DENY with a reason per failed condition, so a caller can say
    *why* it was withheld instead of printing a bare ``DENY``.
    """
    reasons: list[str] = []
    if task_status != "published":
        reasons.append(f"task_status {task_status!r} is not published")
    if run_verdict is None:
        reasons.append("no run verdict")
        return DENY, reasons

    verdict = run_verdict.get("verdict")
    levels_decision = run_verdict.get("levels_decision")
    levels_ok = run_verdict.get("levels_ok")
    if verdict != "pass":
        reasons.append(
            f"verdict {verdict} with levels_decision {levels_decision}")
    if levels_decision == "refute":
        reasons.append(f"levels_decision refute with verdict {verdict}")
    if levels_ok is False:
        reasons.append(f"levels_ok false with verdict {verdict}")
    return (ADMIT if not reasons else DENY), reasons


# ── records ──────────────────────────────────────────────────────────────────

def _build_record(*, seq: int, prev_hash: str, row, run_dir: Path,
                  signature_key: str | None) -> dict:
    run_verdict = _load_run_verdict(run_dir)
    verdict = run_verdict.get("verdict") if run_verdict else None
    levels_decision = (run_verdict.get("levels_decision")
                       if run_verdict else None)
    levels_ok = run_verdict.get("levels_ok") if run_verdict else None
    decision, reasons = admission(row["status"], run_verdict)
    evidence = collect_evidence(run_dir)

    record = {
        "seq": seq,
        "run_id": row["id"],
        "recipe": row["recipe"],
        "task_status": row["status"],
        "reviewer_verdict": row["verdict"],
        "verdict": verdict,
        "levels_decision": levels_decision,
        "levels_ok": levels_ok,
        "admission": decision,
        "admission_reasons": reasons,
        "evidence": evidence,
        "proof_ref": proof_ref(evidence),
        "recorded_at": _utc_now_iso(),
        "prev_hash": prev_hash,
    }
    record["record_hash"] = _record_hash(record)
    if signature_key is not None:
        record["signature"] = _sign(signature_key, record["record_hash"])
    return record


# ── ledger I/O ───────────────────────────────────────────────────────────────

def read_records(home) -> list[dict]:
    """Every record in the ledger, in file order.

    A malformed JSON line becomes ``None`` so callers that index by position
    (notably :func:`verify`) keep the line numbers honest; blank lines are
    ignored.
    """
    path = ledger_path(home)
    if not path.is_file():
        return []
    records: list[dict] = []
    try:
        text = path.read_text(encoding="utf-8")
    except OSError:
        return []
    for line in text.splitlines():
        if not line.strip():
            continue
        try:
            records.append(json.loads(line))
        except ValueError:
            records.append(None)
    return records


@contextlib.contextmanager
def _ledger_lock(home):
    """Exclusive ``fcntl.flock`` on ``<home>/ledger/.lock``.

    The lock is taken for the read-tail → build → append sequence, so two
    concurrent ``sync`` invocations cannot both compute the same ``seq`` and
    ``prev_hash`` and fork the chain.
    """
    directory = Path(home) / _LEDGER_DIR
    directory.mkdir(parents=True, exist_ok=True)
    lock_path = _lock_path(home)
    fd = os.open(os.fspath(lock_path), os.O_CREAT | os.O_RDWR, 0o600)
    try:
        os.chmod(lock_path, 0o600)
        fcntl.flock(fd, fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(fd, fcntl.LOCK_UN)
    finally:
        os.close(fd)


def _append_records(home, records) -> None:
    """Append records as one JSON line each, under the ledger lock."""
    directory = Path(home) / _LEDGER_DIR
    directory.mkdir(parents=True, exist_ok=True)
    path = ledger_path(home)
    with open(path, "a", encoding="utf-8") as handle:
        for record in records:
            handle.write(json.dumps(record) + "\n")
    os.chmod(path, 0o600)


def _last_record(records) -> dict | None:
    """The last well-formed record, or ``None`` for an empty/fresh ledger."""
    for record in reversed(records):
        if isinstance(record, dict) and isinstance(record.get("seq"), int):
            return record
    return None


# ── sync ─────────────────────────────────────────────────────────────────────

def _terminal_rows(db_path) -> list[dict]:
    """Terminal ``task_runs`` rows, ordered by ``ended_at`` (else ``created_at``).

    The connection is read-only (:func:`mini_ork.sqlite_read.connect_readonly`):
    ``sync`` never writes state.db, the run dirs, or the executor's path.
    """
    statuses = tuple(sorted(run_status.TERMINAL))
    placeholders = ",".join("?" for _ in statuses)
    con = connect_readonly(db_path)
    try:
        con.row_factory = sqlite3.Row
        rows = con.execute(
            "SELECT id, recipe, status, verdict, created_at, ended_at"
            " FROM task_runs"
            f" WHERE status IN ({placeholders})",
            statuses,
        ).fetchall()
    finally:
        con.close()

    def _order(row):
        ended = row["ended_at"]
        created = row["created_at"]
        # "ended_at order with created_at as the fallback" — a row that never
        # recorded an end time sorts by when it was created instead.
        return (ended if ended is not None else created, created, row["id"])

    return sorted(rows, key=_order)


def sync(home, *, db_path=None, limit=None) -> list[str]:
    """Append a record for each new terminal run; return the run ids appended.

    A run is recordable when it is terminal, has a run dir under
    ``<home>/runs/<run_id>``, and is not already in the ledger. Idempotent: a
    second call appends nothing. ``limit`` caps how many new records one call
    writes (the CLI's ``--limit``), and ``db_path`` overrides
    ``<home>/state.db``.

    The tier and — in the secure tier — the signing key are resolved before the
    ledger is touched, so a misconfigured vault raises
    :class:`LedgerConfigError` and appends nothing.
    """
    home = Path(home)
    _tier, signing_key = _tier_and_key(home)

    db = Path(db_path) if db_path is not None else home / "state.db"
    rows = _terminal_rows(db)
    if not rows:
        return []

    runs_dir = _runs_dir(home)
    appended: list[str] = []
    with _ledger_lock(home):
        current = read_records(home)
        last = _last_record(current)
        existing = {
            record.get("run_id")
            for record in current
            if isinstance(record, dict)
        }
        seq = (last["seq"] + 1) if last else 1
        prev_hash = last["record_hash"] if last else GENESIS_PREV_HASH

        new_records: list[dict] = []
        for row in rows:
            run_id = row["id"]
            if run_id in existing:
                continue
            run_dir = runs_dir / str(run_id)
            if not run_dir.is_dir():
                continue
            if limit is not None and len(new_records) >= limit:
                break
            record = _build_record(
                seq=seq,
                prev_hash=prev_hash,
                row=row,
                run_dir=run_dir,
                signature_key=signing_key,
            )
            new_records.append(record)
            appended.append(run_id)
            seq += 1
            prev_hash = record["record_hash"]

        if new_records:
            _append_records(home, new_records)
    return appended


# ── verify ───────────────────────────────────────────────────────────────────

def _check_evidence(home, record, position, bad) -> None:
    run_dir = _run_dir(home, record.get("run_id"))
    for entry in record.get("evidence") or []:
        if not isinstance(entry, dict):
            continue
        relative = entry.get("path")
        expected = entry.get("sha256")
        path = run_dir / str(relative)
        if not path.is_file():
            bad(position, f"record {position}: evidence {relative} is missing")
            continue
        actual, _size = _hash_file(path)
        if actual != expected:
            bad(position, f"record {position}: evidence {relative} has changed")


def verify(home, *, check_evidence: bool = False) -> dict:
    """Re-read the ledger from disk and check the whole chain.

    Checks, in order: ``seq`` continuity, each ``prev_hash`` link, each
    ``record_hash`` recomputed from the record's own content, each signature in
    the secure tier, and — when ``check_evidence`` is set — each evidence
    file's current SHA-256.

    Returns ``{"ok", "records", "first_bad_seq", "problems"}``. ``first_bad_seq``
    is the 1-based position of the first broken record (``None`` when clean);
    ``records`` is the parsed ledger.
    """
    home = Path(home)
    records = read_records(home)

    tier = _load_tier(home)
    signing_key = _signing_key() if tier == "secure" else None

    problems: list[str] = []
    first_bad_seq: int | None = None

    def bad(position: int, message: str) -> None:
        nonlocal first_bad_seq
        if first_bad_seq is None:
            first_bad_seq = position
        problems.append(message)

    prev_hash = GENESIS_PREV_HASH
    for position, record in enumerate(records, start=1):
        if not isinstance(record, dict):
            bad(position, f"record {position}: not a JSON object")
            continue

        seq = record.get("seq")
        if seq != position:
            bad(position, f"record {position}: seq {seq!r} is not {position}")

        if record.get("prev_hash") != prev_hash:
            bad(position,
                f"record {position}: prev_hash does not link to the previous record")

        stored_hash = record.get("record_hash")
        if stored_hash != _record_hash(record):
            bad(position,
                f"record {position}: record_hash does not match its content")

        if signing_key is not None:
            signature = record.get("signature")
            if not signature:
                bad(position, f"record {position}: missing signature")
            elif not hmac.compare_digest(
                    str(signature), _sign(signing_key, str(stored_hash))):
                bad(position,
                    f"record {position}: signature does not match record_hash")

        prev_hash = stored_hash
        if check_evidence:
            _check_evidence(home, record, position, bad)

    return {
        "ok": not problems,
        "records": records,
        "first_bad_seq": first_bad_seq,
        "problems": problems,
    }

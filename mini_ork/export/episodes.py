"""Build ``mini-ork.episodes/v1`` records from a run's stored evidence.

One record per run: the task-row header, the run-dir artifacts that make the
run intelligible (goal, diff, per-node transcripts), the verifier evidence the
learning loop already uses (:func:`reward_audit.classify_run`), and a
three-state label. A record is redacted with the same rules ``mini-ork
publish`` uses and then re-scanned; a run with a surviving secret is refused,
never written.

Everything here is read-only over the run database and the run directories.
The reusable readers live in :mod:`mini_ork.publish.bundle` and
:mod:`mini_ork.learning.reward_audit`; this module calls them, it does not
re-implement them.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import sqlite3
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from ..learning.reward_audit import classify_run, pre_vacuous_pass
from ..publish.bundle import (
    _VERDICT_MAP,
    _normalise_message,
    _read_transcript,
    _read_verdict_run_dir,
)
from ..publish.redact import redact_value, scan_for_secrets_obj
from ..sqlite_read import connect_readonly
from ..version import __version__

__all__ = ["SCHEMA", "build_record", "export_episodes"]

SCHEMA = "mini-ork.episodes/v1"

# Caps are clipping boundaries, never drop decisions: a too-long value is
# truncated with a marked suffix so a consumer can see it was shortened.
# The shared normaliser (``bundle._normalise_message``) defaults to
# ``bundle.MAX_MESSAGE_CHARS`` (4 000), the share-page excerpt size. A
# training input is the whole recipe prompt, so the exporter passes its own
# higher ``MAX_MESSAGE_CHARS`` (20 000) through ``max_chars`` instead — see
# docs/TRACEOTTER.md "Caps and redaction".
MAX_MESSAGE_CHARS = 20_000
MAX_NODE_BYTES = 4 * 1024 * 1024
MAX_RECORD_BYTES = 12 * 1024 * 1024
MAX_DIFF_CHARS = 200_000

_CLIPPED = "\n[clipped]"
_PASS_VERDICTS = frozenset({"pass"})
_FAIL_VERDICTS = frozenset({"fail", "failed"})

# A probe-scorer arm runs under a copied recipe named
# ``<recipe>__probe_<pid>_<idx>`` (see ``learning/probe_scorer.py``). These are
# measurement runs on frozen probe kickoffs, not user tasks, so the export
# excludes them unless asked otherwise.
_PROBE_RECIPE_RE = re.compile(r"__probe_\d+_\d+$")
_PROBE_SKIP_REASON = "probe-scorer arm (measurement run)"


# ── small readers ───────────────────────────────────────────────────────────

def _iso(ts: Any) -> str | None:
    """Epoch seconds → an ISO-8601 UTC stamp, or ``None`` when unrecorded."""
    if ts is None:
        return None
    try:
        value = float(ts)
    except (TypeError, ValueError):
        return None
    return datetime.fromtimestamp(value, tz=timezone.utc).isoformat().replace(
        "+00:00", "Z"
    )


def _now_iso() -> str:
    return datetime.now(tz=timezone.utc).isoformat().replace("+00:00", "Z")


def _clip_text(text: str, limit: int) -> str:
    return text if len(text) <= limit else text[:limit] + _CLIPPED


def _read_json_file(path: Path) -> dict[str, Any]:
    try:
        data = json.loads(path.read_text(encoding="utf-8", errors="replace"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def _read_text_file(path: Path) -> str:
    try:
        return path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return ""


# ── transcripts ─────────────────────────────────────────────────────────────

def _cap_message(message: dict[str, Any]) -> dict[str, Any] | None:
    """Drop ``thinking`` blocks and clip every long text body.

    ``bundle._normalise_message`` emits a placeholder
    ``{"type": "thinking", "text": ""}`` for each raw thinking block; the
    v1 contract is the normalised shape *without* thinking, so those are
    removed here (this runs on both the session and the sidecar paths). A
    message whose only blocks were thinking blocks has nothing left and is
    dropped entirely — ``None``.
    """
    blocks: list[dict[str, Any]] = []
    for block in message.get("blocks") or []:
        if not isinstance(block, dict) or block.get("type") == "thinking":
            continue
        capped = dict(block)
        if capped.get("type") in ("text", "tool_result"):
            text = capped.get("text")
            if isinstance(text, str):
                capped["text"] = _clip_text(text, MAX_MESSAGE_CHARS)
        blocks.append(capped)
    if not blocks:
        return None
    out = dict(message)
    out["blocks"] = blocks
    return out


def _node_session_id(run_dir: Path, node_id: str) -> str | None:
    """The node's Claude Code session id, or ``None`` when there is none.

    The id is the stripped contents of ``.sessions/<node_id>.session``. An empty
    node id (which would otherwise read ``.sessions/.session``), a missing
    pointer and a blank pointer all yield ``None``.
    """
    if not node_id:
        return None
    session_id = _read_text_file(run_dir / ".sessions" / f"{node_id}.session").strip()
    return session_id or None


def _session_transcript(run_dir: Path, node_id: str) -> list[dict[str, Any]] | None:
    """The node's full Claude Code session, or ``None`` when there is none.

    The session id lives in ``.sessions/<node_id>.session``; the transcript is
    ``sessions/<session_id>.jsonl``. It is preferred over the live sidecar
    because its first user message is the run prompt.
    """
    session_id = _node_session_id(run_dir, node_id)
    if not session_id:
        return None
    path = run_dir / "sessions" / f"{session_id}.jsonl"
    if not path.is_file():
        return None

    messages: list[dict[str, Any]] = []
    used = 0
    try:
        fh = path.open(encoding="utf-8", errors="replace")
    except OSError:
        return None
    with fh:
        for line in fh:
            line = line.strip()
            if not line:
                continue
            try:
                row = json.loads(line)
            except ValueError:
                continue
            message = _normalise_message(row, max_chars=MAX_MESSAGE_CHARS)
            if message is None:
                continue
            message = _cap_message(message)
            if message is None:
                continue
            size = len(json.dumps(message, ensure_ascii=False).encode("utf-8"))
            if used + size > MAX_NODE_BYTES:
                messages.append({
                    "role": "notice",
                    "blocks": [{
                        "type": "text",
                        "text": f"[transcript truncated at {MAX_NODE_BYTES} bytes]",
                    }],
                })
                break
            used += size
            messages.append(message)
    return messages


def _node_transcript(run_dir: Path, node_id: str) -> list[dict[str, Any]]:
    """Session first, then the live/stream sidecar, then nothing."""
    session = _session_transcript(run_dir, node_id)
    if session is not None:
        return session
    if node_id:
        for kind in ("live", "stream"):
            path = run_dir / f"agent-{node_id}.{kind}.jsonl"
            if not path.is_file():
                continue
            messages, _, _ = _read_transcript(
                path, MAX_NODE_BYTES, max_chars=MAX_MESSAGE_CHARS
            )
            capped: list[dict[str, Any]] = []
            for message in messages:
                kept = _cap_message(message)
                if kept is not None:
                    capped.append(kept)
            return capped
    return []


# ── record assembly ─────────────────────────────────────────────────────────

def _run_row(con: sqlite3.Connection, run_id: str):
    return con.execute(
        "SELECT id, task_class, recipe, status, verdict, created_at, ended_at "
        "FROM task_runs WHERE id=?",
        (run_id,),
    ).fetchone()


def _nodes(con: sqlite3.Connection, run_id: str, run_dir: Path) -> list[dict[str, Any]]:
    rows = con.execute(
        "SELECT agent_version_id, verifier_output, status, reward_g, "
        "reward_source, process_reward FROM execution_traces "
        "WHERE run_id=? ORDER BY rowid",
        (run_id,),
    ).fetchall()
    nodes: list[dict[str, Any]] = []
    index: dict[Any, int] = {}
    for lane, raw_verifier_output, status, reward_g, reward_source, process_reward in rows:
        try:
            output = json.loads(raw_verifier_output) if raw_verifier_output else {}
        except (TypeError, ValueError):
            output = {}
        if not isinstance(output, dict):
            output = {}
        node_id = output.get("node_id")
        # A retried node has one row per attempt but a single transcript:
        # keep one entry per node, carrying the latest attempt's row.
        key = node_id or output.get("node_type") or lane
        if key in index:
            nodes[index[key]].update({"lane": lane, "status": status, "reward_g": reward_g,
                                      "reward_source": reward_source,
                                      "process_reward": process_reward})
            continue
        index[key] = len(nodes)
        nodes.append({
            "node_id": node_id,
            "node_type": output.get("node_type"),
            "lane": lane,
            "status": status,
            "reward_g": reward_g,
            "reward_source": reward_source,
            "process_reward": process_reward,
            "session_id": _node_session_id(run_dir, node_id or ""),
            "transcript": _node_transcript(run_dir, node_id or ""),
        })
    return nodes


def _verifiers(con: sqlite3.Connection, run_id: str) -> list[dict[str, Any]]:
    rows = con.execute(
        "SELECT verifier_name, verdict, confidence, created_at "
        "FROM verifier_results WHERE run_id=? ORDER BY created_at, result_id",
        (run_id,),
    ).fetchall()
    verifiers: list[dict[str, Any]] = []
    for name, verdict, confidence, created_at in rows:
        if pre_vacuous_pass(name, verdict, created_at):
            continue
        verifiers.append({
            "name": name,
            "verdict": verdict,
            "confidence": confidence,
        })
    return verifiers


def _cost(con: sqlite3.Connection, run_id: str) -> tuple[float, int, int]:
    row = con.execute(
        "SELECT COALESCE(SUM(cost_usd), 0), COALESCE(SUM(input_tokens), 0), "
        "COALESCE(SUM(output_tokens), 0) FROM llm_calls WHERE run_id=?",
        (run_id,),
    ).fetchone()
    cost, tokens_in, tokens_out = row if row else (0, 0, 0)
    return round(float(cost or 0), 9), int(tokens_in or 0), int(tokens_out or 0)


def _verdict_word(raw: dict[str, Any]) -> Any:
    """``pass`` / ``fail`` for every spelling the runtime writes, else the raw value.

    A recipe-owned ``verdict.json`` may carry only ``{"pass": true}``, and the
    runtime also writes ``passed``, ``approved``, ``failed`` and others; the
    publish page's ``_VERDICT_MAP`` already names them.
    """
    value = raw.get("verdict")
    if value is None and isinstance(raw.get("pass"), bool):
        return "pass" if raw["pass"] else "fail"
    if value is None:
        return None
    mapped = _VERDICT_MAP.get(str(value).strip().lower())
    return {"PROVEN": "pass", "REFUTED": "fail"}.get(mapped, value)


def _run_verdict(run_dir: Path) -> dict[str, Any]:
    raw = _read_verdict_run_dir(run_dir)
    return {
        "verdict": _verdict_word(raw),
        "levels": raw.get("levels") or {},
        "levels_ok": raw.get("levels_ok"),
    }


def _label(evidence: str, run_verdict: dict[str, Any]) -> dict[str, Any]:
    """Three-state label. ``imitate`` is fail-closed: all three conditions."""
    verdict = run_verdict.get("verdict")
    levels_ok = run_verdict.get("levels_ok")
    normalised = str(verdict).strip().lower() if verdict is not None else ""
    is_pass = normalised in _PASS_VERDICTS
    is_fail = normalised in _FAIL_VERDICTS

    if evidence == "backed" and is_pass and levels_ok is True:
        return {
            "imitate": True,
            "negative": False,
            "reason": "backed evidence, passing verdict, level vector held",
        }
    if evidence == "contradicted" or is_fail:
        if evidence == "contradicted":
            reason = "evidence is contradicted"
        else:
            reason = f"run verdict is {verdict!r}, not a pass"
        return {"imitate": False, "negative": True, "reason": reason}

    if evidence != "backed":
        reason = f"evidence is {evidence}, not backed"
    elif not is_pass:
        reason = f"run verdict is {verdict!r}, not a pass"
    elif levels_ok is not True:
        reason = f"level vector did not hold (levels_ok={levels_ok!r})"
    else:
        reason = "label inputs were incomplete"
    return {"imitate": False, "negative": False, "reason": reason}


def _profile(run_dir: Path) -> dict[str, Any]:
    return _read_json_file(run_dir / "run_profile.json")


def _goal(profile: dict[str, Any], run_dir: Path) -> str:
    goal = profile.get("user_goal")
    if isinstance(goal, str) and goal.strip():
        return goal
    return _read_text_file(run_dir / "kickoff.md")[:2000]


def _success_criteria(profile: dict[str, Any]) -> list[Any]:
    criteria = profile.get("success_criteria")
    return list(criteria) if isinstance(criteria, list) else []


def _target_repo(profile: dict[str, Any]) -> str | None:
    """The repository name, never a full path.

    A self-edit run targets a worktree
    (``…/mini-ork-worktrees/<slug>``), so its basename is the slug, not the
    repo. Under that layout the real name is the directory that contains
    ``roots.home`` (``…/mini-ork/.mini-ork`` → ``mini-ork``). Every other
    layout falls back to the basename of ``roots.target``.
    """
    roots = profile.get("roots")
    target = roots.get("target") if isinstance(roots, dict) else None
    if not isinstance(target, str) or not target.strip():
        return None
    target_path = target.rstrip("/")
    if os.path.basename(os.path.dirname(target_path)).endswith("-worktrees"):
        home = roots.get("home")
        if isinstance(home, str) and home.strip():
            home_path = home.rstrip("/")
            if os.path.basename(home_path) == ".mini-ork":
                repo = os.path.basename(os.path.dirname(home_path))
                if repo:
                    return repo
    return os.path.basename(target_path) or None


def _diff(run_dir: Path) -> str:
    for name in ("framework-edit.diff", "review-diff.patch"):
        path = run_dir / name
        if path.is_file():
            return _clip_text(_read_text_file(path), MAX_DIFF_CHARS)
    return ""


def _probe(recipe: Any) -> dict[str, Any] | None:
    """``{"base_recipe": ...}`` for a probe-scorer arm recipe, else ``None``."""
    if not isinstance(recipe, str):
        return None
    match = _PROBE_RECIPE_RE.search(recipe)
    if match is None:
        return None
    return {"base_recipe": recipe[: match.start()]}


def _record_size(record: dict[str, Any]) -> int:
    return len(json.dumps(record, ensure_ascii=False).encode("utf-8"))


def _enforce_record_cap(record: dict[str, Any]) -> dict[str, Any]:
    """Clip a record under :data:`MAX_RECORD_BYTES`; never drop the record."""
    if _record_size(record) <= MAX_RECORD_BYTES:
        return record
    while _record_size(record) > MAX_RECORD_BYTES and record.get("diff"):
        diff = record["diff"].removesuffix(_CLIPPED)
        if len(diff) <= 1_000:
            record["diff"] = _CLIPPED.lstrip()
            break
        record["diff"] = diff[: len(diff) // 2] + _CLIPPED
    for node in reversed(record.get("nodes") or []):
        transcript = node.get("transcript") or []
        dropped = 0
        while transcript and _record_size(record) > MAX_RECORD_BYTES:
            transcript.pop()
            dropped += 1
        if dropped:
            transcript.append({"role": "notice", "blocks": [{
                "type": "text",
                "text": f"[{dropped} message(s) dropped to fit {MAX_RECORD_BYTES} bytes]"}]})
        if _record_size(record) <= MAX_RECORD_BYTES:
            break
    return record


def build_record(
    con: sqlite3.Connection, run_id: Any, run_dir: str | os.PathLike
) -> dict[str, Any] | None:
    """Build one unredacted ``mini-ork.episodes/v1`` record.

    Returns ``None`` when *run_id* has no ``task_runs`` row — the caller records
    that as a skip rather than inventing a run.
    """
    run_key = str(run_id)
    row = _run_row(con, run_key)
    if row is None:
        return None
    (stored_id, task_class, recipe, status, verdict,
     created_at, ended_at) = row
    run_path = Path(run_dir)
    profile = _profile(run_path)
    run_verdict = _run_verdict(run_path)
    evidence = classify_run(con, stored_id)
    cost_usd, input_tokens, output_tokens = _cost(con, stored_id)

    record: dict[str, Any] = {
        "schema": SCHEMA,
        "run_id": stored_id,
        "recipe": recipe,
        "probe": _probe(recipe),
        "task_class": task_class,
        "status": status,
        "verdict": verdict,
        "created_at": _iso(created_at),
        "ended_at": _iso(ended_at),
        "goal": _goal(profile, run_path),
        "success_criteria": _success_criteria(profile),
        "target_repo": _target_repo(profile),
        "run_verdict": run_verdict,
        "evidence": evidence,
        "verifiers": _verifiers(con, stored_id),
        "cost_usd": cost_usd,
        "input_tokens": input_tokens,
        "output_tokens": output_tokens,
        "nodes": _nodes(con, stored_id, run_path),
        "diff": _diff(run_path),
        "label": _label(evidence, run_verdict),
    }
    return _enforce_record_cap(record)


# ── selection + export ──────────────────────────────────────────────────────

def _select_run_ids(
    con: sqlite3.Connection,
    run_ids: list[str] | None,
    since: float | None,
    task_class: str | None,
    limit: int | None,
) -> list[str]:
    if run_ids:
        selected: list[str] = []
        for run_id in run_ids:
            key = str(run_id)
            if key not in selected:
                selected.append(key)
        return selected[:limit] if limit else selected

    sql = "SELECT id FROM task_runs"
    clauses: list[str] = []
    params: list[Any] = []
    if since is not None:
        clauses.append("created_at >= ?")
        params.append(since)
    if task_class:
        clauses.append("task_class = ?")
        params.append(task_class)
    if clauses:
        sql += " WHERE " + " AND ".join(clauses)
    sql += " ORDER BY created_at DESC, id DESC"
    if limit:
        sql += " LIMIT ?"
        params.append(int(limit))
    return [str(row[0]) for row in con.execute(sql, params).fetchall()]


def export_episodes(
    db_path: str | os.PathLike,
    runs_dir: str | os.PathLike,
    out_path: str | os.PathLike,
    *,
    run_ids: list[str] | None = None,
    since: float | None = None,
    task_class: str | None = None,
    limit: int | None = None,
    repos_allow: list[str] | None = None,
    private: bool = False,
    include_probes: bool = False,
) -> dict[str, Any]:
    """Export selected runs to *out_path* and write the manifest beside it.

    Returns the manifest. A run that cannot be built (no run dir, no task row)
    is skipped; a run whose redacted record still trips the secret scanner is
    refused. Neither aborts the export — an explicit export request with one
    refused run still writes every other record.

    ``repos_allow`` is the secure tier's target-repo allowlist: when it is not
    ``None``, a run whose record ``target_repo`` is outside it is skipped with
    reason ``"target repo not allowlisted"``. ``private`` creates any missing
    output directory components ``0o700`` (never touching a directory that
    already exists) and writes the export and manifest files ``0o600`` from
    creation. With the defaults (``None`` / ``False``) the simple tier's
    behaviour is unchanged.

    ``include_probes`` defaults to ``False``: a probe-scorer arm (a recipe named
    ``<recipe>__probe_<pid>_<idx>``) is a measurement run, so it is skipped with
    reason ``"probe-scorer arm (measurement run)"``. Set it ``True`` to export
    those runs with their ``probe`` field.
    """
    runs_root = Path(runs_dir)
    out = Path(out_path)
    con = connect_readonly(db_path)
    refused: list[dict[str, Any]] = []
    skipped: list[dict[str, Any]] = []
    label_counts = {"imitate": 0, "negative": 0, "unlabelled": 0}
    exported = 0
    digest = hashlib.sha256()

    # Stream one JSON line at a time so an unfiltered export over the live DB
    # never holds every record (up to 12 MB each) in memory. The temp file
    # keeps "all records or none" for the final artifact.
    if private:
        # ``mkdir``'s mode is masked by the umask; chmod only the directories
        # this call creates. A pre-existing directory (``~``, an output root
        # shared with another tool) keeps its mode.
        missing: list[Path] = []
        cursor = out.parent
        while not cursor.exists() and str(cursor) not in ("", "."):
            missing.append(cursor)
            cursor = cursor.parent
        out.parent.mkdir(parents=True, exist_ok=True)
        for directory in missing:
            os.chmod(directory, 0o700)
    else:
        out.parent.mkdir(parents=True, exist_ok=True)
    tmp = out.with_name(out.name + ".tmp")
    try:
        candidates = _select_run_ids(con, run_ids, since, task_class, limit)
        try:
            # ``O_CREAT`` with an explicit 0o600 for private mode: the file is
            # never briefly world-readable the way a post-hoc chmod leaves it.
            fd = os.open(
                tmp,
                os.O_WRONLY | os.O_CREAT | os.O_TRUNC,
                0o600 if private else 0o666,
            )
            if private:
                os.fchmod(fd, 0o600)
            with os.fdopen(fd, "wb") as fh:
                for run_id in candidates:
                    run_dir = runs_root / run_id
                    if not run_dir.is_dir():
                        skipped.append({
                            "run_id": run_id,
                            "reason": "no run dir under the runs root",
                        })
                        continue
                    record = build_record(con, run_id, run_dir)
                    if record is None:
                        skipped.append({
                            "run_id": run_id,
                            "reason": "no task_runs row for this run",
                        })
                        continue
                    if record.get("probe") is not None and not include_probes:
                        skipped.append({
                            "run_id": run_id,
                            "reason": _PROBE_SKIP_REASON,
                        })
                        continue
                    if repos_allow is not None and record.get("target_repo") not in repos_allow:
                        skipped.append({
                            "run_id": run_id,
                            "reason": "target repo not allowlisted",
                        })
                        continue
                    cleaned = redact_value(record)
                    rules = scan_for_secrets_obj(cleaned)
                    if rules:
                        refused.append({"run_id": run_id, "rules": rules})
                        continue
                    line = (
                        json.dumps(cleaned, ensure_ascii=False) + "\n"
                    ).encode("utf-8")
                    fh.write(line)
                    digest.update(line)
                    exported += 1
                    label = cleaned.get("label") or {}
                    if label.get("imitate"):
                        label_counts["imitate"] += 1
                    elif label.get("negative"):
                        label_counts["negative"] += 1
                    else:
                        label_counts["unlabelled"] += 1
            os.replace(tmp, out)
        except BaseException:
            tmp.unlink(missing_ok=True)
            raise
    finally:
        con.close()

    manifest = {
        "schema": SCHEMA,
        "producer": {
            "name": "mini-ork",
            "version": __version__,
            "url": "https://github.com/SourceShift/mini-ork",
        },
        "created_at": _now_iso(),
        "out": str(out),
        "sha256": digest.hexdigest(),
        "runs_considered": len(candidates),
        "exported": exported,
        "label_counts": label_counts,
        "refused": refused,
        "skipped": skipped,
    }
    # The manifest travels with the JSONL, so the same path-rewriting rules
    # apply: ``out`` and a skip reason must not carry ``/Users/<name>/``.
    manifest = redact_value(manifest)
    manifest_path = Path(str(out) + ".manifest.json")
    payload = json.dumps(manifest, ensure_ascii=False, indent=2) + "\n"
    if private:
        fd = os.open(manifest_path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(payload)
        # ``os.replace`` carries the temp file's mode across; be explicit.
        os.chmod(out, 0o600)
    else:
        manifest_path.write_text(payload, encoding="utf-8")
    return manifest

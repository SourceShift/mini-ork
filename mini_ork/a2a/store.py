"""The A2A task store: per-key ownership of launched runs.

``<home>/a2a/tasks.json`` maps a task id (which is a run id) to::

    {"key_id", "context_id", "skill", "created_at", "cancel_requested": bool}

Writes go through a same-directory temp file and :func:`os.replace`, so a
reader never observes a half-written file, and take an ``fcntl.flock`` so two
concurrent requests cannot lose an entry. The file is mode ``0o600``: it maps
API-key ids to the runs they own, which is not the kind of thing to leave
world-readable.

Reads are deliberately forgiving: a missing, unreadable or corrupt store is an
empty store, not a 500. The route then answers "task not found" — the same
answer a missing id gets — so a damaged file cannot break the endpoint and
cannot leak a traceback.
"""

from __future__ import annotations

import contextlib
import json
import os
import tempfile
from pathlib import Path
from typing import Iterator

__all__ = [
    "append_answer_event",
    "get_entry",
    "mutate_entry",
    "put_entry",
    "read_store",
    "set_cancel_requested",
    "store_path",
]


def store_path(home: Path) -> Path:
    return Path(home) / "a2a" / "tasks.json"


def _lock_path(home: Path) -> Path:
    return Path(home) / "a2a" / "tasks.json.lock"


@contextlib.contextmanager
def _write_lock(home: Path) -> Iterator[None]:
    """Serialise store writers with ``fcntl.flock`` (skipped off POSIX)."""
    directory = Path(home) / "a2a"
    directory.mkdir(parents=True, exist_ok=True)
    try:
        import fcntl
    except ImportError:  # pragma: no cover - non-POSIX placement
        yield
        return
    fd = os.open(_lock_path(home), os.O_CREAT | os.O_RDWR, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        yield
    finally:
        with contextlib.suppress(OSError):
            fcntl.flock(fd, fcntl.LOCK_UN)
        os.close(fd)


def _write_atomic(path: Path, content: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(
        dir=str(path.parent), prefix=f".{path.name}.", suffix=".tmp"
    )
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(content)
            handle.flush()
            os.fsync(handle.fileno())
        os.chmod(tmp, 0o600)
        os.replace(tmp, path)
    except BaseException:
        with contextlib.suppress(OSError):
            os.unlink(tmp)
        raise


def read_store(home: Path) -> dict[str, dict]:
    """The whole store, or ``{}`` when it is missing or unreadable."""
    path = store_path(home)
    try:
        raw = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return {}
    except OSError:
        return {}
    try:
        data = json.loads(raw)
    except (ValueError, TypeError):
        return {}
    if not isinstance(data, dict):
        return {}
    return {
        task_id: entry
        for task_id, entry in data.items()
        if isinstance(task_id, str) and isinstance(entry, dict)
    }


def get_entry(home: Path, task_id: str) -> dict | None:
    """One task entry, or ``None`` (missing, unreadable, or malformed)."""
    if not isinstance(task_id, str) or not task_id:
        return None
    return read_store(home).get(task_id)


def put_entry(home: Path, task_id: str, entry: dict) -> None:
    """Insert or replace one task entry, atomically and under the write lock."""
    with _write_lock(home):
        store = read_store(home)
        store[task_id] = dict(entry)
        _write_atomic(
            store_path(home), json.dumps(store, indent=2, sort_keys=True) + "\n"
        )


def mutate_entry(home: Path, task_id: str, mutate) -> bool:
    """Read-modify-write one task entry under the write lock.

    ``mutate`` receives the live entry dict. It may raise to abort the write —
    nothing is persisted, which lets callers reject a change (a config cap, a
    foreign owner) without racing a concurrent writer. Its return value is
    passed through, defaulting to ``True`` when it returns ``None``.

    Returns ``False`` when the task is unknown; ``True`` once written.
    """
    if not isinstance(task_id, str) or not task_id:
        return False
    with _write_lock(home):
        store = read_store(home)
        entry = store.get(task_id)
        if entry is None:
            return False
        result = mutate(entry)
        store[task_id] = entry
        _write_atomic(
            store_path(home), json.dumps(store, indent=2, sort_keys=True) + "\n"
        )
        return True if result is None else bool(result)


def set_cancel_requested(home: Path, task_id: str) -> bool:
    """Flag a task as cancel-requested. ``False`` when the task is unknown."""
    with _write_lock(home):
        store = read_store(home)
        entry = store.get(task_id)
        if entry is None:
            return False
        entry["cancel_requested"] = True
        store[task_id] = entry
        _write_atomic(
            store_path(home), json.dumps(store, indent=2, sort_keys=True) + "\n"
        )
        return True


def append_answer_event(home: Path, task_id: str, event: dict) -> bool:
    """Append one continuation event to a task entry.

    The event is reduced to exactly ``{"at", "questions"}`` — the answer *text*
    is deliberately dropped (it already lives in the run's
    ``profile-answers.json``), so the store never holds what a caller answered.
    ``cancel_requested`` is preserved verbatim: a canceled task is terminal and
    must not be resurrected by answering it.

    Returns ``False`` when the task is unknown; otherwise ``True``.
    """
    if not isinstance(task_id, str) or not task_id:
        return False
    payload = {
        "at": event.get("at"),
        "questions": [str(qid) for qid in (event.get("questions") or [])],
    }
    with _write_lock(home):
        store = read_store(home)
        entry = store.get(task_id)
        if entry is None:
            return False
        events = entry.get("answer_events")
        events = list(events) if isinstance(events, list) else []
        events.append(payload)
        entry["answer_events"] = events
        store[task_id] = entry
        _write_atomic(
            store_path(home), json.dumps(store, indent=2, sort_keys=True) + "\n"
        )
        return True

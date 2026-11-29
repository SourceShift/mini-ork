"""Recipe version history: list, diff, roll back, and inspect drafts.

``mini_ork.recipe_author`` already keeps every version of a recipe on disk:

* ``<home>/recipes/<id>/`` — the **current** published tree;
* ``<home>/recipe-backups/<id>-<UTC-ts>/`` — the tree that was current just
  before the last commit (``commit_draft`` renames it aside atomically);
* ``<home>/recipe-drafts/<id>/`` — a generated-but-uncommitted tree, carrying
  an extra ``draft.json`` sidecar.

That layout is enough to answer "what changed?", "put it back" and "what am I
about to publish?", but nothing in the CLI exposed it. This module is the
read/write layer for the ``mini-ork recipes versions|diff|rollback|drafts``
subcommands:

* :func:`list_versions` — current plus every backup, newest first, each with a
  content hash so two versions can be compared without reading the YAML.
* :func:`diff_versions` — a unified diff of every text file present in either
  version; binary files are reported as ``binary differs`` rather than raising.
* :func:`rollback` — atomically restore a backup, after first saving the
  current tree as a new backup. The restored tree must pass the same structural
  check as ``mini-ork recipes check``; a tree that fails is rolled back again so
  the published recipe is never left broken. Every attempted rollback is
  appended to ``<home>/audit/recipe-versions.jsonl`` (mode 0600).
* :func:`draft_status` — for every draft dir, whether it is ``new``,
  ``changed`` or ``same`` relative to what is published.

Safety rule shared with :func:`mini_ork.recipes_catalog._safe_recipe_id`: an id
must be a single directory name. A separator or ``..`` would let a lookup read
or replace a directory outside the recipe tree, so unsafe ids raise
``ValueError`` (the CLI turns that into exit 2). A *version* is validated the
same way — only ``current`` or ``<UTC-ts>[-<n>]`` is joined onto a path — so a
``--to`` value cannot name another recipe's tree either.
"""

from __future__ import annotations

import datetime as _dt
import difflib
import hashlib
import json
import os
import re
import shutil
import tempfile
from pathlib import Path

__all__ = [
    "UnknownVersion",
    "validate_recipe_id",
    "validate_version",
    "tree_sha256",
    "list_versions",
    "diff_versions",
    "rollback",
    "draft_status",
]


class UnknownVersion(ValueError):
    """A named version that does not exist on disk.

    Subclasses ``ValueError`` so a caller that only knows about the unsafe-id
    contract still fails closed; the CLI catches it *before* the broader
    ``ValueError`` handler to distinguish "unknown version" (exit 1) from
    "usage / unsafe id" (exit 2).
    """


# ─────────────────────────────────────────────────────────────────────────────
# ids and hashing
# ─────────────────────────────────────────────────────────────────────────────


def validate_recipe_id(recipe_id: str) -> None:
    """Raise ``ValueError`` unless ``recipe_id`` is a single directory name.

    Mirrors ``recipes_catalog._safe_recipe_id`` so the same rule guards every
    path this module joins an id onto.
    """
    if not recipe_id or Path(recipe_id).name != recipe_id or recipe_id == "..":
        raise ValueError(f"unsafe recipe id: {recipe_id!r}")


# A backup directory is ``<id>-<UTC-ts>`` or ``<id>-<UTC-ts>-<n>`` where the
# timestamp is exactly ``YYYYMMDDTHHMMSSZ``. Matching the suffix shape (rather
# than a bare ``<id>-`` prefix) is what keeps the backups of ``foo-bar`` out of
# ``foo``'s history, and what refuses a version string that smuggles a path
# separator (``--to <ts>/../../recipes/other``) onto a path join.
_VERSION_RE = re.compile(r"^\d{8}T\d{6}Z(?:-\d+)?$")


def validate_version(version: str) -> str:
    """Raise ``UnknownVersion`` unless ``version`` names a backup of a recipe.

    Only ``current`` and ``<UTC-ts>[-<n>]`` are accepted. Everything else — a
    path separator, ``..``, an empty string, another recipe's id — is refused
    before it can be joined onto a directory path.
    """
    if version != "current" and not _VERSION_RE.fullmatch(version):
        raise UnknownVersion(f"unknown version: {version!r}")
    return version


def _is_version_name(version: str) -> bool:
    """True when ``version`` has the shape of a backup version string."""
    return bool(_VERSION_RE.fullmatch(version))


def _iter_files(root: Path, skip_names: frozenset[str]) -> dict[str, Path]:
    """``{posix relpath: path}`` for every file under ``root``.

    ``__pycache__`` is skipped (a stray ``.pyc`` must not move a content hash)
    and so is any top-level entry named in ``skip_names`` (the draft sidecar).
    """
    out: dict[str, Path] = {}
    for path in root.rglob("*"):
        if not path.is_file():
            continue
        rel = path.relative_to(root)
        if "__pycache__" in rel.parts:
            continue
        if rel.parts and rel.parts[0] in skip_names:
            continue
        out[rel.as_posix()] = path
    return out


def tree_sha256(root: Path, *, skip_names: tuple[str, ...] = ()) -> str:
    """SHA-256 over the sorted ``relpath\\0sha256(file)\\n`` lines of a tree.

    This is the version identity used everywhere else in this module: two
    directories with the same hash hold byte-identical recipes (modulo the
    explicitly skipped entries).
    """
    skip = frozenset(skip_names)
    lines = [
        f"{rel}\0{hashlib.sha256(path.read_bytes()).hexdigest()}\n"
        for rel, path in _iter_files(Path(root), skip).items()
    ]
    lines.sort()
    return hashlib.sha256("".join(lines).encode("utf-8")).hexdigest()


# ─────────────────────────────────────────────────────────────────────────────
# version resolution
# ─────────────────────────────────────────────────────────────────────────────


def _backup_root(home: Path) -> Path:
    return Path(home) / "recipe-backups"


def _backup_sort_key(version: str) -> tuple[str, int]:
    """Order a backup version by its timestamp, then any collision suffix.

    A version is ``<UTC-ts>`` or ``<UTC-ts>-<n>`` when :func:`rollback` had to
    disambiguate a backup created in the same second as an existing one.
    """
    base, _, suffix = version.partition("-")
    try:
        return (base, int(suffix) if suffix else 0)
    except ValueError:
        return (base, 0)


def _backup_versions(home: Path, recipe_id: str) -> list[str]:
    """Backup version strings for ``recipe_id``, newest first.

    The suffix after ``<id>-`` must itself be a version (``<UTC-ts>[-<n>]``).
    A bare ``startswith`` would hand ``foo`` the backups of ``foo-bar`` (whose
    suffix is ``bar-<ts>``); matching the shape refuses them.
    """
    root = _backup_root(home)
    if not root.is_dir():
        return []
    prefix = recipe_id + "-"
    versions = []
    for entry in root.iterdir():
        if entry.is_symlink() or not entry.is_dir():
            continue
        if not entry.name.startswith(prefix):
            continue
        version = entry.name[len(prefix):]
        if not _is_version_name(version):
            continue
        versions.append(version)
    versions.sort(key=_backup_sort_key, reverse=True)
    return versions


def _version_path(home: Path, recipe_id: str, version: str) -> Path:
    """Resolve a version name (``current`` or a backup ts) to a directory.

    The version is validated before it is joined onto a path, so ``--to`` or a
    ``diff`` argument containing ``/`` or ``..`` cannot reach another recipe's
    tree; a malformed version raises ``UnknownVersion`` just like a missing one.
    """
    if version == "current":
        path = Path(home) / "recipes" / recipe_id
        if not path.is_dir():
            raise ValueError(f"unknown recipe: {recipe_id!r}")
        return path
    validate_version(version)
    path = _backup_root(home) / f"{recipe_id}-{version}"
    if path.is_symlink() or not path.is_dir():
        raise UnknownVersion(f"unknown version: {version!r}")
    return path


def _iso_from_version(version: str) -> str | None:
    base = version.partition("-")[0]
    try:
        parsed = _dt.datetime.strptime(base, "%Y%m%dT%H%M%SZ").replace(
            tzinfo=_dt.timezone.utc
        )
    except ValueError:
        return None
    return parsed.isoformat()


def _iso_from_mtime(path: Path) -> str:
    stamp = path.stat().st_mtime
    return _dt.datetime.fromtimestamp(
        stamp, tz=_dt.timezone.utc
    ).isoformat()


# ─────────────────────────────────────────────────────────────────────────────
# list_versions
# ─────────────────────────────────────────────────────────────────────────────


def list_versions(home: Path, recipe_id: str) -> list[dict]:
    """Current plus every backup, newest first.

    Each entry is ``{"version", "path", "created_at", "tree_sha256"}`` where
    ``version`` is ``"current"`` or the backup's ``<UTC-ts>``. Raises
    ``ValueError`` for an unsafe or unknown id.
    """
    home = Path(home)
    validate_recipe_id(recipe_id)
    current = home / "recipes" / recipe_id
    if not current.is_dir():
        raise ValueError(f"unknown recipe: {recipe_id!r}")

    entries: list[dict] = [{
        "version": "current",
        "path": str(current),
        "created_at": _iso_from_mtime(current),
        "tree_sha256": tree_sha256(current),
    }]
    for version in _backup_versions(home, recipe_id):
        path = _backup_root(home) / f"{recipe_id}-{version}"
        entries.append({
            "version": version,
            "path": str(path),
            "created_at": _iso_from_version(version) or _iso_from_mtime(path),
            "tree_sha256": tree_sha256(path),
        })
    return entries


# ─────────────────────────────────────────────────────────────────────────────
# diff_versions
# ─────────────────────────────────────────────────────────────────────────────


def _binary(data: bytes) -> bool:
    if b"\x00" in data:
        return True
    try:
        data.decode("utf-8")
    except UnicodeDecodeError:
        return True
    return False


def diff_versions(
    home: Path, recipe_id: str, a: str = "current", b: str | None = None
) -> str:
    """Unified diff of every text file present in either version.

    ``a`` is the "before" side and ``b`` the "after" side (default ``current``),
    so the default call shows what a backup would need to change to become what
    is published now. Identical trees give ``""``. Binary files that differ are
    reported as ``binary differs`` instead of raising.
    """
    home = Path(home)
    validate_recipe_id(recipe_id)
    if b is None:
        b = "current"
    path_a = _version_path(home, recipe_id, a)
    path_b = _version_path(home, recipe_id, b)
    files_a = _iter_files(path_a, frozenset())
    files_b = _iter_files(path_b, frozenset())

    parts: list[str] = []
    for rel in sorted(set(files_a) | set(files_b)):
        data_a = files_a[rel].read_bytes() if rel in files_a else b""
        data_b = files_b[rel].read_bytes() if rel in files_b else b""
        if data_a == data_b:
            continue
        if _binary(data_a) or _binary(data_b):
            parts.append(f"binary differs: {rel} (a/{a} vs b/{b})\n")
            continue
        diff = difflib.unified_diff(
            data_a.decode("utf-8").splitlines(),
            data_b.decode("utf-8").splitlines(),
            fromfile=f"a/{a}/{rel}",
            tofile=f"b/{b}/{rel}",
            lineterm="",
        )
        rendered = "\n".join(diff)
        if rendered:
            parts.append(rendered + "\n")
    return "".join(parts)


# ─────────────────────────────────────────────────────────────────────────────
# rollback
# ─────────────────────────────────────────────────────────────────────────────


def _reserve_backup_path(home: Path, recipe_id: str) -> tuple[Path, str]:
    """A backup path that collides with nothing, plus its version string."""
    root = _backup_root(home)
    root.mkdir(parents=True, exist_ok=True)
    ts = _dt.datetime.now(_dt.timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    version = ts
    counter = 1
    while (root / f"{recipe_id}-{version}").exists():
        counter += 1
        version = f"{ts}-{counter}"
    return root / f"{recipe_id}-{version}", version


def _append_audit(home: Path, record: dict) -> None:
    """Append one JSON line to the audit log, owned 0600."""
    audit_dir = Path(home) / "audit"
    audit_dir.mkdir(parents=True, exist_ok=True)
    path = audit_dir / "recipe-versions.jsonl"
    line = json.dumps(record, sort_keys=False) + "\n"
    fd = os.open(str(path), os.O_CREAT | os.O_WRONLY | os.O_APPEND, 0o600)
    try:
        os.write(fd, line.encode("utf-8"))
    finally:
        os.close(fd)
    try:
        os.chmod(path, 0o600)
    except OSError:  # fallback-guard: allow: os.open already created it 0600;
        pass  # chmod only re-asserts the mode over an existing file


def _check_findings(home: Path, recipe_id: str) -> list[dict]:
    """Run the recipes structural check against a home root.

    Imported lazily: ``mini_ork.cli.recipes`` imports this module, so a
    module-level import here would be circular.
    """
    from mini_ork.cli.recipes import check_recipe

    return check_recipe(Path(home), recipe_id)


def _audit_safely(home: Path, record: dict) -> str | None:
    """Append an audit record; return the failure text instead of raising.

    Used where the tree has not been touched, so an unwritable audit path can
    be reported without undoing anything.
    """
    try:
        _append_audit(home, record)
    except Exception as exc:  # report; the caller decides what the tree does
        return f"{type(exc).__name__}: {exc}"
    return None


def _put_current_back(current: Path, saved_path: Path) -> None:
    """Remove whatever is published at ``current`` and restore ``saved_path``.

    Used when a failure lands after the swap. ``current`` may be missing (the
    second rename never happened) or hold the unverified restored tree; both
    are handled so the caller can promise "left exactly as it was" when it
    reports ``ok: False``.
    """
    if current.is_symlink() or current.is_file():
        current.unlink()
    elif current.is_dir():
        shutil.rmtree(current)
    os.replace(saved_path, current)


def rollback(home: Path, recipe_id: str, *, to: str | None = None) -> dict:
    """Restore a backup atomically, saving the current tree first.

    ``to`` defaults to the newest backup. The candidate tree is copied into a
    staging directory *beside* the published tree and run through the
    ``recipes check`` structural gate **before anything published is touched**:
    a candidate that fails, or a check that raises, leaves the published recipe
    exactly as it was. Only when the check passes is the current tree renamed
    aside to a fresh backup and the staged copy renamed into place — two
    back-to-back renames, so a concurrent reader never observes a half-copied
    tree.

    Returns ``{"ok", "recipe", "restored", "backup_of_previous"}`` on success,
    or ``{"ok": False, ...}`` (with ``error`` and, for a failed check,
    ``findings``) otherwise. ``ok: False`` always means the published tree is
    unchanged.
    """
    home = Path(home)
    validate_recipe_id(recipe_id)
    current = home / "recipes" / recipe_id
    if not current.is_dir():
        raise ValueError(f"unknown recipe: {recipe_id!r}")

    target = to or next(iter(_backup_versions(home, recipe_id)), None)
    if target is None:
        return {"ok": False, "recipe": recipe_id,
                "error": "no backups to roll back to"}
    if target == "current":
        return {"ok": False, "recipe": recipe_id,
                "error": "already at current"}
    validate_version(target)
    source = _backup_root(home) / f"{recipe_id}-{target}"
    if source.is_symlink() or not source.is_dir():
        return {"ok": False, "recipe": recipe_id,
                "error": f"unknown version: {target!r}"}

    saved_path: Path | None = None
    saved_version: str | None = None
    moved_current = False
    swapped = False
    try:
        # Stage and check the candidate under a temp root shaped like a home,
        # while the published tree is still untouched.
        with tempfile.TemporaryDirectory(
            dir=current.parent, prefix=f".{recipe_id}.rollback."
        ) as tmp:
            staged = Path(tmp) / "recipes" / recipe_id
            shutil.copytree(source, staged)
            findings = _check_findings(Path(tmp), recipe_id)
            errors = [f for f in findings if f.get("severity") == "error"]
            if errors:
                result = {
                    "ok": False,
                    "recipe": recipe_id,
                    "restored": target,
                    "error": "restored tree fails the recipes check",
                    "findings": findings,
                }
                audit_error = _audit_safely(home, {
                    "at": _dt.datetime.now(_dt.timezone.utc).isoformat(),
                    "recipe": recipe_id,
                    "restored": target,
                    "backup_of_previous": None,
                    "ok": False,
                })
                if audit_error is not None:
                    result["audit_error"] = audit_error
                return result

            # The check passed: save what is published now, then rename the
            # already-checked copy into place. Two renames, no window where a
            # concurrent reader sees a partially copied tree.
            saved_path, saved_version = _reserve_backup_path(home, recipe_id)
            os.replace(current, saved_path)
            moved_current = True
            os.replace(staged, current)
            swapped = True

        # A rollback that cannot be recorded is undone, so ``ok: False`` keeps
        # meaning "the published tree is unchanged".
        try:
            _append_audit(home, {
                "at": _dt.datetime.now(_dt.timezone.utc).isoformat(),
                "recipe": recipe_id,
                "restored": target,
                "backup_of_previous": saved_version,
                "ok": True,
            })
        except Exception as exc:
            _put_current_back(current, saved_path)
            swapped = False
            moved_current = False
            raise RuntimeError(f"audit failed after rollback: {exc}") from exc

        return {
            "ok": True,
            "recipe": recipe_id,
            "restored": target,
            "backup_of_previous": saved_version,
        }
    except Exception as exc:  # any failure must not strand the recipe
        restore_error = None
        if (swapped or moved_current) and saved_path is not None:
            try:
                _put_current_back(current, saved_path)
            except Exception as restore_exc:  # report it; never hide a stranded tree
                restore_error = restore_exc
        error = f"{exc}"
        if restore_error is not None:
            error += (
                f"; FAILED to restore the published tree from {saved_path}: "
                f"{restore_error}"
            )
        return {"ok": False, "recipe": recipe_id, "error": error}


# ─────────────────────────────────────────────────────────────────────────────
# draft_status
# ─────────────────────────────────────────────────────────────────────────────

_DRAFT_SIDECAR = ("draft.json",)


def draft_status(home: Path) -> list[dict]:
    """One row per draft dir: ``new``, ``changed`` or ``same``.

    Each row is ``{"recipe", "draft_tree_sha256", "published_tree_sha256",
    "state"}``. ``published_tree_sha256`` is ``None`` for a never-published
    draft. The draft sidecar (``draft.json``) is excluded from the hash so a
    re-draft of the published spec compares equal.
    """
    home = Path(home)
    drafts_root = home / "recipe-drafts"
    if not drafts_root.is_dir():
        return []

    rows: list[dict] = []
    for entry in sorted(drafts_root.iterdir(), key=lambda p: p.name):
        if not entry.is_dir() or entry.is_symlink():
            continue
        recipe_id = entry.name
        if not _safe_name(recipe_id):
            continue
        draft_hash = tree_sha256(entry, skip_names=_DRAFT_SIDECAR)
        published = home / "recipes" / recipe_id
        if published.is_dir():
            published_hash = tree_sha256(published)
            state = "same" if published_hash == draft_hash else "changed"
        else:
            published_hash = None
            state = "new"
        rows.append({
            "recipe": recipe_id,
            "draft_tree_sha256": draft_hash,
            "published_tree_sha256": published_hash,
            "state": state,
        })
    return rows


def _safe_name(name: str) -> bool:
    """Draft dir name safe to join; delegates to :func:`validate_recipe_id`."""
    try:
        validate_recipe_id(name)
    except ValueError:
        return False
    return True

"""Plugin packs — manifest-driven bundles of recipes, verifiers and skills.

A pack is a directory (or a git repository) with a ``mini-ork-pack.yaml`` at its
root. Installing one copies its content into the places mini-ork already reads
(``<home>/recipes``, ``<home>/verifiers``, ``<home>/config/skills``), pins every
installed file by SHA-256 in ``<home>/plugins.lock.json`` and lets ``verify`` /
``remove`` work from that lock alone.

Design points that matter for safety:

* **Read, never run.** Review prints a pack's files and the first 40 lines of
  every verifier; risky commands are flagged with the *same* deny patterns the
  recipe builder already uses (imported, not copied). No pack code is executed
  during install or review.
* **Contained paths.** A manifest entry may not be absolute, may not contain a
  ``..`` segment and may not resolve (through a symlink) outside the pack root.
* **Atomic install with rollback.** Everything is staged under ``<home>`` first,
  then moved into place; each recipe is run through the existing
  ``mini_ork.cli.recipes.check_recipe`` and any error rolls the whole install
  back, restoring anything that was replaced.
* **Two tiers.** ``simple`` (a missing ``config/plugins.yaml``) is
  ``--yes``-friendly with warnings; ``secure`` refuses ``--yes``, requires a
  full commit SHA for git sources, enforces an optional index ``sha256``, and
  blocks on any risky hit. Both fail closed.

Exit-code contract used by the CLI layer: ``0`` ok, ``1`` a blocked install /
drift / failed check, ``2`` usage or configuration error.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Iterable

#: The manifest file at a pack's root.
MANIFEST_NAME = "mini-ork-pack.yaml"

#: The lock file, relative to a mini-ork home.
LOCK_NAME = "plugins.lock.json"

EXIT_OK = 0
EXIT_BLOCKED = 1
EXIT_USAGE = 2

_NAME_RE = re.compile(r"^[a-z][a-z0-9-]{1,47}$")
_TOP_KEYS = {"name", "version", "description", "provides"}
_PROVIDE_KEYS = {"recipes", "verifiers", "skills"}
_URL_RE = re.compile(r"^(?:https?://|ssh://|git://|file://|git@)")
_SHA_RE = re.compile(r"^[0-9a-f]{40}$")


# ─────────────────────────────────────────────────────────────────────────────
# errors
# ─────────────────────────────────────────────────────────────────────────────


class ConfigError(Exception):
    """A usage or configuration problem — the CLI maps this to exit 2."""


class ManifestError(ConfigError):
    """The pack manifest is missing, malformed or escapes the pack root."""


class SourceError(ConfigError):
    """The pack source could not be resolved or cloned."""


# ─────────────────────────────────────────────────────────────────────────────
# risk scanning (shared with the recipe builder — imported, never copied)
# ─────────────────────────────────────────────────────────────────────────────

from mini_ork.recipe_builder import _DENY_PATTERNS, _pattern_matches  # noqa: E402


def scan_text_for_risky(text: str) -> list[dict]:
    """Return one ``{"pattern": ...}`` per deny pattern present in ``text``.

    Reuses :data:`mini_ork.recipe_builder._DENY_PATTERNS` and its matcher so a
    command flagged here is flagged by ``risky_checks`` and vice versa. The deny
    list is imported, not duplicated.
    """
    if not isinstance(text, str) or not text.strip():
        return []
    hits: list[dict] = []
    for pattern in _DENY_PATTERNS:
        if _pattern_matches(text, pattern):
            hits.append({"pattern": pattern})
    return hits


# ─────────────────────────────────────────────────────────────────────────────
# small filesystem helpers
# ─────────────────────────────────────────────────────────────────────────────


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 16), b""):
            h.update(chunk)
    return h.hexdigest()


def _within(path: Path, root: Path) -> bool:
    try:
        path.relative_to(root)
        return True
    except ValueError:
        return False


def _iter_files(root: Path) -> Iterable[Path]:
    for p in sorted(root.rglob("*")):
        if p.is_file():
            yield p


def _utc_now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _safe_yaml(path: Path):
    import yaml

    try:
        return yaml.safe_load(path.read_text(encoding="utf-8")) or {}, None
    except Exception as exc:  # a parse failure is a finding, not a default
        return None, f"{type(exc).__name__}: {exc}"


# ─────────────────────────────────────────────────────────────────────────────
# manifest
# ─────────────────────────────────────────────────────────────────────────────


@dataclass
class Manifest:
    """A validated pack manifest, with entries resolved inside the root."""

    root: Path
    name: str
    version: str
    description: str
    recipes: list[Path] = field(default_factory=list)
    verifiers: list[Path] = field(default_factory=list)
    skills: list[Path] = field(default_factory=list)
    #: Every file the pack provides, lexically relative to ``root``.
    files: list[Path] = field(default_factory=list)


def _safe_rel(entry: str, root: Path) -> Path:
    """Resolve a manifest path, refusing escapes before touching the filesystem."""
    if not isinstance(entry, str) or not entry.strip():
        raise ManifestError("manifest path entries must be non-empty strings")
    raw = Path(entry)
    if raw.is_absolute():
        raise ManifestError(f"manifest path {entry!r} must be relative, not absolute")
    if ".." in raw.parts:
        raise ManifestError(f"manifest path {entry!r} must not contain a '..' segment")
    target = root / raw
    try:
        resolved = target.resolve(strict=True)
    except OSError as exc:
        raise ManifestError(f"manifest path {entry!r} does not exist") from exc
    if not _within(resolved, root):
        raise ManifestError(f"manifest path {entry!r} resolves outside the pack")
    return resolved


def _walk_entry(entry: Path, root: Path) -> list[Path]:
    """Files under one manifest entry; every symlink must stay inside the pack."""
    if entry.is_file():
        return [entry]
    files: list[Path] = []
    for p in sorted(entry.rglob("*")):
        if not p.is_file():
            continue
        if not _within(p.resolve(), root):
            raise ManifestError(f"{p} resolves outside the pack")
        files.append(p)
    return files


def load_manifest(pack_root: Path) -> Manifest:
    """Parse and validate ``<pack_root>/mini-ork-pack.yaml``."""
    root = Path(pack_root).resolve()
    manifest_path = root / MANIFEST_NAME
    if not manifest_path.is_file():
        raise ManifestError(f"{manifest_path} not found")
    data, err = _safe_yaml(manifest_path)
    if err is not None:
        raise ManifestError(f"{MANIFEST_NAME}: {err}")
    if not isinstance(data, dict):
        raise ManifestError(f"{MANIFEST_NAME}: expected a mapping at the top level")

    unknown = set(data) - _TOP_KEYS
    if unknown:
        raise ManifestError(
            f"{MANIFEST_NAME}: unknown key(s) {sorted(unknown)}; "
            f"allowed: {sorted(_TOP_KEYS)}"
        )

    name = data.get("name")
    if not isinstance(name, str) or not _NAME_RE.match(name):
        raise ManifestError(
            f"{MANIFEST_NAME}: `name` must match ^[a-z][a-z0-9-]{{1,47}}$, got {name!r}"
        )
    version = data.get("version")
    if not isinstance(version, str) or not version.strip():
        raise ManifestError(f"{MANIFEST_NAME}: `version` must be a non-empty string")
    description = data.get("description", "")
    if not isinstance(description, str):
        raise ManifestError(f"{MANIFEST_NAME}: `description` must be a string")

    provides = data.get("provides", {})
    if not isinstance(provides, dict):
        raise ManifestError(f"{MANIFEST_NAME}: `provides` must be a mapping")
    unknown = set(provides) - _PROVIDE_KEYS
    if unknown:
        raise ManifestError(
            f"{MANIFEST_NAME}: unknown `provides` key(s) {sorted(unknown)}; "
            f"allowed: {sorted(_PROVIDE_KEYS)}"
        )

    manifest = Manifest(
        root=root, name=name, version=version, description=description
    )

    def _paths(kind: str) -> list[Path]:
        entries = provides.get(kind, [])
        if entries is None:
            return []
        if not isinstance(entries, list):
            raise ManifestError(f"{MANIFEST_NAME}: `provides.{kind}` must be a list")
        out: list[Path] = []
        for entry in entries:
            out.append(_safe_rel(entry, root))
        return out

    manifest.recipes = _paths("recipes")
    manifest.verifiers = _paths("verifiers")
    manifest.skills = _paths("skills")

    for recipe in manifest.recipes:
        if not recipe.is_dir() or not (recipe / "workflow.yaml").is_file():
            raise ManifestError(
                f"recipe {recipe.relative_to(root)} must be a directory with workflow.yaml"
            )
    for skill in manifest.skills:
        if not skill.is_dir() or not (skill / "SKILL.md").is_file():
            raise ManifestError(
                f"skill {skill.relative_to(root)} must be a directory with SKILL.md"
            )
    for verifier in manifest.verifiers:
        if not verifier.is_file():
            raise ManifestError(
                f"verifier {verifier.relative_to(root)} must be a file"
            )

    seen_files: set[Path] = set()
    for entry in (*manifest.recipes, *manifest.verifiers, *manifest.skills):
        for path in _walk_entry(entry, root):
            seen_files.add(path)
    manifest.files = sorted(seen_files)
    return manifest


def canonical_digest(manifest: Manifest) -> str:
    """SHA-256 over sorted ``<path>\\0<sha256>\\n`` lines.

    The path is POSIX-relative to the pack root; the file hash is over the
    file's bytes. ``config/plugin-index.example.yaml`` documents the same
    formula, so an index author can reproduce it.
    """
    entries: list[tuple[str, str]] = []
    for path in manifest.files:
        rel = path.relative_to(manifest.root).as_posix()
        entries.append((rel, _sha256_file(path)))
    entries.sort()
    h = hashlib.sha256()
    for rel, digest in entries:
        h.update(f"{rel}\0{digest}\n".encode("utf-8"))
    return h.hexdigest()


# ─────────────────────────────────────────────────────────────────────────────
# configuration
# ─────────────────────────────────────────────────────────────────────────────


def load_tier(home: Path) -> str:
    """Read ``<home>/config/plugins.yaml``'s ``tier``; missing means simple."""
    path = Path(home) / "config" / "plugins.yaml"
    if not path.is_file():
        return "simple"
    data, err = _safe_yaml(path)
    if err is not None:
        raise ConfigError(f"invalid config/plugins.yaml: {err}")
    if not isinstance(data, dict):
        raise ConfigError("config/plugins.yaml: expected a mapping")
    tier = data.get("tier", "simple")
    if tier not in ("simple", "secure"):
        raise ConfigError(
            "config/plugins.yaml: tier must be 'simple' or 'secure', "
            f"got {tier!r}"
        )
    return tier


def _normalise_sha(value) -> str | None:
    """A digest as a lowercase hex string, or ``None`` when absent.

    PyYAML parses an unquoted all-digit digest as an ``int`` (an all-zero
    ``sha256:`` becomes ``0``). Rendering it back as zero-padded hex keeps the
    check armed instead of silently disabling it; a real digest is never
    actually an integer.
    """
    if isinstance(value, str):
        return value.strip().lower() or None
    if isinstance(value, int) and not isinstance(value, bool):
        return format(value, "064x")
    return None


def lookup_index(home: Path, name: str) -> dict:
    """The index entry for ``name`` from ``<home>/config/plugin-index.yaml``."""
    path = Path(home) / "config" / "plugin-index.yaml"
    if not path.is_file():
        raise ConfigError(
            f"no plugin index at {path}; install by path or git URL instead"
        )
    data, err = _safe_yaml(path)
    if err is not None:
        raise ConfigError(f"invalid plugin-index.yaml: {err}")
    packs = data.get("packs") if isinstance(data, dict) else None
    if not isinstance(packs, dict):
        raise ConfigError("plugin-index.yaml: missing a `packs:` map")
    entry = packs.get(name)
    if not isinstance(entry, dict):
        raise ConfigError(f"plugin-index.yaml: no entry for {name!r}")
    if not isinstance(entry.get("git"), str) or not entry["git"].strip():
        raise ConfigError(f"plugin-index.yaml: {name!r} has no `git`")
    return entry


# ─────────────────────────────────────────────────────────────────────────────
# lock file
# ─────────────────────────────────────────────────────────────────────────────


def lock_path(home: Path) -> Path:
    return Path(home) / LOCK_NAME


def read_lock(home: Path) -> dict:
    path = lock_path(home)
    if not path.is_file():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise ConfigError(f"cannot read {path}: {exc}") from exc
    if not isinstance(data, dict):
        raise ConfigError(f"{path}: expected a JSON object")
    return data


def write_lock(home: Path, data: dict) -> None:
    """Write the lock atomically with mode 0600."""
    home = Path(home)
    home.mkdir(parents=True, exist_ok=True)
    path = lock_path(home)
    fd, tmp_name = tempfile.mkstemp(prefix=".plugins.lock.", dir=str(home))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(data, fh, indent=2, sort_keys=True)
            fh.write("\n")
        os.chmod(tmp_name, 0o600)
        os.replace(tmp_name, path)
    except BaseException:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise
    os.chmod(path, 0o600)


# ─────────────────────────────────────────────────────────────────────────────
# sources
# ─────────────────────────────────────────────────────────────────────────────


@dataclass
class ResolvedSource:
    root: Path
    display: str
    commit: str | None
    kind: str  # "local" | "git"


def _is_url(value: str) -> bool:
    return bool(_URL_RE.match(value))


def _source_kind(arg: str) -> str:
    """Classify an install argument: ``git`` / ``local`` / ``index`` / ``missing``."""
    if _is_url(arg):
        return "git"
    path = Path(arg).expanduser()
    if path.exists():
        if path.is_dir() and (path / MANIFEST_NAME).is_file():
            return "local"
        return "git"  # a bare repo, or a checkout without a manifest at its root
    if arg.startswith(("/", "./", "../", "~")):
        return "missing"
    return "index"


def _run_git(args: list[str]) -> subprocess.CompletedProcess:
    env = os.environ.copy()
    env["GIT_TERMINAL_PROMPT"] = "0"
    return subprocess.run(
        ["git", *args], capture_output=True, text=True, env=env, timeout=120
    )


def _clone(url: str, ref: str | None, dest: Path) -> str:
    proc = _run_git(["clone", "--quiet", "--depth", "1", url, str(dest)])
    if proc.returncode != 0:
        raise SourceError(
            f"git clone failed for {url}: {proc.stderr.strip()[-500:]}"
        )
    if ref:
        co = _run_git(["-C", str(dest), "checkout", "--quiet", "--detach", ref])
        if co.returncode != 0:
            fetch = _run_git(
                ["-C", str(dest), "fetch", "--quiet", "--depth", "1", "origin", ref]
            )
            if fetch.returncode != 0:
                raise SourceError(
                    f"git fetch {ref} failed: {fetch.stderr.strip()[-500:]}"
                )
            co2 = _run_git(
                ["-C", str(dest), "checkout", "--quiet", "--detach", "FETCH_HEAD"]
            )
            if co2.returncode != 0:
                raise SourceError(
                    f"git checkout {ref} failed: {co2.stderr.strip()[-500:]}"
                )
    rev = _run_git(["-C", str(dest), "rev-parse", "HEAD"])
    if rev.returncode != 0:
        raise SourceError(f"git rev-parse failed: {rev.stderr.strip()[-500:]}")
    return rev.stdout.strip()


# ─────────────────────────────────────────────────────────────────────────────
# install targets
# ─────────────────────────────────────────────────────────────────────────────


@dataclass
class Target:
    kind: str  # "recipe" | "verifier" | "skill"
    rel: str  # installed path relative to home, POSIX
    src: Path
    is_dir: bool
    name: str


def _targets(manifest: Manifest) -> list[Target]:
    targets: list[Target] = []
    seen: dict[str, Path] = {}

    def add(t: Target) -> None:
        prior = seen.get(t.rel)
        if prior is not None:
            if prior != t.src:
                raise ManifestError(
                    f"two provided entries both install to {t.rel}"
                )
            return
        seen[t.rel] = t.src
        targets.append(t)

    for recipe in manifest.recipes:
        add(Target("recipe", f"recipes/{recipe.name}", recipe, True, recipe.name))
    for verifier in manifest.verifiers:
        add(
            Target(
                "verifier", f"verifiers/{verifier.name}", verifier, False,
                verifier.name,
            )
        )
    for skill in manifest.skills:
        add(
            Target(
                "skill", f"config/skills/{skill.name}", skill, True, skill.name
            )
        )
    return targets


def _engine_recipe_ids() -> set[str]:
    """Recipe ids the engine ships, used for the shadow guard."""
    from mini_ork.recipes_catalog import list_recipes

    try:
        return {entry.id for entry in list_recipes(None)}
    except Exception as exc:  # catalog discovery is best-effort by design
        sys.stderr.write(f"warning: could not list engine recipes: {exc}\n")
        return set()


def _target_owned(rel: str, owned_files: Iterable[str]) -> bool:
    prefix = rel + "/"
    for owned in owned_files:
        if owned == rel or owned.startswith(prefix):
            return True
    return False


# ─────────────────────────────────────────────────────────────────────────────
# review
# ─────────────────────────────────────────────────────────────────────────────


def _recipe_verifier_refs(recipe: Path, root: Path) -> tuple[list[str], list[Path]]:
    """The ``verifier_ref`` strings of a recipe and the files they resolve to."""
    refs: list[str] = []
    files: list[Path] = []
    data, err = _safe_yaml(recipe / "workflow.yaml")
    if err is not None or not isinstance(data, dict):
        return refs, files
    for node in data.get("nodes") or []:
        if not isinstance(node, dict):
            continue
        ref = node.get("verifier_ref")
        if not isinstance(ref, str) or not ref:
            continue
        refs.append(ref)
        candidate = (recipe / ref)
        try:
            resolved = candidate.resolve(strict=False)
        except OSError:
            continue
        if resolved.is_file() and _within(resolved, root):
            files.append(resolved)
    return refs, files


def _verifier_display_map(manifest: Manifest) -> list[tuple[Path, str]]:
    seen: dict[Path, str] = {}
    for verifier in manifest.verifiers:
        seen[verifier] = verifier.relative_to(manifest.root).as_posix()
    for recipe in manifest.recipes:
        _refs, files = _recipe_verifier_refs(recipe, manifest.root)
        for path in files:
            seen.setdefault(path, path.relative_to(manifest.root).as_posix())
    return sorted(seen.items(), key=lambda item: item[1])


def render_review(
    manifest: Manifest, source: ResolvedSource
) -> tuple[str, list[tuple[str, list[dict]]]]:
    """Human-readable review plus ``[(display, risky_hits)]`` for the CLI."""
    lines: list[str] = []
    lines.append(f"Pack: {manifest.name}")
    lines.append(f"Version: {manifest.version}")
    lines.append(f"Source: {source.display}")
    lines.append(f"Commit: {source.commit or '(local directory)'}")
    if manifest.description:
        lines.append(f"Description: {manifest.description}")
    lines.append("")

    lines.append("Recipes:")
    if not manifest.recipes:
        lines.append("  (none)")
    for recipe in manifest.recipes:
        rel = recipe.relative_to(manifest.root).as_posix()
        lines.append(f"  - {rel}  ->  recipes/{recipe.name}/")
        refs, _files = _recipe_verifier_refs(recipe, manifest.root)
        if refs:
            lines.append(f"    verifier_refs: {', '.join(refs)}")
    lines.append("")

    lines.append("Verifiers:")
    verifier_map = _verifier_display_map(manifest)
    if not verifier_map:
        lines.append("  (none)")
    risky: list[tuple[str, list[dict]]] = []
    for path, display in verifier_map:
        lines.append(f"  - {display}")
    lines.append("")

    if verifier_map:
        lines.append("Verifier contents (first 40 lines):")
        for path, display in verifier_map:
            try:
                text = path.read_text(encoding="utf-8", errors="replace")
            except OSError as exc:
                lines.append(f"  --- {display}: unreadable ({exc}) ---")
                continue
            body = text.splitlines()
            lines.append(f"  --- {display} ---")
            for line in body[:40]:
                lines.append(f"  | {line}")
            hits = scan_text_for_risky(text)
            if hits:
                risky.append((display, hits))
        lines.append("")

    if risky:
        lines.append("Risky commands:")
        for display, hits in risky:
            patterns = ", ".join(sorted({hit["pattern"] for hit in hits}))
            lines.append(f"  - {display}: {patterns}")
    else:
        lines.append("Risky commands: none detected")

    return "\n".join(lines) + "\n", risky


# ─────────────────────────────────────────────────────────────────────────────
# install
# ─────────────────────────────────────────────────────────────────────────────


def _read_line(stdin) -> str:
    if stdin is None:
        return ""
    try:
        line = stdin.readline()
    except (OSError, ValueError):
        return ""
    return line if isinstance(line, str) else ""


def _backup_dir(home: Path, name: str) -> Path:
    root = home / "plugin-backups"
    stamp = time.strftime("%Y%m%dT%H%M%SZ", time.gmtime())
    candidate = root / f"{name}-{stamp}"
    n = 1
    while candidate.exists():
        candidate = root / f"{name}-{stamp}-{n}"
        n += 1
    return candidate


def _remove_path(path: Path) -> None:
    if path.is_dir() and not path.is_symlink():
        shutil.rmtree(path)
    elif path.exists() or path.is_symlink():
        path.unlink()


def _rollback(
    home: Path, placed: list[str], backups: list[tuple[Path, str]]
) -> None:
    """Delete what was placed and put the previous content back."""
    for rel in reversed(placed):
        _remove_path(home / rel)
    for backup, rel in backups:
        dest = home / rel
        dest.parent.mkdir(parents=True, exist_ok=True)
        # Copy, not move: the backup stays in plugin-backups for recovery.
        if backup.is_file():
            if dest.exists():
                _remove_path(dest)
            shutil.copy2(backup, dest)
        elif backup.is_dir():
            if dest.exists():
                _remove_path(dest)
            shutil.copytree(backup, dest)


def install(
    source_arg: str,
    *,
    home: Path,
    ref: str | None = None,
    assume_yes: bool = False,
    replace: bool = False,
    allow_shadow: bool = False,
    as_json: bool = False,
    stdin=None,
    out=sys.stdout,
    err=sys.stderr,
) -> int:
    """Install a pack from a local path, git URL or index name."""
    home = Path(home)
    home.mkdir(parents=True, exist_ok=True)
    stdin = sys.stdin if stdin is None else stdin
    review_stream = err if as_json else out

    try:
        tier = load_tier(home)
    except ConfigError as exc:
        err.write(f"mini-ork plugin: {exc}\n")
        return EXIT_USAGE

    if tier == "secure" and assume_yes:
        err.write(
            "mini-ork plugin: secure tier refuses --yes; type the pack name to confirm\n"
        )
        return EXIT_USAGE

    kind = _source_kind(source_arg)
    index_entry: dict | None = None
    url = source_arg
    src_ref = ref
    expected_sha: str | None = None

    if kind == "index":
        try:
            index_entry = lookup_index(home, source_arg)
        except ConfigError as exc:
            err.write(f"mini-ork plugin: {exc}\n")
            return EXIT_USAGE
        url = index_entry["git"]
        if src_ref is None:
            entry_ref = index_entry.get("ref")
            src_ref = entry_ref if isinstance(entry_ref, str) else None
        expected_sha = _normalise_sha(index_entry.get("sha256"))
    elif kind == "missing":
        err.write(f"mini-ork plugin: {source_arg}: no such file or directory\n")
        return EXIT_USAGE

    git_like = kind in ("git", "index")

    if tier == "secure" and git_like:
        if not src_ref or not _SHA_RE.match(src_ref):
            err.write(
                "mini-ork plugin: secure tier requires --ref to be a full "
                "40-hex commit sha for a git source\n"
            )
            return EXIT_USAGE

    work_root = Path(tempfile.mkdtemp(prefix=".plugin-work-", dir=str(home)))
    try:
        if kind == "local":
            resolved = ResolvedSource(
                root=Path(source_arg).resolve(),
                display=str(source_arg),
                commit=None,
                kind="local",
            )
        else:
            clone_dir = work_root / "src"
            try:
                commit = _clone(url, src_ref, clone_dir)
            except SourceError as exc:
                err.write(f"mini-ork plugin: {exc}\n")
                return EXIT_USAGE
            resolved = ResolvedSource(
                root=clone_dir.resolve(),
                display=url,
                commit=commit,
                kind="git",
            )

        try:
            manifest = load_manifest(resolved.root)
        except ManifestError as exc:
            err.write(f"mini-ork plugin: {exc}\n")
            return EXIT_USAGE

        targets = _targets(manifest)

        # Engine-recipe shadow guard.
        engine_ids = _engine_recipe_ids()
        for target in targets:
            if target.kind == "recipe" and target.name in engine_ids and not allow_shadow:
                err.write(
                    f"mini-ork plugin: recipe {target.name!r} shadows an engine "
                    "recipe; pass --allow-shadow to install it\n"
                )
                return EXIT_BLOCKED

        # Ownership: an existing target not listed in this pack's lock entry is
        # foreign and needs --replace.
        try:
            lock = read_lock(home)
        except ConfigError as exc:
            err.write(f"mini-ork plugin: {exc}\n")
            return EXIT_USAGE
        owned_files = set((lock.get(manifest.name) or {}).get("files") or {})
        for target in targets:
            existing = home / target.rel
            if (existing.exists() or existing.is_symlink()) and not _target_owned(
                target.rel, owned_files
            ):
                if not replace:
                    err.write(
                        f"mini-ork plugin: {target.rel} already exists and is not "
                        f"owned by {manifest.name}; pass --replace to back it up "
                        "and overwrite\n"
                    )
                    return EXIT_BLOCKED

        # Secure-tier index digest.
        if tier == "secure" and expected_sha is not None:
            actual = canonical_digest(manifest)
            if actual != expected_sha:
                err.write(
                    "mini-ork plugin: index sha256 mismatch: expected "
                    f"{expected_sha}, computed {actual}\n"
                )
                return EXIT_BLOCKED

        review, risky = render_review(manifest, resolved)
        review_stream.write(review)
        review_stream.flush()
        if risky:
            if tier == "secure":
                err.write(
                    "mini-ork plugin: blocked: risky commands in pack verifiers "
                    f"({len(risky)} file(s))\n"
                )
                return EXIT_BLOCKED
            review_stream.write(
                f"warning: {len(risky)} verifier file(s) contain risky commands; "
                "review the flagged lines above\n"
            )

        # Confirmation.
        if tier == "secure":
            answer = _read_line(stdin)
            if answer.strip() != manifest.name:
                err.write(
                    "mini-ork plugin: confirmation failed: type the pack name "
                    f"{manifest.name!r} to install\n"
                )
                return EXIT_USAGE
        elif not assume_yes:
            answer = _read_line(stdin)
            if answer.strip().lower() not in ("y", "yes"):
                err.write("mini-ork plugin: aborted (not confirmed)\n")
                return EXIT_BLOCKED

        # Stage everything under the home, then move into place.
        stage_root = Path(
            tempfile.mkdtemp(prefix=".plugin-stage-", dir=str(home))
        )
        placed: list[str] = []
        backups: list[tuple[Path, str]] = []
        lock_files: dict[str, str] = {}
        try:
            for target in targets:
                dest = stage_root / target.rel
                dest.parent.mkdir(parents=True, exist_ok=True)
                if target.is_dir:
                    shutil.copytree(target.src, dest)
                else:
                    shutil.copy2(target.src, dest)
            for staged in _iter_files(stage_root):
                rel = staged.relative_to(stage_root).as_posix()
                lock_files[rel] = _sha256_file(staged)

            backup_dir = _backup_dir(home, manifest.name)
            for target in targets:
                existing = home / target.rel
                if existing.exists() or existing.is_symlink():
                    backup = backup_dir / target.rel
                    backup.parent.mkdir(parents=True, exist_ok=True)
                    shutil.move(str(existing), str(backup))
                    backups.append((backup, target.rel))
                dest = home / target.rel
                dest.parent.mkdir(parents=True, exist_ok=True)
                shutil.move(str(stage_root / target.rel), str(dest))
                placed.append(target.rel)

            failures: list[tuple[str, list[dict]]] = []
            for target in targets:
                if target.kind != "recipe":
                    continue
                from mini_ork.cli.recipes import check_recipe

                findings = check_recipe(home, target.name)
                errors = [
                    f for f in findings if f.get("severity") == "error"
                ]
                if errors:
                    failures.append((target.name, errors))
            if failures:
                _rollback(home, placed, backups)
                for name, errors in failures:
                    for finding in errors:
                        err.write(
                            f"mini-ork plugin: {name}: {finding.get('kind')}: "
                            f"{finding.get('detail')}\n"
                        )
                err.write(
                    "mini-ork plugin: install rolled back; no pack files remain\n"
                )
                return EXIT_BLOCKED

            entry = {
                "version": manifest.version,
                "source": resolved.display,
                "commit": resolved.commit,
                "installed_at": _utc_now(),
                "files": lock_files,
            }
            lock[manifest.name] = entry
            write_lock(home, lock)
        finally:
            shutil.rmtree(stage_root, ignore_errors=True)

        if as_json:
            out.write(
                json.dumps(
                    {
                        "name": manifest.name,
                        "version": manifest.version,
                        "source": resolved.display,
                        "commit": resolved.commit,
                        "files": sorted(lock_files),
                    },
                    indent=2,
                    sort_keys=True,
                )
                + "\n"
            )
        else:
            out.write(
                f"Installed {manifest.name} {manifest.version} "
                f"({len(lock_files)} file(s))\n"
            )
        return EXIT_OK
    finally:
        shutil.rmtree(work_root, ignore_errors=True)


# ─────────────────────────────────────────────────────────────────────────────
# list / verify / remove
# ─────────────────────────────────────────────────────────────────────────────


def list_packs(home: Path) -> dict:
    return read_lock(home)


def verify_packs(home: Path, name: str | None = None) -> tuple[int, list[dict]]:
    """Re-hash locked files; return ``(exit_code, problems)``."""
    home = Path(home)
    lock = read_lock(home)
    if name is not None and name not in lock:
        raise ConfigError(f"no installed pack named {name!r}")
    entries = {name: lock[name]} if name is not None else lock
    problems: list[dict] = []
    for pack_name, entry in entries.items():
        files = entry.get("files") if isinstance(entry, dict) else None
        if not isinstance(files, dict):
            problems.append(
                {"pack": pack_name, "path": None, "reason": "malformed lock entry"}
            )
            continue
        for rel, expected in files.items():
            path = home / rel
            if not path.is_file():
                problems.append({"pack": pack_name, "path": rel, "reason": "missing"})
            elif _sha256_file(path) != expected:
                problems.append({"pack": pack_name, "path": rel, "reason": "drift"})
    return (EXIT_BLOCKED if problems else EXIT_OK), problems


def remove_pack(home: Path, name: str) -> tuple[int, dict]:
    """Delete locked files whose hash still matches; keep and report the rest."""
    home = Path(home)
    lock = read_lock(home)
    if name not in lock:
        raise ConfigError(f"no installed pack named {name!r}")
    entry = lock[name]
    files = entry.get("files") if isinstance(entry, dict) else None
    if not isinstance(files, dict):
        raise ConfigError(f"lock entry for {name!r} has no file map")
    removed: list[str] = []
    kept: list[str] = []
    missing: list[str] = []
    for rel, expected in files.items():
        path = home / rel
        if not path.is_file():
            missing.append(rel)
        elif _sha256_file(path) != expected:
            kept.append(rel)
        else:
            path.unlink()
            removed.append(rel)
    del lock[name]
    write_lock(home, lock)
    _prune_empty_dirs(home, removed)
    report = {
        "pack": name,
        "removed": sorted(removed),
        "kept": sorted(kept),
        "missing": sorted(missing),
    }
    return (EXIT_BLOCKED if kept else EXIT_OK), report


def _prune_empty_dirs(home: Path, removed: Iterable[str]) -> None:
    """Remove now-empty directories touched by ``removed`` (never a home root)."""
    protected = {"recipes", "verifiers", "config", "config/skills", "."}
    parents: set[Path] = set()
    for rel in removed:
        parent = (home / rel).parent
        while _within(parent, home) and parent != home:
            parents.add(parent)
            parent = parent.parent
    for directory in sorted(parents, key=lambda p: len(p.parts), reverse=True):
        rel = directory.relative_to(home).as_posix()
        if rel in protected:
            continue
        try:
            next(directory.iterdir())
        except StopIteration:
            try:
                directory.rmdir()
            except OSError:
                pass
        except OSError:
            pass

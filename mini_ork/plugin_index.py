"""Remote plugin indexes: fetch, pin, cache and merge.

`mini-ork plugin install <name>` resolves a name from
``<home>/config/plugin-index.yaml``. A marketplace also wants shared indexes
fetched from a URL, so ``<home>/config/plugins.yaml`` may carry an ``indexes``
list. This module owns everything about those remote indexes:

* **scheme guard** — HTTPS only, with ``http`` allowed for loopback hosts
  (``127.0.0.1``, ``::1``, ``localhost``) so a laptop can point at a local
  fixture while a non-loopback plaintext URL is refused;
* **fetch guards** — redirects are never followed, the body is capped at 1 MiB
  and the timeout is 15 s;
* **caching** — the fetched bytes live at
  ``<home>/cache/plugin-index/<sha256(url)>.yaml`` (mode 0600, written
  atomically) with a sibling ``.meta.json`` recording ``fetched_at``; a failed
  fetch falls back to the cache and says how old it is;
* **pinning** — the optional ``sha256`` in ``plugins.yaml`` is the SHA-256 of
  the fetched bytes; the secure tier requires it on every remote index;
* **the merged view** — local index first, then remote indexes in order, first
  definition of a name wins; a later duplicate is reported as shadowed in the
  simple tier and is a config error in the secure tier. A *malformed* first
  definition still claims its name: a later index cannot fill the gap with an
  entry of the same name (that would let a type slip like ``version: 1.0``
  silently redirect an install to another index's git source), so resolving
  that name reports the malformed entry's error.

Everything raises :class:`PluginIndexError` (a :class:`mini_ork.packs.ConfigError`)
for a configuration problem, so the CLI renders it as a one-line exit-2 message.
A *fetch* problem instead falls back to the cache, or — when there is no cache —
either warns and skips the index (a normal listing) or fails cleanly
(``--refresh``, where the user explicitly asked for a live fetch).
"""

from __future__ import annotations

import hashlib
import http.client
import json
import os
import sys
import tempfile
import time
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import urlsplit

import yaml

from mini_ork import packs

#: The cap on a fetched index body, in bytes (1 MiB).
MAX_BYTES = 1024 * 1024

#: The fetch timeout, in seconds.
FETCH_TIMEOUT = 15.0

#: A cached index younger than this is used without a network round-trip.
CACHE_TTL = 3600.0

#: Hosts for which plaintext ``http`` is allowed (a loopback fixture or daemon).
_LOOPBACK_HOSTS = {"127.0.0.1", "::1", "localhost"}

#: Keys an index entry may carry. Anything else is a warning, not an error.
_ENTRY_KEYS = {"git", "ref", "sha256", "path", "description", "version", "tags", "homepage"}


class PluginIndexError(packs.ConfigError):
    """A remote-index configuration problem (bad URL, missing pin, bad entry)."""


class _FetchError(Exception):
    """A transient fetch problem that may fall back to the cache."""


@dataclass
class MergedEntry:
    """One winning index entry and where it came from."""

    name: str
    entry: dict
    source: str
    kind: str  # "local" | "remote"


@dataclass
class MergedIndex:
    """The merged view of every configured index."""

    tier: str
    entries: dict[str, MergedEntry] = field(default_factory=dict)
    shadowed: list[dict] = field(default_factory=list)
    #: name → validation message for an entry that was skipped as invalid. The
    #: entry is a config error when *that name* is resolved, but it never poisons
    #: the rest of the merged view (a third-party index must not break local
    #: packs). The invalid entry still *claims* its name, so a later index cannot
    #: define it instead — see :func:`_add_index_entry`.
    errors: dict[str, str] = field(default_factory=dict)
    #: The indexes that were actually configured (local first, then the remote
    #: URLs), so a caller can tell "no index at all" from "no such entry".
    sources: list[str] = field(default_factory=list)


# ─────────────────────────────────────────────────────────────────────────────
# cache
# ─────────────────────────────────────────────────────────────────────────────


def cache_key(url: str) -> str:
    """The cache key the kickoff pins: sha256 of the URL string."""
    return hashlib.sha256(url.encode("utf-8")).hexdigest()


def _cache_paths(home: Path, url: str) -> tuple[Path, Path]:
    root = Path(home) / "cache" / "plugin-index"
    key = cache_key(url)
    return root / f"{key}.yaml", root / f"{key}.meta.json"


def _atomic_write(path: Path, data: bytes, mode: int = 0o600) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", dir=str(path.parent))
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(data)
        os.chmod(tmp_name, mode)
        os.replace(tmp_name, path)
    except BaseException:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


def _write_cache(home: Path, url: str, data: bytes) -> None:
    yaml_path, meta_path = _cache_paths(home, url)
    _atomic_write(yaml_path, data)
    meta = {
        "url": url,
        "sha256": hashlib.sha256(data).hexdigest(),
        "fetched_at": time.time(),
        "fetched_at_iso": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
    }
    _atomic_write(
        meta_path, (json.dumps(meta, sort_keys=True) + "\n").encode("utf-8")
    )


def _read_cache(home: Path, url: str) -> tuple[bytes, float | None] | None:
    """The cached bytes and their age in seconds, or ``None`` without a cache."""
    yaml_path, meta_path = _cache_paths(home, url)
    try:
        data = yaml_path.read_bytes()
    except OSError:
        return None
    age: float | None = None
    try:
        meta = json.loads(meta_path.read_text(encoding="utf-8"))
        fetched_at = meta.get("fetched_at") if isinstance(meta, dict) else None
        if isinstance(fetched_at, (int, float)) and not isinstance(fetched_at, bool):
            age = max(0.0, time.time() - float(fetched_at))
    except (OSError, ValueError):
        age = None
    return data, age


def _format_age(age: float | None) -> str:
    if age is None:
        return "unknown age"
    seconds = int(max(0, age))
    if seconds < 120:
        return f"{seconds}s"
    minutes = seconds // 60
    if minutes < 120:
        return f"{minutes}m"
    return f"{minutes // 60}h"


# ─────────────────────────────────────────────────────────────────────────────
# fetch
# ─────────────────────────────────────────────────────────────────────────────


def check_url(url: str):
    """Split ``url``, refusing anything but HTTPS (or loopback HTTP)."""
    try:
        parts = urlsplit(url)
        host = parts.hostname
        parts.port  # an invalid port raises ValueError here
    except ValueError as exc:
        raise PluginIndexError(f"invalid index URL {url!r}: {exc}") from exc
    if not host:
        # ``https:///x.yaml`` parses with an empty host; without this guard the
        # fetch would hand ``None`` to HTTPSConnection and crash with a
        # traceback instead of the one-line config error.
        raise PluginIndexError(f"invalid index URL {url!r}: no host")
    scheme = parts.scheme.lower()
    if scheme == "https":
        return parts
    if scheme == "http":
        if host not in _LOOPBACK_HOSTS:
            raise PluginIndexError(
                f"refusing index URL {url}: http is allowed only for loopback "
                f"hosts ({', '.join(sorted(_LOOPBACK_HOSTS))}); use https"
            )
        return parts
    raise PluginIndexError(
        f"refusing index URL {url}: only https is allowed "
        "(http only for loopback hosts)"
    )


def _fetch(url: str, parts=None) -> bytes:
    """Fetch one index body, enforcing no-redirect, the cap and the timeout."""
    if parts is None:
        parts = check_url(url)
    host = parts.hostname
    port = parts.port
    path = parts.path or "/"
    if parts.query:
        path = f"{path}?{parts.query}"

    if parts.scheme.lower() == "https":
        conn = http.client.HTTPSConnection(host, port, timeout=FETCH_TIMEOUT)
    else:
        conn = http.client.HTTPConnection(host, port, timeout=FETCH_TIMEOUT)

    try:
        conn.request(
            "GET",
            path,
            headers={"Accept": "application/x-yaml, text/yaml, */*"},
        )
        response = conn.getresponse()
        status = response.status
        if 300 <= status < 400:
            raise _FetchError(
                f"an index fetch must not follow redirects (HTTP {status} from {url})"
            )
        if status != 200:
            raise _FetchError(f"fetch of {url} failed: HTTP {status}")
        declared = response.getheader("Content-Length")
        if declared is not None:
            try:
                if int(declared) > MAX_BYTES:
                    raise _FetchError(
                        f"index at {url} is larger than the 1 MiB cap"
                    )
            except ValueError:
                pass
        chunks: list[bytes] = []
        total = 0
        while True:
            chunk = response.read(65536)
            if not chunk:
                break
            total += len(chunk)
            if total > MAX_BYTES:
                raise _FetchError(f"index at {url} is larger than the 1 MiB cap")
            chunks.append(chunk)
        return b"".join(chunks)
    except _FetchError:
        raise
    except (OSError, http.client.HTTPException) as exc:
        raise _FetchError(f"fetch of {url} failed: {type(exc).__name__}: {exc}") from exc
    finally:
        conn.close()


def _resolve_remote(
    home: Path,
    url: str,
    pin: str | None,
    *,
    refresh: bool,
    tier: str,
    err,
) -> bytes | None:
    """Bytes for a remote index, or ``None`` when the index should be skipped."""
    parts = check_url(url)
    cached = _read_cache(home, url)

    if cached is not None and not refresh:
        data, age = cached
        if age is not None and age < CACHE_TTL and _pin_problem(
            data, pin, url, tier
        ) is None:
            # A fresh cache that still satisfies the pin needs no round-trip.
            return data
        # A stale cache — or a fresh one that fails a pin the user just bumped —
        # is refreshed below; on failure the cache is the fallback.

    try:
        data = _fetch(url, parts)
    except _FetchError as exc:
        if cached is not None:
            data, age = cached
            err.write(
                f"warning: using cached index for {url} "
                f"({_format_age(age)} old); {exc}\n"
            )
            return _check_pin(data, url, pin, tier, err)
        if refresh:
            raise PluginIndexError(f"{exc}; there is no cached copy to fall back to")
        err.write(f"warning: {exc}; index skipped\n")
        return None

    checked = _check_pin(data, url, pin, tier, err)
    if checked is None:
        return None
    _write_cache(home, url, checked)
    return checked


def _pin_problem(
    data: bytes, pin: str | None, url: str, tier: str
) -> str | None:
    """The reason ``data`` fails ``pin``, or ``None`` when it satisfies it."""
    if pin is None:
        if tier == "secure":
            return (
                f"remote index {url} has no sha256 pin; "
                "the secure tier requires one"
            )
        return None
    actual = hashlib.sha256(data).hexdigest()
    if actual != pin:
        return f"refusing index {url}: sha256 is {actual}, pinned {pin}"
    return None


def _check_pin(
    data: bytes, url: str, pin: str | None, tier: str, err
) -> bytes | None:
    """Validated bytes, or ``None`` when the simple tier skips a wrong pin.

    In the secure tier a missing or mismatched pin is a config error, not a
    warning: a tampered or silently changed index must stop the command.
    """
    problem = _pin_problem(data, pin, url, tier)
    if problem is None:
        return data
    if tier == "secure":
        raise PluginIndexError(problem)
    err.write(f"warning: {problem}\n")
    return None


# ─────────────────────────────────────────────────────────────────────────────
# validation and merge
# ─────────────────────────────────────────────────────────────────────────────


def _warn(err, message: str) -> None:
    err.write(f"warning: {message}\n")


def _validate_entry(label: str, name: str, entry) -> None:
    if not isinstance(entry, dict):
        raise PluginIndexError(f"{label}: entry {name!r} must be a mapping")
    git = entry.get("git")
    if not isinstance(git, str) or not git.strip():
        raise PluginIndexError(f"{label}: entry {name!r} has no `git`")
    # ``ref`` and ``sha256`` are read as strings downstream (pinning, JSON
    # rendering). An unquoted YAML date parses as a ``datetime.date`` and a
    # ``!!set`` as a ``set``; type-checking here turns either into that entry's
    # config error instead of a ``TypeError`` out of ``search``/``info``.
    if "ref" in entry and not isinstance(entry["ref"], str):
        raise PluginIndexError(
            f"{label}: entry {name!r} has a non-string `ref`"
        )
    if "sha256" in entry and packs._normalise_sha(entry["sha256"]) is None:
        raise PluginIndexError(
            f"{label}: entry {name!r} has an invalid `sha256`"
        )
    if "path" in entry:
        if not isinstance(entry["path"], str):
            raise PluginIndexError(f"{label}: entry {name!r} has a non-string `path`")
        try:
            packs._validate_subdir(entry["path"])
        except packs.ConfigError as exc:
            raise PluginIndexError(f"{label}: entry {name!r} {exc}") from exc
    for key in ("description", "version", "homepage"):
        if key in entry and not isinstance(entry[key], str):
            raise PluginIndexError(
                f"{label}: entry {name!r} has a non-string `{key}`"
            )
    if "tags" in entry:
        tags = entry["tags"]
        if not isinstance(tags, list) or not all(
            isinstance(tag, str) for tag in tags
        ):
            raise PluginIndexError(
                f"{label}: entry {name!r} `tags` must be a list of strings"
            )


def _warn_unknown_keys(label: str, name: str, entry: dict, err) -> None:
    for key in sorted(set(entry) - _ENTRY_KEYS):
        _warn(err, f"{label}: entry {name!r} has unknown key `{key}`")


def _add_index_entry(
    entries: dict[str, MergedEntry],
    shadowed: list[dict],
    errors: dict[str, str],
    claims: dict[str, str],
    name: str,
    entry,
    label: str,
    kind: str,
    tier: str,
    err,
) -> None:
    """Merge one index entry, honouring first-definition-wins.

    An entry that fails validation is skipped (it never poisons the other
    names), but it still claims its name: a later index defining the same name
    is a shadowed duplicate in the simple tier and a config error in the secure
    tier, never a silent replacement. Otherwise a one-character type slip in a
    local override (``version: 1.0`` parsed as a float) would resolve to the
    remote index's git source instead of failing.
    """
    try:
        _validate_entry(label, name, entry)
    except PluginIndexError as exc:
        problem: str | None = str(exc)
    else:
        problem = None
        _warn_unknown_keys(label, name, entry, err)

    kept = entries[name].source if name in entries else claims.get(name)
    if kept is not None:
        if tier == "secure":
            raise PluginIndexError(
                f"duplicate pack name {name!r}: defined in {kept} and "
                f"{label}; the secure tier refuses duplicates across indexes"
            )
        shadowed.append({"name": name, "kept": kept, "shadowed_by": label})
        if problem is not None:
            _warn(err, f"{problem}; skipping that entry")
        return

    if problem is not None:
        errors[name] = problem
        claims[name] = label
        _warn(err, f"{problem}; skipping that entry")
        return

    entries[name] = MergedEntry(name=name, entry=entry, source=label, kind=kind)


def _load_local(
    home: Path, tier: str, entries, shadowed, errors, claims, err
) -> None:
    path = Path(home) / "config" / "plugin-index.yaml"
    if not path.is_file():
        return
    data, parse_error = packs._safe_yaml(path)
    if parse_error is not None:
        raise PluginIndexError(f"invalid plugin-index.yaml: {parse_error}")
    packs_map = data.get("packs") if isinstance(data, dict) else None
    if not isinstance(packs_map, dict):
        raise PluginIndexError("plugin-index.yaml: missing a `packs:` map")
    for name, entry in packs_map.items():
        if not isinstance(name, str) or not name.strip():
            raise PluginIndexError(
                "plugin-index.yaml: every pack name must be a non-empty string"
            )
        _add_index_entry(
            entries,
            shadowed,
            errors,
            claims,
            name,
            entry,
            "plugin-index.yaml",
            "local",
            tier,
            err,
        )


def _remote_configs(
    home: Path, tier: str, err
) -> list[tuple[str, str | None]]:
    path = Path(home) / "config" / "plugins.yaml"
    if not path.is_file():
        return []
    data, parse_error = packs._safe_yaml(path)
    if parse_error is not None:
        raise PluginIndexError(f"invalid config/plugins.yaml: {parse_error}")
    if not isinstance(data, dict):
        raise PluginIndexError("config/plugins.yaml: expected a mapping")
    indexes = data.get("indexes")
    if indexes is None:
        return []
    if not isinstance(indexes, list):
        raise PluginIndexError("config/plugins.yaml: `indexes` must be a list")
    configs: list[tuple[str, str | None]] = []
    for item in indexes:
        if not isinstance(item, dict):
            raise PluginIndexError(
                "config/plugins.yaml: every `indexes` item must be a mapping"
            )
        url = item.get("url")
        if not isinstance(url, str) or not url.strip():
            raise PluginIndexError(
                "config/plugins.yaml: every `indexes` item needs a `url`"
            )
        # A misspelled key (``sah256`` for ``sha256``) would otherwise silently
        # disable pinning. The simple tier warns once per unknown key and keeps
        # going; the secure tier fails closed. Sort with ``key=str`` because
        # YAML allows a non-string key (``1: x``), which would otherwise make
        # ``sorted`` raise ``TypeError`` on the mixed list.
        unknown = sorted(set(item) - {"url", "sha256"}, key=str)
        if unknown:
            if tier == "secure":
                raise PluginIndexError(
                    "config/plugins.yaml: unknown `indexes` key(s) "
                    f"{unknown}; allowed: url, sha256"
                )
            for key in unknown:
                _warn(
                    err, f"config/plugins.yaml: unknown `indexes` key `{key}`"
                )
        check_url(url)
        pin = packs._normalise_sha(item.get("sha256"))
        if tier == "secure" and pin is None:
            raise PluginIndexError(
                f"config/plugins.yaml: remote index {url} has no sha256 pin; "
                "the secure tier requires one"
            )
        configs.append((url, pin))
    return configs


def _parse_remote(body: bytes, label: str) -> dict:
    try:
        data = yaml.safe_load(body)
    except Exception as exc:  # a parse failure is a finding, not a default
        raise PluginIndexError(f"{label}: invalid YAML: {exc}") from exc
    packs_map = data.get("packs") if isinstance(data, dict) else None
    if not isinstance(packs_map, dict):
        raise PluginIndexError(f"{label}: missing a `packs:` map")
    return packs_map


def load_merged_index(
    home: Path, *, refresh: bool = False, err=None
) -> MergedIndex:
    """The merged view: local index, then remote indexes in declared order."""
    err = sys.stderr if err is None else err
    home = Path(home)
    tier = packs.load_tier(home)
    entries: dict[str, MergedEntry] = {}
    shadowed: list[dict] = []
    errors: dict[str, str] = {}
    # name → source label of an entry that claimed the name but failed
    # validation. Kept separate from ``errors`` so a later definition can still
    # be told it is a duplicate.
    claims: dict[str, str] = {}
    sources: list[str] = []

    if (home / "config" / "plugin-index.yaml").is_file():
        sources.append("plugin-index.yaml")
    _load_local(home, tier, entries, shadowed, errors, claims, err)
    for url, pin in _remote_configs(home, tier, err):
        sources.append(url)
        body = _resolve_remote(
            home, url, pin, refresh=refresh, tier=tier, err=err
        )
        if body is None:
            continue
        for name, entry in _parse_remote(body, url).items():
            if not isinstance(name, str) or not name.strip():
                raise PluginIndexError(
                    f"{url}: every pack name must be a non-empty string"
                )
            # A malformed entry in a (possibly third-party) remote index is that
            # entry's error: warn, skip it, and keep resolving the rest — but it
            # still claims its name against later indexes.
            _add_index_entry(
                entries,
                shadowed,
                errors,
                claims,
                name,
                entry,
                url,
                "remote",
                tier,
                err,
            )

    for item in shadowed:
        _warn(
            err,
            f"pack {item['name']!r} from {item['shadowed_by']} is shadowed by "
            f"the earlier definition in {item['kept']}",
        )
    return MergedIndex(
        tier=tier,
        entries=entries,
        shadowed=shadowed,
        errors=errors,
        sources=sources,
    )


def entry_is_pinned(entry: dict) -> bool:
    """Pinned = a full 40-hex ``ref`` *and* a ``sha256``."""
    ref = entry.get("ref")
    return (
        isinstance(ref, str)
        and bool(packs._SHA_RE.match(ref))
        and packs._normalise_sha(entry.get("sha256")) is not None
    )

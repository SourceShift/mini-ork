"""Scoped, expiring, revocable API keys for mini-ork.

A standalone key store — no HTTP wiring and no ``state.db``. Keys are minted as
``mok_<key_id>_<secret>`` and only an HMAC-SHA256 digest of the secret is kept
at rest, so a leaked store cannot be replayed. The token is returned exactly
once and is never written, logged, or accepted as an argument.

Two tiers, chosen by ``<home>/config/apikeys.yaml``:

* ``simple`` — the laptop default. The pepper lives in
  ``<home>/config/apikeys.pepper`` (mode ``0o600``), created on the first
  :func:`create_key`. No server, no secret store, no network round-trip.
* ``secure`` — the shared-deployment tier. The pepper resolves as
  ``MO_APIKEY_PEPPER`` through :func:`mini_ork.dispatch.vault.vault_environment`,
  and the vault chain must include a protected backend (``sops``, ``command``
  or ``openbao``). A misconfiguration fails closed with
  :class:`ApiKeyConfigError`; the HTTP layer maps that to a 503.

Switching tiers (or rotating the pepper) changes the pepper, so every existing
key stops verifying and must be re-issued.
"""
from __future__ import annotations

import contextlib
import hashlib
import hmac
import json
import os
import re
import secrets
import tempfile
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import ClassVar, Iterator

import yaml

__all__ = [
    "ApiKeyConfigError",
    "KeyCheck",
    "ROLES",
    "bearer_token",
    "create_key",
    "list_keys",
    "load_tier",
    "revoke_key",
    "set_role",
    "tier_status",
    "verify_key",
]


class ApiKeyConfigError(Exception):
    """A tier or pepper configuration problem. Fail closed; never fail open."""


ROLES = ("viewer", "operator", "admin")
"""Assignable roles, weakest first. A key may carry one, a scope, or both."""


@dataclass(frozen=True)
class KeyCheck:
    """The outcome of :func:`verify_key`.

    ``reason`` is one of ``ok``, ``malformed``, ``unknown_key``, ``revoked``,
    ``expired``, ``bad_secret``, ``scope_denied`` or ``no_keys``.

    ``role`` is the role recorded on the key (``None`` when it has none). It is
    declared as a :class:`typing.ClassVar` rather than a dataclass field: the
    frozen five-field record is a compatibility contract pinned by
    ``tests/unit/test_apikeys_py.py``, while callers still read ``check.role``.
    The class default answers ``None``; :func:`verify_key` attaches the per-key
    role with ``object.__setattr__`` so a frozen instance is never mutated via
    its normal setter.
    """

    ok: bool
    key_id: str | None
    label: str | None
    scopes: tuple[str, ...]
    reason: str

    role: ClassVar[str | None] = None


_TOKEN_RE = re.compile(r"^mok_([0-9a-f]{12})_([A-Za-z0-9_-]{43})$")
_SCOPE_ID_RE = re.compile(r"^[a-z0-9][a-z0-9-]{0,63}$")

_STORE_VERSION = 1
_SIMPLE_PEPPER_BYTES = 32
_SECURE_DEFAULT_EXPIRY_DAYS = 90
_SECURE_MAX_EXPIRY_DAYS = 365
_RECIPE_PREFIX = "recipe:"


# ── paths ────────────────────────────────────────────────────────────────────


def _store_path(home: Path) -> Path:
    return Path(home) / "apikeys.json"


def _lock_path(home: Path) -> Path:
    return Path(home) / "apikeys.json.lock"


def _config_dir(home: Path) -> Path:
    return Path(home) / "config"


def _tier_path(home: Path) -> Path:
    return _config_dir(home) / "apikeys.yaml"


def _pepper_path(home: Path) -> Path:
    return _config_dir(home) / "apikeys.pepper"


# ── atomic writes ────────────────────────────────────────────────────────────


def _write_atomic(path: Path, content: str) -> None:
    """Write ``content`` to ``path`` at mode ``0o600`` via a same-dir temp file.

    The temp file lives in the destination directory so :func:`os.replace` is a
    same-filesystem rename — atomic — and never a copy that a concurrent reader
    could observe half-written.
    """
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=str(path.parent), prefix=f".{path.name}.", suffix=".tmp")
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


@contextlib.contextmanager
def _write_lock(home: Path) -> Iterator[None]:
    """Serialise store writers with an ``fcntl.flock``.

    ``fcntl`` is POSIX-only; on a platform without it the lock is skipped rather
    than making the store unusable. Readers never take this lock — atomic
    ``os.replace`` already gives them a consistent file.
    """
    home = Path(home)
    home.mkdir(parents=True, exist_ok=True)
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


# ── store ────────────────────────────────────────────────────────────────────


def _load_store(home: Path) -> dict:
    path = _store_path(home)
    try:
        raw = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return {"version": _STORE_VERSION, "keys": {}}
    except OSError as exc:
        raise ApiKeyConfigError(
            f"could not read the API key store at {path}: {exc.strerror or exc}"
        ) from None
    try:
        data = json.loads(raw)
    except (ValueError, TypeError):
        raise ApiKeyConfigError(
            f"the API key store at {path} is not valid JSON; move it aside and re-issue keys"
        ) from None
    if not isinstance(data, dict) or not isinstance(data.get("keys", {}), dict):
        raise ApiKeyConfigError(f"the API key store at {path} has an unexpected shape")
    data.setdefault("version", _STORE_VERSION)
    data.setdefault("keys", {})
    return data


def _save_store(home: Path, store: dict) -> None:
    _write_atomic(_store_path(home), json.dumps(store, indent=2, sort_keys=True) + "\n")


# ── tier ─────────────────────────────────────────────────────────────────────


def load_tier(home: Path) -> str:
    """Read the tier from ``<home>/config/apikeys.yaml``; a missing file is ``simple``."""
    path = _tier_path(home)
    try:
        text = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return "simple"
    except OSError as exc:
        raise ApiKeyConfigError(f"could not read {path}: {exc.strerror or exc}") from None
    try:
        data = yaml.safe_load(text)
    except yaml.YAMLError:
        raise ApiKeyConfigError(
            f"{path} is not valid YAML; set 'tier: simple' or 'tier: secure'"
        ) from None
    if not isinstance(data, dict) or "tier" not in data:
        raise ApiKeyConfigError(f"{path} must set 'tier: simple' or 'tier: secure'")
    tier = data["tier"]
    if tier not in ("simple", "secure"):
        raise ApiKeyConfigError(
            f"{path} sets an unknown tier {tier!r}; use 'simple' or 'secure'"
        )
    return tier


# ── pepper ───────────────────────────────────────────────────────────────────


def _pepper_key(text: str) -> bytes:
    return text.strip().encode("utf-8")


def _read_simple_pepper(home: Path) -> str | None:
    """The simple-tier pepper as hex text, or ``None`` when no file exists.

    Never creates the file — that is :func:`create_key`'s job, so verification
    on a fresh home reports ``no_keys`` instead of minting a key store.
    """
    path = _pepper_path(home)
    try:
        text = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return None
    except OSError as exc:
        raise ApiKeyConfigError(
            f"could not read the simple-tier pepper at {path}: {exc.strerror or exc}"
        ) from None
    stripped = text.strip()
    try:
        raw = bytes.fromhex(stripped)
    except ValueError:
        raise ApiKeyConfigError(
            f"the simple-tier pepper at {path} is not valid hex; delete it to mint a "
            f"new one (this invalidates existing keys)"
        ) from None
    if len(raw) != _SIMPLE_PEPPER_BYTES:
        raise ApiKeyConfigError(
            f"the simple-tier pepper at {path} must be {_SIMPLE_PEPPER_BYTES} bytes "
            f"({_SIMPLE_PEPPER_BYTES * 2} hex chars)"
        )
    return stripped


def _ensure_simple_pepper(home: Path) -> str:
    existing = _read_simple_pepper(home)
    if existing is not None:
        return existing
    text = secrets.token_hex(_SIMPLE_PEPPER_BYTES)
    _write_atomic(_pepper_path(home), text + "\n")
    return text


def _vault_env():
    """The vault seam. Tests monkeypatch this name, never the vault module."""
    from mini_ork.dispatch.vault import vault_environment

    return vault_environment()


def _secure_pepper() -> str:
    """Resolve ``MO_APIKEY_PEPPER`` through a protected vault chain, or fail closed.

    Every vault interaction is converted to :class:`ApiKeyConfigError`: a bad
    ``vault.yaml``, a failing sops/command/openbao backend, or a readiness probe
    error must reach the caller as the one configuration error its HTTP layer
    maps to a 503. The conversion drops the chained cause and names only the
    failure class, so no value (a token, a secret, the pepper) can ride along.
    """
    from mini_ork.dispatch.secrets import SecretStoreError

    try:
        env = _vault_env()
        # Check protection before resolving: an env/file-only chain is the
        # simple tier's store, so its value must not be accepted as the pepper.
        gap = env.protection_gap()
        value = None if gap is not None else env.resolve("MO_APIKEY_PEPPER")
    except SecretStoreError as exc:
        raise ApiKeyConfigError(
            f"the secure apikeys tier could not read the vault ({type(exc).__name__}); "
            "run 'mini-ork vault status' to see which backend is failing"
        ) from None
    if gap is not None:
        raise ApiKeyConfigError(
            "the secure apikeys tier needs the vault chain to include a 'sops', "
            "'command' or 'openbao' backend; an env/file-only chain is the simple "
            "tier's store"
        )
    if value is None or not str(value).strip():
        raise ApiKeyConfigError(
            "the secure apikeys tier needs MO_APIKEY_PEPPER to resolve; run "
            "'mini-ork vault which MO_APIKEY_PEPPER' to see where it should come from"
        )
    return str(value)


def _pepper_material_for_create(home: Path, tier: str) -> bytes:
    if tier == "simple":
        return _pepper_key(_ensure_simple_pepper(home))
    return _pepper_key(_secure_pepper())


def _pepper_material_for_verify(home: Path, tier: str) -> bytes | None:
    if tier == "simple":
        text = _read_simple_pepper(home)
        return None if text is None else _pepper_key(text)
    return _pepper_key(_secure_pepper())


# ── time ─────────────────────────────────────────────────────────────────────


def _to_utc(moment: datetime | None) -> datetime:
    if moment is None:
        return datetime.now(timezone.utc)
    if moment.tzinfo is None:
        return moment.replace(tzinfo=timezone.utc)
    return moment.astimezone(timezone.utc)


def _iso(moment: datetime) -> str:
    return _to_utc(moment).isoformat()


def _parse_iso(value: str) -> datetime:
    parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


def _is_expired(expires_at, now: datetime) -> bool:
    """Whether ``expires_at`` is past. An unreadable value counts as expired.

    Failing closed here matters: a corrupt or hand-edited ``expires_at`` must
    never turn a key into one that lives forever. ``None``/``""`` still means
    "no expiry" — that is the simple tier's documented default, not corruption.
    """
    if not expires_at:
        return False
    try:
        expires = _parse_iso(expires_at)
    except (ValueError, TypeError):
        return True
    return now > expires


# ── scope / expiry policy ────────────────────────────────────────────────────


def _validated_role(role) -> str | None:
    """``role`` as a known role name, or ``None`` (no role). Anything else raises."""
    if role is None:
        return None
    if not isinstance(role, str) or role not in ROLES:
        raise ValueError(
            f"invalid role {role!r}; use one of {', '.join(ROLES)} or none"
        )
    return role


def _validated_scopes(scopes, tier: str, *, allow_empty: bool = False) -> list[str]:
    """Validate ``scopes``; an empty list is only accepted with ``allow_empty``.

    A key may carry recipe scopes, a role, or both (team mode). A role-only key
    legitimately has no scopes, so :func:`create_key` passes ``allow_empty`` when
    a role was given. A key with neither is still rejected: it could authenticate
    nothing.
    """
    if not isinstance(scopes, (list, tuple)):
        raise ValueError("scopes must be a list or tuple of strings")
    if not scopes:
        if allow_empty:
            return []
        raise ValueError("at least one scope is required (e.g. recipe:code-fix)")
    checked: list[str] = []
    for scope in scopes:
        if not isinstance(scope, str):
            raise ValueError("scopes must be strings")
        if scope == "*":
            if tier == "secure":
                raise ValueError("secure tier keys must name recipes; '*' is not allowed")
            checked.append("*")
            continue
        if scope.startswith(_RECIPE_PREFIX) and _SCOPE_ID_RE.match(scope[len(_RECIPE_PREFIX):]):
            checked.append(scope)
            continue
        raise ValueError(
            f"invalid scope {scope!r}; use '*' (simple tier) or 'recipe:<id>'"
        )
    return checked


def _expiry_days(tier: str, expires_days: int | None) -> int | None:
    if tier == "simple":
        if expires_days is None:
            return None
        if expires_days < 1:
            raise ValueError("expires_days must be at least 1")
        return expires_days
    if expires_days is None:
        return _SECURE_DEFAULT_EXPIRY_DAYS
    if expires_days < 1 or expires_days > _SECURE_MAX_EXPIRY_DAYS:
        raise ValueError(
            f"expires_days must be between 1 and {_SECURE_MAX_EXPIRY_DAYS} in the secure tier"
        )
    return expires_days


# ── records ──────────────────────────────────────────────────────────────────


def _status(entry: dict, now: datetime) -> str:
    if entry.get("revoked_at"):
        return "revoked"
    if _is_expired(entry.get("expires_at"), now):
        return "expired"
    return "active"


def _public_record(key_id: str, entry: dict, now: datetime) -> dict:
    return {
        "key_id": key_id,
        "label": entry.get("label"),
        "role": entry.get("role"),
        "scopes": list(entry.get("scopes") or []),
        "created_at": entry.get("created_at"),
        "expires_at": entry.get("expires_at"),
        "revoked_at": entry.get("revoked_at"),
        "status": _status(entry, now),
    }


def _parse_token(token: str | None) -> tuple[str, str] | None:
    if not isinstance(token, str):
        return None
    match = _TOKEN_RE.match(token)
    if match is None:
        return None
    return match.group(1), match.group(2)


# ── public API ───────────────────────────────────────────────────────────────


def create_key(
    home: Path,
    *,
    label: str,
    scopes: list[str],
    expires_days: int | None = None,
    role: str | None = None,
    now: datetime | None = None,
) -> tuple[str, dict]:
    """Mint a key and return ``(token, public_record)``. The token is shown once.

    A key may carry recipe scopes, a role, or both. ``scopes`` may be empty only
    when ``role`` is given: a role-only key is a valid team-mode credential, but
    a key with neither a scope nor a role could authorize nothing and is
    rejected.
    """
    home = Path(home)
    # Validate the role before anything is written: a rejected value must leave
    # no pepper, no store entry and no key behind.
    checked_role = _validated_role(role)
    tier = load_tier(home)
    checked_scopes = _validated_scopes(scopes, tier, allow_empty=checked_role is not None)
    days = _expiry_days(tier, expires_days)

    created = _to_utc(now)
    created_at = _iso(created)
    expires_at = _iso(created + timedelta(days=days)) if days is not None else None

    with _write_lock(home):
        pepper_key = _pepper_material_for_create(home, tier)
        store = _load_store(home)
        # Draw the id inside the lock and regenerate on the (vanishingly rare)
        # collision, so a fresh mint can never silently replace a live key.
        key_id = secrets.token_hex(6)
        while key_id in store["keys"]:
            key_id = secrets.token_hex(6)
        secret = secrets.token_urlsafe(32)
        digest = hmac.new(pepper_key, secret.encode("utf-8"), hashlib.sha256).hexdigest()
        entry = {
            "label": label,
            "scopes": list(checked_scopes),
            "digest": digest,
            "created_at": created_at,
            "expires_at": expires_at,
            "revoked_at": None,
        }
        # Existing stores have no "role" key and read as null. A key minted
        # without a role keeps that same on-disk shape (the store's field set is
        # a compatibility contract), so only a real role is written.
        if checked_role is not None:
            entry["role"] = checked_role
        store["keys"][key_id] = entry
        _save_store(home, store)

    token = f"mok_{key_id}_{secret}"
    record = {
        "key_id": key_id,
        "label": label,
        "role": checked_role,
        "scopes": list(checked_scopes),
        "created_at": created_at,
        "expires_at": expires_at,
        "revoked_at": None,
        "status": "active",
    }
    return token, record


def list_keys(home: Path, *, now: datetime | None = None) -> list[dict]:
    """Public records for every key — never the digest, never the token."""
    home = Path(home)
    load_tier(home)
    moment = _to_utc(now)
    store = _load_store(home)
    return [
        _public_record(key_id, entry, moment)
        for key_id, entry in store["keys"].items()
    ]


def revoke_key(home: Path, key_id: str, *, now: datetime | None = None) -> bool:
    """Revoke ``key_id``. Unknown → ``False``; already revoked keeps the first stamp."""
    home = Path(home)
    moment = _to_utc(now)
    with _write_lock(home):
        store = _load_store(home)
        entry = store["keys"].get(key_id)
        if entry is None:
            return False
        if entry.get("revoked_at"):
            return True
        entry["revoked_at"] = _iso(moment)
        _save_store(home, store)
        return True


def set_role(home: Path, key_id: str, role: str | None) -> bool:
    """Set (or clear, with ``None``) the role on ``key_id``.

    Unknown id → ``False``. The write takes the same flock and atomic
    replace as every other store write, so it cannot interleave with a mint
    or a revoke. An invalid role raises :class:`ValueError` before the lock
    is taken.
    """
    checked_role = _validated_role(role)
    home = Path(home)
    with _write_lock(home):
        store = _load_store(home)
        entry = store["keys"].get(key_id)
        if entry is None:
            return False
        entry["role"] = checked_role
        _save_store(home, store)
        return True


def verify_key(
    home: Path,
    token: str | None,
    scope: str | None = None,
    *,
    now: datetime | None = None,
) -> KeyCheck:
    """Verify ``token`` (and, when given, ``scope``).

    Checks run parse → pepper/lookup → revoked → expired → digest → scope. A
    malformed token never raises; a secure-tier configuration problem does, so
    the caller fails closed.
    """
    home = Path(home)
    parsed = _parse_token(token)
    if parsed is None:
        return KeyCheck(ok=False, key_id=None, label=None, scopes=(), reason="malformed")
    key_id, secret = parsed

    tier = load_tier(home)
    pepper_key = _pepper_material_for_verify(home, tier)
    if pepper_key is None:
        return KeyCheck(ok=False, key_id=key_id, label=None, scopes=(), reason="no_keys")

    entry = _load_store(home)["keys"].get(key_id)
    if entry is None:
        return KeyCheck(ok=False, key_id=key_id, label=None, scopes=(), reason="unknown_key")

    scopes = tuple(entry.get("scopes") or ())
    label = entry.get("label")
    if entry.get("revoked_at"):
        return KeyCheck(ok=False, key_id=key_id, label=label, scopes=scopes, reason="revoked")

    moment = _to_utc(now)
    if _is_expired(entry.get("expires_at"), moment):
        return KeyCheck(ok=False, key_id=key_id, label=label, scopes=scopes, reason="expired")

    expected = entry.get("digest") or ""
    actual = hmac.new(pepper_key, secret.encode("utf-8"), hashlib.sha256).hexdigest()
    if not hmac.compare_digest(expected, actual):
        return KeyCheck(ok=False, key_id=key_id, label=label, scopes=scopes, reason="bad_secret")

    if scope is not None and "*" not in scopes and scope not in scopes:
        return KeyCheck(ok=False, key_id=key_id, label=label, scopes=scopes, reason="scope_denied")

    result = KeyCheck(ok=True, key_id=key_id, label=label, scopes=scopes, reason="ok")
    # role is a ClassVar (see the class docstring); attach the per-key value
    # without going through the frozen __setattr__.
    object.__setattr__(result, "role", entry.get("role"))
    return result


def bearer_token(authorization_header: str | None) -> str | None:
    """Extract the token from a ``Bearer <token>`` header, case-insensitively."""
    if not isinstance(authorization_header, str):
        return None
    parts = authorization_header.split(None, 1)
    if len(parts) != 2:
        return None
    scheme, value = parts[0], parts[1].strip()
    if scheme.lower() != "bearer" or not value:
        return None
    return value


def tier_status(home: Path) -> tuple[str, bool, str]:
    """``(tier, ready, detail)`` for the operator's ``mini-ork apikeys tier``.

    The detail never carries the pepper (or any part of it).
    """
    home = Path(home)
    tier = load_tier(home)
    if tier == "simple":
        if _read_simple_pepper(home) is None:
            return tier, False, "no simple-tier pepper yet; run 'mini-ork apikeys create' to mint one"
        return tier, True, "simple tier: pepper file present at config/apikeys.pepper"
    try:
        _secure_pepper()
    except ApiKeyConfigError as exc:
        return tier, False, str(exc)
    return tier, True, (
        "secure tier: MO_APIKEY_PEPPER resolves and the vault chain includes a "
        "protected backend"
    )

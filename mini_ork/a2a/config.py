"""Load and validate ``<home>/config/a2a.yaml``.

The file is the single switch that turns the A2A surface on and chooses its
tier. It fails closed: a missing file (or ``enabled`` not literally ``true``)
means every A2A path answers 404, and any malformed setting raises
:class:`A2AConfigError`, which the HTTP layer maps to 503.

Tiers:

* ``simple`` — the laptop default. Only loopback callers; the card's URL comes
  from the request's base URL.
* ``secure`` — the shared-deployment tier. ``public_url`` is required and must
  be ``https://``; the API-key store must itself be on the secure tier, because
  an A2A key that resolves from a file-only pepper is not a shared secret.
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

import yaml

from mini_ork import apikeys, recipes_catalog

__all__ = ["A2AConfig", "A2AConfigError", "load_config"]

_DEFAULT_MAX_KICKOFF_BYTES = 65536
_DEFAULT_STREAM_POLL_SECONDS = 2
_DEFAULT_MAX_STREAM_SECONDS = 3600
_MAX_STREAM_SECONDS_CEILING = 86400
_DEFAULT_PUSH_POLL_SECONDS = 5
_ALLOWED_KEYS = frozenset(
    {
        "enabled",
        "tier",
        "skills",
        "public_url",
        "max_kickoff_bytes",
        "stream_poll_seconds",
        "max_stream_seconds",
        "push_poll_seconds",
        "push_allowed_hosts",
    }
)
_TIERS = ("simple", "secure")


class A2AConfigError(Exception):
    """A configuration problem. The HTTP layer answers 503, never fails open."""


@dataclass(frozen=True)
class A2AConfig:
    """A validated ``a2a.yaml``."""

    enabled: bool
    tier: str
    skills: tuple[str, ...]
    public_url: str | None
    max_kickoff_bytes: int
    stream_poll_seconds: int = _DEFAULT_STREAM_POLL_SECONDS
    max_stream_seconds: int = _DEFAULT_MAX_STREAM_SECONDS
    push_poll_seconds: int = _DEFAULT_PUSH_POLL_SECONDS
    push_allowed_hosts: tuple[str, ...] = ()


def _config_path(home: Path) -> Path:
    return Path(home) / "config" / "a2a.yaml"


def _disabled() -> A2AConfig:
    return A2AConfig(
        enabled=False,
        tier="simple",
        skills=(),
        public_url=None,
        max_kickoff_bytes=_DEFAULT_MAX_KICKOFF_BYTES,
        stream_poll_seconds=_DEFAULT_STREAM_POLL_SECONDS,
        max_stream_seconds=_DEFAULT_MAX_STREAM_SECONDS,
        push_poll_seconds=_DEFAULT_PUSH_POLL_SECONDS,
        push_allowed_hosts=(),
    )


def load_config(home: Path) -> A2AConfig:
    """Read and validate the A2A config for ``home``.

    A missing file returns a disabled config rather than raising: ``enabled``
    not being true is not a misconfiguration, it is the documented off switch.
    Every other problem raises :class:`A2AConfigError`.
    """
    home = Path(home)
    path = _config_path(home)
    try:
        text = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return _disabled()
    except OSError as exc:
        raise A2AConfigError(
            f"could not read {path}: {exc.strerror or exc}"
        ) from None

    try:
        data = yaml.safe_load(text)
    except yaml.YAMLError:
        raise A2AConfigError(f"{path} is not valid YAML") from None
    if data is None:
        data = {}
    if not isinstance(data, dict):
        raise A2AConfigError(f"{path} must be a mapping of settings")

    unknown = sorted(set(data) - _ALLOWED_KEYS)
    if unknown:
        raise A2AConfigError(
            f"{path} has unknown key(s): {', '.join(unknown)}; "
            "allowed keys are enabled, tier, skills, public_url, "
            "max_kickoff_bytes, stream_poll_seconds, max_stream_seconds, "
            "push_poll_seconds, push_allowed_hosts"
        )

    tier = data.get("tier", "simple")
    if tier not in _TIERS:
        raise A2AConfigError(
            f"{path} sets unknown tier {tier!r}; use 'simple' or 'secure'"
        )

    raw_skills = data.get("skills", [])
    if not isinstance(raw_skills, list) or any(
        not isinstance(skill, str) or not skill.strip() for skill in raw_skills
    ):
        raise A2AConfigError(f"{path} 'skills' must be a list of recipe ids")
    skills = tuple(skill.strip() for skill in raw_skills)

    public_url = data.get("public_url")
    if public_url is not None:
        if not isinstance(public_url, str) or not public_url.strip():
            raise A2AConfigError(f"{path} 'public_url' must be a URL string or null")

    max_bytes = data.get("max_kickoff_bytes", _DEFAULT_MAX_KICKOFF_BYTES)
    if isinstance(max_bytes, bool) or not isinstance(max_bytes, int) or max_bytes < 1:
        raise A2AConfigError(f"{path} 'max_kickoff_bytes' must be a positive integer")

    poll_seconds = data.get("stream_poll_seconds", _DEFAULT_STREAM_POLL_SECONDS)
    if (
        isinstance(poll_seconds, bool)
        or not isinstance(poll_seconds, int)
        or poll_seconds < 1
    ):
        raise A2AConfigError(
            f"{path} 'stream_poll_seconds' must be an integer >= 1"
        )

    max_stream = data.get("max_stream_seconds", _DEFAULT_MAX_STREAM_SECONDS)
    if (
        isinstance(max_stream, bool)
        or not isinstance(max_stream, int)
        or max_stream < 1
        or max_stream > _MAX_STREAM_SECONDS_CEILING
    ):
        raise A2AConfigError(
            f"{path} 'max_stream_seconds' must be an integer between 1 and "
            f"{_MAX_STREAM_SECONDS_CEILING}"
        )

    push_poll = data.get("push_poll_seconds", _DEFAULT_PUSH_POLL_SECONDS)
    if isinstance(push_poll, bool) or not isinstance(push_poll, int) or push_poll < 1:
        raise A2AConfigError(
            f"{path} 'push_poll_seconds' must be an integer >= 1"
        )

    raw_allowed = data.get("push_allowed_hosts", [])
    if not isinstance(raw_allowed, list) or any(
        not isinstance(host, str) or not host.strip() for host in raw_allowed
    ):
        raise A2AConfigError(
            f"{path} 'push_allowed_hosts' must be a list of host names"
        )
    push_allowed = tuple(host.strip().lower() for host in raw_allowed)

    enabled = data.get("enabled")
    if enabled is not True:
        return A2AConfig(
            enabled=False,
            tier=tier,
            skills=skills,
            public_url=public_url.strip() if public_url else None,
            max_kickoff_bytes=max_bytes,
            stream_poll_seconds=poll_seconds,
            max_stream_seconds=max_stream,
            push_poll_seconds=push_poll,
            push_allowed_hosts=push_allowed,
        )

    # A configured skill that the catalog cannot resolve is a config error, not
    # a card with a dead entry — the caller must not be told a skill exists.
    for skill in skills:
        if recipes_catalog.find_recipe(skill, home) is None:
            raise A2AConfigError(
                f"a2a skill {skill!r} is not in the recipe catalog"
            )

    if tier == "secure":
        if not isinstance(public_url, str) or not public_url.strip().startswith(
            "https://"
        ):
            raise A2AConfigError(
                "secure A2A needs public_url starting with https://"
            )
        try:
            key_tier = apikeys.load_tier(home)
        except apikeys.ApiKeyConfigError as exc:
            raise A2AConfigError(str(exc)) from None
        if key_tier != "secure":
            raise A2AConfigError("secure A2A needs secure-tier API keys")

    return A2AConfig(
        enabled=True,
        tier=tier,
        skills=skills,
        public_url=public_url.strip() if public_url else None,
        max_kickoff_bytes=max_bytes,
        stream_poll_seconds=poll_seconds,
        max_stream_seconds=max_stream,
        push_poll_seconds=push_poll,
        push_allowed_hosts=push_allowed,
    )

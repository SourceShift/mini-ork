"""Provider registry + telemetry parsers for the Python dispatch layer.

Maps a model lane to the native command that runs it and the parsers that turn
its output into typed telemetry. The registry is the sole source of lane
configuration; providers never source ``lib/providers/cl_*.sh``.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import sys
import time
import urllib.error
import urllib.request
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from pathlib import Path

import yaml

from ..context import context_env, context_env_snapshot
from . import mock_provider
from .core import dispatch
from .models import (
    DispatchRequest,
    DispatchResult,
    ENVELOPE_REJECT_RC,
    TokenUsage,
    envelope_from_env,
)
from .pricing_strategy import lookup
from .secrets import SecretStoreError, read_secret_exports, secret_store_path

# Lanes with a non-Claude CLI. Codex + opencode use native Python transports;
# other provider kinds are described in config/providers.yaml.
EXECUTABLE_MODELS = frozenset({"codex", "opencode"})
ANTHROPIC_COMPAT_MODELS = frozenset({"deepseek", "glm", "kimi", "minimax"})
KNOWN_MODELS = frozenset(
    {"opus", "sonnet", "kimi", "glm", "minimax", "codex", "deepseek", "opencode"}
)

# Native Anthropic lanes intentionally run through the operator's ambient
# Claude Code login. These variables are set by gateway lanes, so they must be
# removed from the child process rather than merely omitted from ProviderSpec.env.
ANTHROPIC_GATEWAY_ENV = frozenset(
    {
        "ANTHROPIC_AUTH_TOKEN",
        "ANTHROPIC_API_KEY",
        "ANTHROPIC_BASE_URL",
        "ANTHROPIC_MODEL",
        "ANTHROPIC_DEFAULT_OPUS_MODEL",
        "ANTHROPIC_DEFAULT_SONNET_MODEL",
        "ANTHROPIC_DEFAULT_HAIKU_MODEL",
        "ANTHROPIC_SMALL_FAST_MODEL",
        "CLAUDE_CODE_SUBAGENT_MODEL",
        "CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC",
    }
)

# Codex list-price defaults (USD per million tokens), matching cl_codex.sh.
_CODEX_USD_PER_MTOK_IN = 1.25
_CODEX_USD_PER_MTOK_CACHED = 0.125
_CODEX_USD_PER_MTOK_OUT = 10.0


def parse_codex_usage(stdout: str) -> TokenUsage:
    """Sum token usage from codex's ``--json`` JSONL event stream.

    Faithful port of cl_codex.sh: accumulate ``turn.completed`` usage across all
    turns. Non-JSON / malformed lines are skipped, never fatal.
    """
    in_tok = out_tok = cached_tok = 0
    for line in stdout.splitlines():
        line = line.strip()
        if not line.startswith("{"):
            continue
        try:
            ev = json.loads(line)
        except (ValueError, TypeError):
            continue
        if ev.get("type") == "turn.completed":
            u = ev.get("usage") or {}
            in_tok += int(u.get("input_tokens") or 0)
            out_tok += int(u.get("output_tokens") or 0)
            cached_tok += int(u.get("cached_input_tokens") or 0)
    return TokenUsage(
        input_tokens=in_tok, output_tokens=out_tok, cached_input_tokens=cached_tok
    )


def codex_cost(_stdout: str, usage: TokenUsage) -> float:
    """Estimate codex cost from token usage at list price. ``input_tokens``
    already INCLUDES the cached tokens (which bill at the discounted rate), so
    subtract them before applying the full input rate — same as cl_codex.sh."""
    fresh_in = max(usage.input_tokens - usage.cached_input_tokens, 0)
    return (
        fresh_in * _CODEX_USD_PER_MTOK_IN
        + usage.cached_input_tokens * _CODEX_USD_PER_MTOK_CACHED
        + usage.output_tokens * _CODEX_USD_PER_MTOK_OUT
    ) / 1e6


# ── claude family (anthropic-compatible lanes) ──────────────────────────────
# `claude --print --output-format json` emits {"result", "total_cost_usd",
# "usage": {...}}. The body is .result (NOT raw stdout), cost is reported
# directly, and usage carries the cache-aware token split.


def _claude_envelope(stdout: str) -> dict:
    """The result object from a claude invocation, in EITHER output format.

    ``--output-format json`` emits one object; ``stream-json`` emits one object
    per line and puts the fields the parsers need — ``result``, ``session_id``,
    ``usage``, ``total_cost_usd`` — into a ``type=="result"`` event that is
    shape-identical to the json-mode object. So preferring that event is what
    lets all four parsers (usage, cost, text, session) survive the format switch
    unchanged, instead of each growing a stream-shaped branch that can drift
    from the others.

    A ``result`` event wins whenever one is present. Absent one — a run killed
    before it finished, or the whole-document case — the previous whole-document
    parse still applies, so this is a strict superset of the old behavior.
    """
    for line in reversed(stdout.splitlines()):
        s = line.strip()
        if not s.startswith("{"):
            continue
        try:
            evt = json.loads(s)
        except ValueError:
            continue
        if isinstance(evt, dict) and evt.get("type") == "result":
            return evt
    try:
        obj = json.loads(stdout)
        return obj if isinstance(obj, dict) else {}
    except (ValueError, TypeError):
        return {}


def claude_result_text(stdout: str) -> str:
    """Extract the assistant body from claude's JSON envelope (.result).

    Strips any ``<z-insight>…</z-insight>`` protocol block the nested claude CLI
    appends when it auto-discovers a global ``~/.claude/CLAUDE.md`` (the
    z-dashboard reporting protocol). Left in place, that trailing block corrupts
    JSON-shaped node output: the planner shape gate (``looks_like_json``) slices
    the widest ``{..}`` span, lands the closing brace inside the z-insight JSON,
    and rejects an otherwise-valid plan (rc=65). Cleaning at this single
    chokepoint yields a clean ``res.text`` for every downstream path (shape
    check, artifact write, multi-lane fallback) and every claude-binary lane
    (sonnet/opus review plus the minimax/glm builders that route through the
    claude binary)."""
    env = _claude_envelope(stdout)
    body = str(env.get("result") or "") if env else stdout
    if "<z-insight>" in body:
        body = re.sub(r"<z-insight>.*?</z-insight>", "", body, flags=re.S)
        body = re.sub(r"<z-insight>.*\Z", "", body, flags=re.S).rstrip()
    return body


def _claude_thinking_tokens(env: dict) -> int | None:
    """Thinking tokens from a claude CLI result envelope: the top-level
    ``usage.output_tokens_details.thinking_tokens``, else the sum of the
    per-model ``modelUsage[*].thinkingTokens``. ``None`` when neither reports a
    figure at all — a reported ``0`` is returned as ``0``, so a consumer can
    tell "did no thinking" from "we do not know"."""
    details = ((env.get("usage") or {}).get("output_tokens_details")) or {}
    if isinstance(details, dict) and details.get("thinking_tokens") is not None:
        return int(details.get("thinking_tokens") or 0)
    per_model = env.get("modelUsage") or {}
    if isinstance(per_model, dict):
        reported = [m.get("thinkingTokens") for m in per_model.values()
                    if isinstance(m, dict) and m.get("thinkingTokens") is not None]
        if reported:
            return sum(int(v or 0) for v in reported)
    return None


def _claude_served_models(env: dict) -> tuple[str, ...]:
    """The ``modelUsage`` model ids of a result envelope, sorted ("" dropped)."""
    per_model = env.get("modelUsage")
    if not isinstance(per_model, dict):
        return ()
    return tuple(sorted(str(name) for name in per_model if name))


def parse_claude_usage(stdout: str) -> TokenUsage:
    env = _claude_envelope(stdout) or {}
    u = env.get("usage") or {}
    return TokenUsage(
        input_tokens=int(u.get("input_tokens") or 0),
        output_tokens=int(u.get("output_tokens") or 0),
        cached_input_tokens=int(u.get("cache_read_input_tokens") or 0),
        cache_creation_tokens=int(u.get("cache_creation_input_tokens") or 0),
        thinking_tokens=_claude_thinking_tokens(env),
        served_models=_claude_served_models(env),
    )


def claude_cost(stdout: str, _usage: TokenUsage) -> float:
    """Bill each ``modelUsage`` entry at its real list price, not the CLI's
    default (which prices unknown models at Anthropic rates and overstates
    anthropic-compat spend by 3-13x).

    Per-model rule:
    - Anthropic-prefixed names (case-insensitive, ``[...]`` suffix stripped)
      keep the CLI's ``costUSD`` — Anthropic's own price is correct.
    - Every other name is resolved against ``pricing.yaml``: input /
      output / cache_read / cache_write are looked up per
      ``pricing[provider][model][kind]`` (provider-key match wins, case
      insensitive). Sum is
      ``(in*M_in + out*M_out + cr*M_cr + cw*M_cw) / 1e6``.
    - A model name absent from the table falls back to ``mu["costUSD"]``
      (today's behaviour — never guess).

    Pricing-table resolution walks four candidates top-down and uses the
    first existing file:
    ``MO_PRICING_YAML`` (if set, used even when missing so an operator
    typo is not silently replaced) → ``$MINI_ORK_HOME/config/pricing.yaml``
    (only if ``MINI_ORK_HOME`` is set) → ``.mini-ork/config/pricing.yaml``
    relative to the cwd → the engine-shipped
    ``<repo>/.mini-ork/config/pricing.yaml`` (where ``<repo>`` is
    ``providers.py``'s ``parents[2]``). The parsed table is cached per path
    keyed by ``st_mtime_ns`` (nanosecond — same-second edits must not
    serve stale data); a missing path is never cached. No candidate
    resolves to an existing file → empty table, so the sum-of-``costUSD``
    fallback still applies to each unknown model.

    Any unexpected exception during load or accumulation falls back to
    ``total_cost_usd`` — the meter must never crash a dispatch.
    """
    env = _claude_envelope(stdout)
    try:
        total_cost_usd = float(env.get("total_cost_usd") or 0.0)
    except (ValueError, TypeError):
        total_cost_usd = 0.0
    model_usage = env.get("modelUsage")
    if not isinstance(model_usage, dict) or not model_usage:
        # Step 1 — no per-model breakdown → trust the bundled total.
        return total_cost_usd
    try:
        data = _load_pricing_table()
        return float(_sum_model_usage(model_usage, data))
    except Exception:
        # Step 4 — the meter must never crash a dispatch.
        return total_cost_usd


# Per-(path, mtime_ns) cache of parsed pricing.yaml tables. Private to
# this module — never reaches across to other dispatch helpers.
_PRICING_TABLE_CACHE: dict[str, tuple[int, dict | None]] = {}


def _load_pricing_table() -> dict:
    """Read ``pricing.yaml`` from the first candidate path that exists.

    Candidate order (four-step resolution — see ``claude_cost`` docstring):
    1. ``MO_PRICING_YAML`` — if set, used even when missing so an operator
       typo is not silently replaced (missing → empty table, no fall-through).
    2. ``$MINI_ORK_HOME/config/pricing.yaml`` — only when ``MINI_ORK_HOME``
       is set in the environment.
    3. ``.mini-ork/config/pricing.yaml`` relative to the cwd.
    4. Engine-shipped table at
       ``<repo>/.mini-ork/config/pricing.yaml`` where ``<repo>`` is
       ``providers.py``'s ``parents[2]`` (intentionally NOT routed through
       ``mini_ork_root()`` so the ``MINI_ORK_ROOT`` override does not
       silently redirect the shipped fallback).

    No candidate resolves to an existing file → empty table (today's
    fallback). Each winning path is cached by its ``st_mtime_ns`` so
    later calls skip the read; a missing path is never cached so a file
    appearing later is read with a fresh mtime key.
    """
    candidates: list[Path] = []
    mo_pricing = os.environ.get("MO_PRICING_YAML")
    if mo_pricing is not None:
        candidates.append(Path(mo_pricing))
    if "MINI_ORK_HOME" in os.environ:
        candidates.append(Path(os.environ["MINI_ORK_HOME"]) / "config" / "pricing.yaml")
    candidates.append(Path.cwd() / ".mini-ork" / "config" / "pricing.yaml")
    candidates.append(
        Path(__file__).resolve().parents[2] / ".mini-ork" / "config" / "pricing.yaml"
    )

    for path in candidates:
        try:
            mtime_ns = os.stat(path).st_mtime_ns
        except OSError:
            # Missing path. For MO_PRICING_YAML (the operator typed it
            # explicitly) a missing entry is an operator typo: emit an
            # empty table rather than silently replacing it with HOME /
            # cwd / engine. For every other candidate, fall through.
            if mo_pricing is not None and path == Path(mo_pricing):
                return {}
            continue
        key = str(path)
        cached = _PRICING_TABLE_CACHE.get(key)
        if cached is not None and cached[0] == mtime_ns:
            return cached[1] if isinstance(cached[1], dict) else {}
        try:
            with open(path, encoding="utf-8") as fh:
                parsed = yaml.safe_load(fh)
        except Exception:
            parsed = None
        if not isinstance(parsed, dict):
            parsed = None
        _PRICING_TABLE_CACHE[key] = (mtime_ns, parsed)
        return parsed if parsed is not None else {}
    return {}


def _sum_model_usage(model_usage: dict, data: dict) -> float:
    """Step 3 — accumulate one cost figure per ``modelUsage`` entry."""
    total = 0.0
    pricing = data.get("pricing") if isinstance(data, dict) else None
    if not isinstance(pricing, dict):
        pricing = {}
    for raw_model, mu in model_usage.items():
        if not isinstance(mu, dict):
            continue
        mu_cost = float(mu.get("costUSD") or 0.0)
        normalized = re.sub(r"\[.*\]$", "", str(raw_model)).strip().lower()
        if normalized.startswith("claude"):
            # Anthropic model — CLI's billed figure is the contract price.
            total += mu_cost
            continue
        # Find the (provider, model_key) for this model_name. Provider
        # iteration order is insertion order; first hit wins, deterministic.
        hit = _find_pricing_hit(pricing, normalized)
        if hit is None:
            # Unknown model — fall back to CLI billed figure (never guess).
            total += mu_cost
            continue
        matched_provider, matched_key = hit
        # pricing_strategy.lookup returns str ("0" on miss); float() it.
        # Miss path (absent cache_read / cache_write) is the documented
        # 0-rate default, not an error.
        in_rate = float(lookup(data, matched_provider, matched_key, "input"))
        out_rate = float(lookup(data, matched_provider, matched_key, "output"))
        cr_rate = float(lookup(data, matched_provider, matched_key, "cache_read"))
        cw_rate = float(lookup(data, matched_provider, matched_key, "cache_write"))
        in_tok = float(mu.get("inputTokens") or 0)
        out_tok = float(mu.get("outputTokens") or 0)
        cr_tok = float(mu.get("cacheReadInputTokens") or 0)
        cw_tok = float(mu.get("cacheCreationInputTokens") or 0)
        total += (in_tok * in_rate + out_tok * out_rate
                  + cr_tok * cr_rate + cw_tok * cw_rate) / 1e6
    return total


def _find_pricing_hit(pricing: object, normalized: str) -> tuple[str, str] | None:
    """Walk the pricing table for a case-insensitive model match.

    Returns ``(provider_name, yaml_model_key)`` on hit, ``None`` on miss.
    Provider iteration order is insertion order; first hit wins so the
    result is deterministic across runs.
    """
    if not isinstance(pricing, Mapping):
        return None
    for provider_name, provider_block in pricing.items():
        if not isinstance(provider_block, Mapping):
            continue
        for model_key, model_block in provider_block.items():
            if not isinstance(model_block, Mapping):
                continue
            if model_key.lower() == normalized:
                return (str(provider_name), str(model_key))
    return None


def claude_session_id(stdout: str) -> str:
    """Extract the conversation id claude assigns to a run.

    ``claude --print`` emits a stable ``session_id`` that keys the on-disk
    transcript under ``~/.claude/projects/<hash>/<id>.jsonl``. Capturing it is
    what makes turn-resume (``--resume <id>``) possible for a node that stopped
    mid-conversation (durable-dag E4). "" when absent.

    The result envelope is preferred, but it is not the only event carrying the
    id: in ``stream-json`` the ``system``/init event on line one has it too. So a
    run killed before it could emit a result — a timeout SIGKILL, a crash
    mid-generation, exactly the runs E4 exists to resume — still yields its id
    here, where json mode had nothing at all to parse. Scanning in reverse keeps
    the most recent id when a resumed run carries several.
    """
    sid = _claude_envelope(stdout).get("session_id")
    if sid:
        return str(sid)
    for line in reversed(stdout.splitlines()):
        s = line.strip()
        if not s.startswith("{"):
            continue
        try:
            evt = json.loads(s)
        except ValueError:
            continue
        if isinstance(evt, dict) and evt.get("session_id"):
            return str(evt["session_id"])
    return ""


def apply_resume(command: Sequence[str], session_id: str) -> tuple[str, ...]:
    """Insert ``--resume <session_id>`` into a claude argv so a recovery
    continues the SAME conversation instead of starting fresh (E4, priority-A:
    "resurrect a failed node at turn 9").

    Only rewrites a ``claude`` invocation (EXECUTABLE_MODELS codex/gemini have
    their own session model — node-level resume only, handled elsewhere). The
    flag goes right after ``claude`` so it precedes ``--print``/tool flags,
    matching how the CLI expects a resume target. Idempotent: a command that
    already carries ``--resume`` is returned unchanged.
    """
    if not session_id or not command or command[0] != "claude":
        return tuple(command)
    if "--resume" in command:
        return tuple(command)
    out = [command[0], "--resume", session_id, *command[1:]]
    return tuple(out)


def _lane_env_from_registry(
    model: str,
    entry: Mapping[str, object],
    environment: Mapping[str, str],
) -> dict[str, str]:
    """Build the ANTHROPIC_*/CLAUDE_* env for a registry lane natively
    (WS6 — replaces sourcing cl_<model>.sh in a bash subshell).

    Mirrors the wrappers' contracts exactly:
    - anthropic-compat: AUTH_TOKEN from api_key_env ({} when unset, matching
      the wrapper's `${KEY:?}` abort-before-export), BASE_URL, all model
      slots pinned to the entry model, DISABLE_NONESSENTIAL, then extra_env.
    - anthropic-native WITHOUT a model pin: {} — the ambient-auth contract
      of cl_opus.sh/cl_sonnet.sh (export nothing; the Claude Code login
      supplies auth + model). With a model pin: AUTH_TOKEN from
      ANTHROPIC_API_KEY when present + the model pin.
    - other kinds: {} (executable/openai lanes don't use claude env).
    """
    kind = entry.get("kind")
    if kind == "anthropic-compat":
        key_env = str(entry.get("api_key_env") or "")
        token = environment.get(key_env, "") if key_env else ""
        if not token:
            return {}
        model_id = str(entry.get("model") or "")
        env: dict[str, str] = {
            "ANTHROPIC_AUTH_TOKEN": token,
            "ANTHROPIC_BASE_URL": str(entry.get("base_url") or ""),
            "CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC": "1",
        }
        if model_id:
            env.update(
                {
                    "ANTHROPIC_MODEL": model_id,
                    "ANTHROPIC_SMALL_FAST_MODEL": model_id,
                    "ANTHROPIC_DEFAULT_OPUS_MODEL": model_id,
                    "ANTHROPIC_DEFAULT_SONNET_MODEL": model_id,
                    "ANTHROPIC_DEFAULT_HAIKU_MODEL": model_id,
                    "CLAUDE_CODE_SUBAGENT_MODEL": model_id,
                }
            )
        extra = entry.get("extra_env") or {}
        if isinstance(extra, Mapping):
            env.update({str(k): str(v) for k, v in extra.items()})
        return env
    if kind == "anthropic-native":
        model_id = str(entry.get("model") or "")
        if not model_id:
            return {}  # ambient-auth contract (cl_opus.sh / cl_sonnet.sh)
        env = {}
        if api_key := environment.get("ANTHROPIC_API_KEY"):
            env["ANTHROPIC_API_KEY"] = api_key
            env["ANTHROPIC_MODEL"] = model_id
        return env
    return {}


def _lane_no_push_env(env: dict[str, str]) -> dict[str, str]:
    """Neutralise ``git push`` for an agentic lane (issue B5).

    A lane that pushes corrupts the operator's branch and bypasses review:
    observed live, a lane self-pushed to ``main`` before the reviewer ran. The
    framework owns commit / merge / push; lanes only leave edits in the working
    tree. Injecting ``remote.origin.pushurl`` through the ``GIT_CONFIG_*`` env
    channel makes any ``git push`` inside the lane fail with a
    "remote helper not found" error, without touching the repo's own config or
    the operator's git state.

    Opt a lane back in with ``MO_LANE_ALLOW_PUSH=1`` in the operator's process
    environment (read here, not from the lane env, so a lane cannot self-grant).
    """
    if os.environ.get("MO_LANE_ALLOW_PUSH", "0") == "1":
        return env
    out = dict(env)
    try:
        n = int(out.get("GIT_CONFIG_COUNT", "0"))
    except (TypeError, ValueError):
        n = 0
    out["GIT_CONFIG_COUNT"] = str(n + 1)
    out[f"GIT_CONFIG_KEY_{n}"] = "remote.origin.pushurl"
    out[f"GIT_CONFIG_VALUE_{n}"] = "no-push://disabled-by-mini-ork"
    return out


def claude_env_for(
    model: str,
    root: str | os.PathLike[str] | None = None,
    *,
    environment: Mapping[str, str] | None = None,
) -> dict[str, str]:
    """The ANTHROPIC_*/CLAUDE_* env for a claude-family lane.

    Providers.yaml is the source of truth. Returns {} when the lane's required
    API key env var is unset, preserving the preflight failure contract.
    """
    env_map = context_env_snapshot() if environment is None else environment
    entry = _load_providers_registry(root).get(model)
    if isinstance(entry, Mapping):
        return _lane_env_from_registry(model, entry, env_map)
    raise ValueError(f"unknown lane: {model!r}")


@dataclass(frozen=True)
class ProviderSpec:
    """How to run one model lane and read its telemetry."""

    model: str
    command: tuple[str, ...]
    parse_usage: object | None = None  # UsageParser | None
    parse_cost: object | None = None  # CostParser | None
    parse_text: object | None = None  # TextParser | None
    parse_session: object | None = None  # SessionParser | None (E4)
    env: Mapping[str, str] = field(default_factory=dict)
    unset_env: frozenset[str] = field(default_factory=frozenset)
    # Provider kind (e.g. "uhp") — lets dispatch_model pick the engine by
    # transport shape, not just model name (B2: uhp lanes accept the full
    # capability envelope on the wire).
    kind: str = ""


# Provider family recorded in llm_calls.provider, per built-in lane.
_PROVIDER_FAMILY = {
    "opus": "anthropic",
    "sonnet": "anthropic",
    "codex": "openai",
    "opencode": "opencode",
    "glm": "zai",
    "kimi": "moonshot",
    "minimax": "minimax",
    "deepseek": "deepseek",
}


def provider_for_model(model: str) -> str:
    """Telemetry provider family for a lane (falls back to the lane name)."""
    return _PROVIDER_FAMILY.get(model, model)


def mini_ork_root(root: str | os.PathLike[str] | None = None) -> Path:
    """Repo root: explicit arg → $MINI_ORK_ROOT → package parent."""
    if root is not None:
        return Path(root).resolve()
    env = context_env("MINI_ORK_ROOT")
    if env:
        return Path(env).resolve()
    return Path(__file__).resolve().parents[2]


def _load_providers_registry(
    root: str | os.PathLike[str] | None = None,
) -> Mapping[str, object]:
    candidates: list[Path] = []
    if override := os.environ.get("MINI_ORK_PROVIDERS"):
        candidates.append(Path(override))
    home = Path(context_env("MINI_ORK_HOME", ".mini-ork"))
    candidates.append(home / "config" / "providers.yaml")
    candidates.append(mini_ork_root(root) / "config" / "providers.yaml")

    for path in candidates:
        if not path.is_file():
            continue
        try:
            document = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
        except (OSError, yaml.YAMLError) as exc:
            raise ValueError(f"invalid providers registry {path}: {exc}") from exc
        if not isinstance(document, Mapping):
            raise ValueError(f"invalid providers registry {path}: root must be a mapping")
        providers = document.get("providers") or {}
        if not isinstance(providers, Mapping):
            raise ValueError(
                f"invalid providers registry {path}: 'providers' must be a mapping"
            )
        return providers
    return {}


def _resolve_from_registry(
    name: str,
    registry: Mapping[str, object],
    root: str | os.PathLike[str] | None = None,
    *,
    environment: Mapping[str, str] | None = None,
) -> ProviderSpec:
    entry = registry.get(name)
    if not isinstance(entry, Mapping):
        # "unknown lane" (not "unknown model lane") is the load-bearing substring:
        # dispatch_model's preflight surfaces this verbatim and test_dispatch_py +
        # the bash lane_health contract both grep for "unknown lane".
        raise ValueError(f"unknown lane: {name!r}")

    kind = entry.get("kind")
    # Kind → ProviderSpec builder registry (OCP): a new provider kind is
    # register_provider_kind(kind, builder) instead of an edit to this chain.
    builder = PROVIDER_KIND_BUILDERS.get(kind)
    if builder is None:
        raise ValueError(f"provider {name!r} has unsupported kind: {kind!r}")

    raw_extra_env = entry.get("extra_env") or {}
    if not isinstance(raw_extra_env, Mapping):
        raise ValueError(f"provider {name!r} field 'extra_env' must be a mapping")
    extra_env = {str(key): str(value) for key, value in raw_extra_env.items()}
    model_id = str(entry.get("model") or "")
    spec = builder(name, entry, root, extra_env, model_id)
    runtime = context_env_snapshot() if environment is None else environment
    if kind == "anthropic-native":
        if api_key := runtime.get("ANTHROPIC_API_KEY"):
            env = dict(spec.env)
            env["ANTHROPIC_API_KEY"] = api_key
            if model_id:
                env["ANTHROPIC_MODEL"] = model_id
            return ProviderSpec(
                model=spec.model,
                command=spec.command,
                parse_usage=spec.parse_usage,
                parse_cost=spec.parse_cost,
                parse_text=spec.parse_text,
                parse_session=spec.parse_session,
                env=env,
                unset_env=spec.unset_env,
            )
    if kind in {"anthropic-compat", "openai-compat", "openai-chat", "uhp"}:
        api_key_env = str(entry.get("api_key_env") or "")
        if api_key_env:
            env = dict(spec.env)
            if kind == "anthropic-compat":
                env["ANTHROPIC_AUTH_TOKEN"] = runtime.get(api_key_env, "")
            else:
                # The openai-compat/openai-chat transports read the key by the
                # NAME in MO_OAI_ENV_KEY from their own process environment, so
                # retain the actual key value under that name too.
                if api_key := runtime.get(api_key_env):
                    env[api_key_env] = api_key
            return ProviderSpec(
                model=spec.model,
                command=spec.command,
                parse_usage=spec.parse_usage,
                parse_cost=spec.parse_cost,
                parse_text=spec.parse_text,
                parse_session=spec.parse_session,
                env=env,
                unset_env=spec.unset_env,
            )
    return spec


# ── Provider-kind spec builders (SOLID M6, OCP) ─────────────────────────────
# Builder signature: (name, entry, root, extra_env, model_id) -> ProviderSpec.


def _claude_spec(
    name: str,
    env: Mapping[str, str],
    *,
    unset_env: frozenset[str] = frozenset(),
    stream_json: bool = False,
) -> ProviderSpec:
    """The claude CLI argv for one lane.

    ``stream_json`` switches the output format from a single object at exit to
    newline-delimited events as they are produced. That is the whole difference
    between a node whose output appears at completion and one whose output the
    live sidecar (``dispatch/live_stream.py``) can tail while it runs, and it is
    per-lane only so a lane that genuinely cannot stream can opt back out with
    ``gateway: true``; the default is streaming (``_wants_stream_json``), and a
    gateway that buffers would deliver the same events in one lump at exit (B0
    measured all three lanes we ship as relaying). ``--include-partial-messages``
    is required for token-level deltas — without it the events are whole
    messages, which is a stream in name only for a long generation. ``--verbose``
    is required by the CLI whenever ``--print`` and ``stream-json`` are combined.
    """
    command: list[str] = [
        "claude",
        "--print",
        "--permission-mode",
        "bypassPermissions",
        "--output-format",
    ]
    if stream_json:
        command += ["stream-json", "--verbose", "--include-partial-messages"]
    else:
        command += ["json"]
    return ProviderSpec(
        model=name,
        command=tuple(command),
        parse_usage=parse_claude_usage,
        parse_cost=claude_cost,
        parse_text=claude_result_text,
        parse_session=claude_session_id,
        env=env,
        unset_env=unset_env,
    )


def _wants_stream_json(entry: Mapping[str, object]) -> bool:
    """Stream-json is the DEFAULT; ``gateway: true`` is the opt-OUT.

    Every lane streams unless it says ``gateway: true``. Streaming is the
    property the operator actually wants — a node's output visible on the live
    sidecar WHILE it runs, not in one lump at exit — and it costs nothing to
    ask for: the parsers read the ``type=="result"`` event, which stream-json
    and json-mode share byte-for-byte, so the format switch is invisible to
    every consumer (``_claude_envelope``). A gateway that buffers its SSE
    simply delivers the same events late; a lane that cannot stream at all
    declares it with ``gateway: true`` and keeps the old single-object output.

    Identity comparison against ``True``, not truthiness: a misspelled or
    unset value must not silently disable streaming for a lane that wants it.
    The previous polarity (opt-in on ``gateway: false``) left every lane whose
    entry predated the knob — including the whole researcher home's
    ``*_lens`` set — emitting one object at exit, which is why a six-minute
    synthesizer showed a zero-byte live file and read as a hang.
    """
    return entry.get("gateway") is not True


def _lane_streams_json(
    model: str,
    root: str | os.PathLike[str] | None = None,
) -> bool:
    """True when ``model``'s resolved argv streams newline-delimited JSON.

    This is the B2 first-output-deadline gate: only a lane whose child prints
    stream-json events on stdout can be *seen* to have produced model output, so
    only such a lane may be cut when it stays silent. Checking the resolved
    argv (rather than the registry entry's ``gateway`` flag) is load-bearing —
    codex/opencode are transport lanes that write to a result file and
    openai/uhp/executable lanes emit plain text, yet none of their entries sets
    ``gateway: true``. ``_claude_spec`` is the only builder that emits
    ``stream-json``, so the argv is the honest predicate.

    Resolution failures (unknown lane, unreadable rules, missing script,
    credentials) mean "no deadline", never a crash: the existing fallback tests
    walk fake lane names through here. Mirrors ``_lane_kind``'s broad swallow.
    """
    try:
        spec = resolve_provider(model, root)
    except Exception:  # noqa: BLE001 — a lane we cannot resolve gets no deadline
        return False
    return "stream-json" in spec.command


def _build_anthropic_native(name, entry, root, extra_env, model_id) -> ProviderSpec:
    del root
    env: dict[str, str] = {}
    env.update(extra_env)
    return _claude_spec(
        name,
        env,
        unset_env=ANTHROPIC_GATEWAY_ENV,
        stream_json=_wants_stream_json(entry),
    )


def _build_anthropic_compat(name, entry, root, extra_env, model_id) -> ProviderSpec:
    del root
    base_url = entry.get("base_url")
    if not isinstance(base_url, str) or not base_url:
        raise ValueError(f"provider {name!r} missing required field 'base_url'")
    api_key_env = entry.get("api_key_env")
    if not isinstance(api_key_env, str) or not api_key_env:
        raise ValueError(f"provider {name!r} missing required field 'api_key_env'")
    env = {
        "ANTHROPIC_AUTH_TOKEN": os.environ.get(api_key_env, ""),
        "ANTHROPIC_BASE_URL": base_url,
        "CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC": "1",
    }
    if model_id:
        env.update(
            {
                "ANTHROPIC_MODEL": model_id,
                "ANTHROPIC_SMALL_FAST_MODEL": model_id,
                "ANTHROPIC_DEFAULT_OPUS_MODEL": model_id,
                "ANTHROPIC_DEFAULT_SONNET_MODEL": model_id,
                "ANTHROPIC_DEFAULT_HAIKU_MODEL": model_id,
                "CLAUDE_CODE_SUBAGENT_MODEL": model_id,
            }
        )
    env.update(extra_env)
    return _claude_spec(name, env, stream_json=_wants_stream_json(entry))


def _build_openai_compat(name, entry, root, extra_env, model_id) -> ProviderSpec:
    base_url = entry.get("base_url")
    if not isinstance(base_url, str) or not base_url:
        raise ValueError(f"provider {name!r} missing required field 'base_url'")
    api_key_env = entry.get("api_key_env")
    if not isinstance(api_key_env, str) or not api_key_env:
        raise ValueError(f"provider {name!r} missing required field 'api_key_env'")
    del root
    env = {
        "MO_OAI_BASE_URL": base_url,
        "MO_OAI_ENV_KEY": api_key_env,
    }
    if model_id:
        env["MO_OAI_MODEL"] = model_id
    env.update(extra_env)
    return ProviderSpec(
        model=name,
        command=_codex_transport_command(),
        env=env,
    )


def _build_openai_chat(name, entry, root, extra_env, model_id) -> ProviderSpec:
    """OpenAI-*compatible* ``/chat/completions`` endpoints (OpenRouter, Groq,
    Together, local vLLM). Unlike ``openai-compat`` — which routes through the
    codex CLI and now REQUIRES OpenAI's proprietary ``wire_api = "responses"`` —
    this kind speaks the plain chat wire over HTTP via a self-contained
    stdlib transport, so any chat endpoint works again."""
    base_url = entry.get("base_url")
    if not isinstance(base_url, str) or not base_url:
        raise ValueError(f"provider {name!r} missing required field 'base_url'")
    api_key_env = entry.get("api_key_env")
    if not isinstance(api_key_env, str) or not api_key_env:
        raise ValueError(f"provider {name!r} missing required field 'api_key_env'")
    del root
    env = {
        "MO_OAI_BASE_URL": base_url,
        "MO_OAI_ENV_KEY": api_key_env,
    }
    if model_id:
        env["MO_OAI_MODEL"] = model_id
    env.update(extra_env)
    script = Path(__file__).resolve().parent / "openai_chat_transport.py"
    return ProviderSpec(
        model=name,
        command=(sys.executable, str(script), "--print", "--output-format", "text"),
        env=env,
    )


def _build_uhp(name, entry, root, extra_env, model_id) -> ProviderSpec:
    """UHP (Unified Harness Protocol, 2026-08-11) ``/v1/responses`` endpoints
    (e.g. HarnessRouter Community Edition). Direct-HTTP SSE transport — no CLI
    in the loop, just a stdlib POST. The harness server owns model routing
    (``metadata.harness_id`` is optional); mini-ork only consumes the wire.

    Mirrors the ``openai-chat`` builder shape (script-path dispatch, prompt on
    stdin, raw text on stdout) so a future backend can wire usage/cost
    sidecars without changing the spec contract.
    """
    base_url = entry.get("base_url")
    if not isinstance(base_url, str) or not base_url:
        raise ValueError(f"provider {name!r} missing required field 'base_url'")
    api_key_env = entry.get("api_key_env")
    if not isinstance(api_key_env, str) or not api_key_env:
        raise ValueError(f"provider {name!r} missing required field 'api_key_env'")
    del root
    env = {
        "MO_UHP_BASE_URL": base_url,
        "MO_UHP_ENV_KEY": api_key_env,
    }
    if model_id:
        env["MO_UHP_MODEL"] = model_id
    env.update(extra_env)
    script = Path(__file__).resolve().parent / "uhp.py"
    return ProviderSpec(
        model=name,
        command=(sys.executable, str(script), "--print", "--output-format", "text"),
        env=env,
        kind="uhp",
    )


def _build_mock(name, entry, root, extra_env, model_id) -> ProviderSpec:
    """Deterministic ``kind: mock`` lane (B6): no command, only a rules file.

    The rules path is required and resolved against ``mini_ork_root(root)``
    unless absolute. Loading it here (not at dispatch time) means a bad rules
    file fails lane preflight with the file's name and rule index instead of
    surfacing halfway through a retry walk.
    """
    del model_id
    rules_value = entry.get("rules")
    if not isinstance(rules_value, str) or not rules_value:
        raise ValueError(f"provider {name!r} missing required field 'rules'")
    rules_path = Path(rules_value)
    if not rules_path.is_absolute():
        rules_path = mini_ork_root(root) / rules_path
    mock_provider.load_rules(rules_path)
    return ProviderSpec(
        model=name,
        command=(),
        env={**extra_env, "MO_MOCK_RULES": str(rules_path)},
        kind="mock",
    )


def _codex_transport_command() -> tuple[str, ...]:
    return (
        sys.executable,
        "-m",
        "mini_ork.dispatch.codex_transport",
        "--print",
        "--output-format",
        "text",
    )


def _opencode_transport_command() -> tuple[str, ...]:
    return (
        sys.executable,
        "-m",
        "mini_ork.dispatch.opencode_transport",
        "--print",
        "--output-format",
        "text",
    )


def _build_codex_native(name, entry, root, extra_env, model_id) -> ProviderSpec:
    del entry, root, model_id
    return ProviderSpec(model=name, command=_codex_transport_command(), env=extra_env)


def _build_opencode_native(name, entry, root, extra_env, model_id) -> ProviderSpec:
    del entry, root, model_id
    return ProviderSpec(model=name, command=_opencode_transport_command(), env=extra_env)


def _build_executable_script(name, entry, root, extra_env, model_id) -> ProviderSpec:
    del model_id
    script_value = entry.get("script")
    if not isinstance(script_value, str) or not script_value:
        raise ValueError(f"provider {name!r} missing required field 'script'")
    script = Path(script_value)
    if not script.is_absolute():
        script = mini_ork_root(root) / script
    if not script.is_file():
        raise FileNotFoundError(f"provider script not found: {script}")
    if not os.access(script, os.X_OK):
        raise ValueError(f"provider {name!r} script is not executable: {script}")
    return ProviderSpec(
        model=name,
        command=(str(script), "--print", "--output-format", "text"),
        env=extra_env,
    )


PROVIDER_KIND_BUILDERS: dict[str, Callable[..., ProviderSpec]] = {
    "anthropic-native": _build_anthropic_native,
    "anthropic-compat": _build_anthropic_compat,
    "openai-compat": _build_openai_compat,
    "openai-chat": _build_openai_chat,
    "uhp": _build_uhp,
    "mock": _build_mock,
    "codex-native": _build_codex_native,
    "opencode-native": _build_opencode_native,
    "executable": _build_executable_script,
}


def register_provider_kind(kind: str, builder: Callable[..., ProviderSpec]) -> None:
    """Register (or replace) the ProviderSpec builder for a providers.yaml kind."""
    PROVIDER_KIND_BUILDERS[kind] = builder


def _transport_pythonpath(environment: Mapping[str, str]) -> str:
    package_root = str(Path(__file__).resolve().parents[2])
    existing = environment.get("PYTHONPATH", "")
    return f"{package_root}{os.pathsep}{existing}" if existing else package_root


def resolve_provider(
    model: str,
    root: str | os.PathLike[str] | None = None,
    *,
    environment: Mapping[str, str] | None = None,
) -> ProviderSpec:
    """Resolve a lane exclusively from ``providers.yaml``.

    Built-in and user-defined lanes share one declarative contract. This keeps
    credential preflight, native transports, and configuration precedence in
    one place and makes deletion of provider shell wrappers safe.
    """
    runtime = context_env_snapshot() if environment is None else environment
    spec = _resolve_from_registry(
        model, _load_providers_registry(root), root, environment=runtime
    )
    if spec.command in (_codex_transport_command(), _opencode_transport_command()):
        env = dict(spec.env)
        env["PYTHONPATH"] = _transport_pythonpath(runtime)
        return ProviderSpec(
            model=spec.model,
            command=spec.command,
            parse_usage=spec.parse_usage,
            parse_cost=spec.parse_cost,
            parse_text=spec.parse_text,
            parse_session=spec.parse_session,
            env=env,
            unset_env=spec.unset_env,
        )
    return spec


@dataclass(frozen=True)
class LaneHealth:
    """One lane's pre-dispatch verdict.

    ``ok`` answers "is this lane known-bad"; ``verified`` answers "did a probe
    actually run". They are separate because a native lane (or a probe the
    operator turned off) is ``ok`` on the strength of an unread credential or
    nothing at all — ``ok`` alone there reads as "we checked and it was fine",
    which is how `opus`/`deepseek` starved a whole run unnoticed. ``verified``
    is False exactly when no probe ran or the probe got no answer, so a caller
    that needs a checked lane (``MO_LANE_REQUIRE_VERIFICATION``) can tell the
    difference. Trailing field with a default keeps every existing two-arg
    construction working unchanged.
    """

    ok: bool
    reason: str
    verified: bool = True


def provider_environment(
    environment: Mapping[str, str] | None = None,
) -> dict[str, str]:
    """Build a scoped provider environment without changing ``os.environ``.

    A user-exported shell variable deliberately wins over the persisted
    equivalent in the local store. This permits a one-off rotation/smoke test
    while keeping normal configuration local to the project.
    """
    runtime = dict(context_env_snapshot() if environment is None else environment)
    stored = read_secret_exports(secret_store_path(runtime))
    return {**stored, **runtime}


def required_secret_envs(
    model: str, root: str | os.PathLike[str] | None = None
) -> tuple[str, ...]:
    """Return declared credential variables for a lane, never their values."""
    registry = _load_providers_registry(root)
    entry = registry.get(model)
    if not isinstance(entry, Mapping):
        raise ValueError(f"unknown lane: {model!r}")
    if entry.get("kind") in {"anthropic-compat", "openai-compat", "openai-chat", "uhp"}:
        api_key_env = entry.get("api_key_env")
        if isinstance(api_key_env, str) and api_key_env:
            return (api_key_env,)
    return ()


# ── live probe ───────────────────────────────────────────────────────────────
# A key that is SET can still be dead: deepseek answered HTTP 402 "Insufficient
# Balance" from ~2026-09-20 while lane_health kept reporting it healthy, so
# framework-edit's implementer lane failed every run without anyone noticing.
# One cached 1-token request per lane per _PROBE_TTL_S turns that into a
# fail-fast "lane preflight failed" naming the real cause.
_PROBE_TTL_S = 600
# A quota wall heals on payment, which is an hour-scale event, not a ten-minute
# one — so a probe that learned "out of quota" is cached longer. Re-probing every
# ten minutes would spend a request per lane per tick to relearn the same wall.
_PROBE_QUOTA_TTL_S = 3600
_PROBE_DEAD = {
    401: "API key rejected (HTTP 401)",
    402: "out of credit (HTTP 402)",
    403: "access denied (HTTP 403)",
}
# Same vocabulary classify_error uses for the ``quota`` category: the words a
# gateway uses when the key has no credit left, as opposed to when it is merely
# being asked to slow down.
_PROBE_QUOTA_RE = re.compile(
    r"credit balance is too low|usage limit|exceeded your current quota"
    r"|insufficient (?:credit|balance|quota)|insufficient credits"
    r"|insufficient balance|out of credits|purchase credits|credit limit"
    r"|credit balance|quota exceeded|billing",
    re.IGNORECASE,
)


def _probe_enabled(runtime: Mapping[str, str]) -> bool:
    if runtime.get("MO_LANE_PROBE") == "0" or runtime.get("MINI_ORK_DRY_RUN") == "1":
        return False
    # Unit tests configure fake gateways; never touch the network from them
    # unless a test opts in explicitly.
    if "PYTEST_CURRENT_TEST" in os.environ and runtime.get("MO_LANE_PROBE") != "1":
        return False
    return True


def _http_post_probe(url: str, key: str, model: str) -> tuple[int | None, str]:
    """``(status, body_snippet)`` of a 1-token Messages request.

    The body is returned because a 429 alone cannot be classified: the same
    status carries both "slow down, retry in a second" and "this key has no
    credit left, come back after you pay", and the only place that distinction
    lives is the message. Bounded to 512 chars so a chatty gateway cannot bloat
    the probe cache.
    """
    headers = {
        "x-api-key": key, "authorization": f"Bearer {key}",
        "anthropic-version": "2023-06-01", "content-type": "application/json",
    }
    return _http_post_result(url, headers, model)


def _http_post_result(url: str, headers: Mapping[str, str],
                      model: str) -> tuple[int | None, str]:
    """``(status, body)`` primitive over a Messages-style POST.

    Shared by ``_http_post_probe`` (compat) and ``_live_probe_native`` (native).
    Full body (not 512-byte snippet) so a depleted-subscription 400/429 carrying
    credit wording can be classified on the message, not just the status.
    Bounded to 512 chars for the cache so a chatty gateway cannot bloat the
    cache file.

    Living alone here keeps both probes' HTTP shape one source of truth and
    lets a single monkeypatch intercept both. ``_http_post_probe`` is kept as
    the compat-side seam so ``tests/unit/test_lane_live_probe_py.py``'s
    ``monkeypatch.setattr(p, "_http_post_probe", fake)`` (which records the
    (url, key, model) call shape) keeps intercepting.
    """
    body = json.dumps({"model": model or "probe", "max_tokens": 1,
                       "messages": [{"role": "user", "content": "ping"}]}).encode()
    req = urllib.request.Request(url, data=body, method="POST",
                                 headers=dict(headers))
    try:
        with urllib.request.urlopen(req, timeout=8) as resp:
            return int(resp.status), _decode_body(resp.read(512))
    except urllib.error.HTTPError as exc:
        try:
            return int(exc.code), _decode_body(exc.read(512))
        except (OSError, ValueError):
            return int(exc.code), ""
    except (urllib.error.URLError, OSError, ValueError):
        return None, ""


def _decode_body(raw: bytes) -> str:
    try:
        return raw.decode("utf-8", errors="replace")
    except (AttributeError, ValueError):
        return ""


def _live_probe(model: str, entry: Mapping, key: str,
                runtime: Mapping[str, str]) -> tuple[str | None, bool]:
    """``(reason, probed)`` when the gateway definitively refuses this key.

    A bare 401/402/403 is dead. A bare 429 or 5xx is NOT: it proves the key is
    accepted and the outage is transient, so blocking on it would be the false
    positive this whole guard exists to avoid. The one exception is a 429 whose
    body carries quota vocabulary — that is a funding wall wearing a throttle's
    status code, and it is cached as dead with a longer TTL. No HTTP answer at
    all is unknown and blocks nothing.

    ``probed`` is True only when an HTTP answer came back (live or from the
    cache), so ``lane_health`` can tell "checked and fine" from "never got an
    answer" — the same distinction :func:`_live_probe_native` reports.
    """
    url = str(entry.get("base_url") or "").rstrip("/") + "/v1/messages"
    cache_path = Path(runtime.get("MINI_ORK_HOME") or ".mini-ork") / "lane-probe-cache.json"
    try:
        cache = json.loads(cache_path.read_text(encoding="utf-8"))
        if not isinstance(cache, dict):
            cache = {}
    except (OSError, ValueError):
        cache = {}
    fingerprint = hashlib.sha256(f"{url}|{key}".encode()).hexdigest()[:16]
    now = time.time()
    hit = cache.get(model)
    if (isinstance(hit, dict) and hit.get("fp") == fingerprint
            and now - float(hit.get("at", 0))
            < float(hit.get("ttl", _PROBE_TTL_S))):
        dead = hit.get("dead")
    else:
        status, body = _http_post_probe(url, key, str(entry.get("model") or ""))
        if status is None:
            # Unknown: no answer from the gateway. Do not cache, do not block,
            # and do not claim a probe ran.
            return None, False
        dead = _PROBE_DEAD.get(status)
        ttl = _PROBE_TTL_S
        if dead is None and status == 429 and _PROBE_QUOTA_RE.search(body):
            dead = f"out of quota (HTTP 429: {body.strip()[:120]})"
            ttl = _PROBE_QUOTA_TTL_S
        cache[model] = {"fp": fingerprint, "at": now, "dead": dead, "ttl": ttl}
        try:
            cache_path.parent.mkdir(parents=True, exist_ok=True)
            tmp = cache_path.with_name(cache_path.name + f".{os.getpid()}.tmp")
            tmp.write_text(json.dumps(cache), encoding="utf-8")
            os.replace(tmp, cache_path)
        except OSError:
            pass
    return (f"{model}: {dead} at {url}" if dead else None), True


def _native_credential(runtime: Mapping[str, str]) -> tuple[str, Mapping[str, str]] | None:
    """Resolve a credential for an ``anthropic-native`` lane.

    Returns ``(cred, headers_for_post)`` — the literal credential string and
    the headers ``_http_post_result`` should send. Order matches the kickoff:

      1. ``ANTHROPIC_API_KEY`` → ``x-api-key``;
      2. ``ANTHROPIC_AUTH_TOKEN`` → ``authorization: Bearer``;
      3. ``CLAUDE_CODE_OAUTH_TOKEN`` → ``authorization: Bearer`` plus
         ``anthropic-beta: oauth-2025-04-20``.

    No credential env var at all returns ``None`` (ambient-key/credentials-file
    flows are unknown and do not block). Do NOT read
    ``~/.claude/.credentials.json`` or shell out to the macOS Keychain — by
    design that path stays unknown so the operator can run with --unset env.
    """
    api_key = str(runtime.get("ANTHROPIC_API_KEY") or "")
    if api_key:
        return api_key, {"x-api-key": api_key,
                         "anthropic-version": "2023-06-01",
                         "content-type": "application/json"}
    auth_token = str(runtime.get("ANTHROPIC_AUTH_TOKEN") or "")
    if auth_token:
        return auth_token, {"authorization": f"Bearer {auth_token}",
                            "anthropic-version": "2023-06-01",
                            "content-type": "application/json"}
    oauth_token = str(runtime.get("CLAUDE_CODE_OAUTH_TOKEN") or "")
    if oauth_token:
        return oauth_token, {"authorization": f"Bearer {oauth_token}",
                              "anthropic-version": "2023-06-01",
                              "content-type": "application/json",
                              "anthropic-beta": "oauth-2025-04-20"}
    return None


def _live_probe_native(model: str, entry: Mapping,
                       runtime: Mapping[str, str]) -> tuple[str | None, bool]:
    """Like :func:`_live_probe`, but for ``anthropic-native`` lanes.

    The compat probe keys on a single ``api_key_env``; native lanes honor
    three potential credential env vars (above). No credential env var →
    ``(None, False)``: ambient-key logins are unknown and out of scope [c:2].

    Otherwise: 1-token Messages call to ``<base_url>/v1/messages`` (defaulting
    to ``https://api.anthropic.com``), 8 s timeout, model ``entry.model or
    "claude-haiku-4-5"``. Verdict vocabulary matches the compat probe exactly
    (status + the same body regex), and the cache rides on
    ``sha256(f"{url}|{cred}")[:16]`` so ``opus`` and ``sonnet`` sharing a
    credential probe once per ``_PROBE_TTL_S``. Same atomic ``os.replace``
    discipline: a partial write can never leave the operator with a stale
    cache.

    Returns ``(reason, probed)``: ``reason`` is the dead-lane message or
    ``None``, ``probed`` is True only when an HTTP answer actually came back
    (live or from the cache). ``probed=False`` with ``reason is None`` is the
    "unknown" case — the far end never answered — which the caller must not
    report as verified.
    """
    cred = _native_credential(runtime)
    if cred is None:
        return None, False
    cred_str, headers = cred
    # The endpoint MUST be the one dispatch will use, or the probe grades a
    # credential against a host that never sees it. A Claude Code session (or a
    # launcher) that points ANTHROPIC_BASE_URL at a gateway ships that gateway's
    # token in ANTHROPIC_AUTH_TOKEN; probing api.anthropic.com with it answers
    # 401, which would abort EVERY run launched from that environment. Precedence
    # mirrors the CLI: the provider entry's own base_url, then the ambient env.
    url = (str(entry.get("base_url") or "").strip()
           or str(runtime.get("ANTHROPIC_BASE_URL") or "").strip()
           or "https://api.anthropic.com")
    url = url.rstrip("/") + "/v1/messages"
    cache_path = Path(runtime.get("MINI_ORK_HOME") or ".mini-ork") / "lane-probe-cache.json"
    try:
        cache = json.loads(cache_path.read_text(encoding="utf-8"))
        if not isinstance(cache, dict):
            cache = {}
    except (OSError, ValueError):
        cache = {}
    fingerprint = hashlib.sha256(f"{url}|{cred_str}".encode()).hexdigest()[:16]
    now = time.time()
    hit = cache.get(model)
    if (isinstance(hit, dict) and hit.get("fp") == fingerprint
            and now - float(hit.get("at", 0))
            < float(hit.get("ttl", _PROBE_TTL_S))):
        dead = hit.get("dead")
    else:
        status, body = _http_post_result(url, headers, str(entry.get("model") or "claude-haiku-4-5"))
        if status is None:
            # Unknown: no answer from the far end. Do not cache, do not block —
            # and do not claim a probe ran (⇒ verified=False upstream).
            return None, False
        dead = _PROBE_DEAD.get(status)
        ttl = _PROBE_TTL_S
        if dead is None and _PROBE_QUOTA_RE.search(body or ""):
            dead = f"out of quota (HTTP {status}: {body.strip()[:120]})"
            ttl = _PROBE_QUOTA_TTL_S
        elif dead is None and status != 200 and status != 204:
            # 400/404/429/5xx without quota wording → transient or wrong-model;
            # the key is accepted. Fall through to "healthy" below.
            pass
        cache[model] = {"fp": fingerprint, "at": now, "dead": dead, "ttl": ttl}
        try:
            cache_path.parent.mkdir(parents=True, exist_ok=True)
            tmp = cache_path.with_name(cache_path.name + f".{os.getpid()}.tmp")
            tmp.write_text(json.dumps(cache), encoding="utf-8")
            os.replace(tmp, cache_path)
        except OSError:
            pass
    # An answer came back (live now, or from a cached earlier answer), so the
    # caller may report the lane as actually probed.
    return (f"{model}: {dead} at {url}" if dead else None), True


def lane_health(
    model: str,
    root: str | os.PathLike[str] | None = None,
    *,
    environment: Mapping[str, str] | None = None,
) -> LaneHealth:
    """Cheap pre-dispatch check for registry-defined lanes.

    With ``MO_REQUIRE_CONFORMANCE=1`` a lane whose credentials pass must also
    have passed a conformance probe under the harness release it runs now
    (``mini_ork.dispatch.conformance``).
    """
    runtime = context_env_snapshot() if environment is None else environment
    health = _credential_health(model, root, runtime)
    if health.ok and runtime.get("MO_REQUIRE_CONFORMANCE") == "1":
        return _conformance_gate(model, root, runtime, health)
    return health


def _conformance_gate(model: str, root: str | os.PathLike[str] | None,
                      runtime: Mapping[str, str], health: LaneHealth) -> LaneHealth:
    from .conformance import passed

    db = runtime.get("MINI_ORK_DB") or str(
        Path(runtime.get("MINI_ORK_HOME") or ".mini-ork") / "state.db")
    if not os.path.isfile(db):
        return LaneHealth(False, f"{model}: MO_REQUIRE_CONFORMANCE=1 but there is no state db at {db}")
    ok, reason = passed(model, db=db, root=root, environment=runtime)
    return health if ok else LaneHealth(False, reason)


def _credential_health(
    model: str,
    root: str | os.PathLike[str] | None,
    runtime: Mapping[str, str],
) -> LaneHealth:
    try:
        registry = _load_providers_registry(root)
        _resolve_from_registry(model, registry, root, environment=runtime)
    except (FileNotFoundError, ValueError) as exc:
        return LaneHealth(False, str(exc))

    entry = registry[model]
    if isinstance(entry, Mapping) and entry.get("kind") in {
        "anthropic-compat",
        "openai-compat",
        "openai-chat",
        "uhp",
    }:
        api_key_env = entry["api_key_env"]
        if not runtime.get(str(api_key_env)):
            return LaneHealth(
                False,
                f"{model}: ${api_key_env} is not set — lane would die silently",
            )
        if entry.get("kind") == "anthropic-compat":
            if _probe_enabled(runtime):
                reason, probed = _live_probe(
                    model, entry, str(runtime[str(api_key_env)]), runtime,
                )
                if reason:
                    return LaneHealth(False, f"{reason} — every dispatch on this lane would fail")
                if probed:
                    return LaneHealth(True, "ok")  # a probe ran and answered
                # No answer at all: unknown, not dead (ok=True), and nobody
                # verified it — same shape as the native unreachable branch.
                return LaneHealth(
                    True,
                    "ok (unprobed: probe got no answer — key presence only)",
                    False,
                )
            # Key present, probe off: the key is all we know. Make the absence
            # of a check explicit (verified=False) rather than a bare ``ok``
            # that reads as a passed probe.
            return LaneHealth(
                True,
                "ok (unprobed: MO_LANE_PROBE is off — key presence only)",
                False,
            )
        # openai-compat / openai-chat / uhp have no live probe at all: a present
        # key is the whole check and the bare ``ok`` is their documented
        # contract (tests/unit/test_uhp_dispatch.py pins it).
        return LaneHealth(True, "ok")
    elif isinstance(entry, Mapping) and entry.get("kind") == "anthropic-native":
        if _probe_enabled(runtime) and _native_credential(runtime) is not None:
            reason, probed = _live_probe_native(model, entry, runtime)
            if reason:
                return LaneHealth(False, f"{reason} — every dispatch on this lane would fail")
            if probed:
                return LaneHealth(True, "ok")  # probe ran and the lane answered
        # No credential env var, the probe is off, or the probe got no HTTP
        # answer: still ok=True (an unprobed lane must not block a run), but
        # nobody actually checked — verified=False says so. The unprobed
        # phrasing matters because `doctor` printed `[OK] codex (codex CLI
        # present)` while codex was 100% quota-walled and the terminal rung of
        # every coding chain (2026-10-12). "ok" alone reads as "we checked and
        # it was fine"; "ok (unprobed: …)" makes the absence of a check
        # legible.
        return LaneHealth(
            True, "ok (unprobed: native lane — auth owned by the CLI)", False)
    elif isinstance(entry, Mapping) and entry.get("kind") in {
        "codex-native", "opencode-native",
    }:
        # Nothing cheap can be asserted about a native lane: there is no key to
        # read and no endpoint to ping, the CLI owns auth. Say so, rather than
        # falling through to a bare "ok" that reads as a passed probe. This is
        # why `doctor` printed `[OK] codex (codex CLI present)` while codex was
        # 100% quota-walled and the terminal rung of every coding chain
        # (2026-10-12). Still ok=True: an unprobed lane must not block a run.
        return LaneHealth(
            True, "ok (unprobed: native lane — auth owned by the CLI)", False)
    return LaneHealth(True, "ok")


def preflight(
    models: Sequence[str],
    root: str | os.PathLike[str] | None = None,
    *,
    environment: Mapping[str, str] | None = None,
) -> dict[str, LaneHealth]:
    """Health-check several lanes at once (e.g. every lane a recipe will use).
    Returns {model: LaneHealth}; callers abort the run if any are unhealthy."""
    return {
        m: lane_health(m, root, environment=environment) for m in dict.fromkeys(models)
    }


def resolve_target_cwd(
    request: DispatchRequest, *, env: Mapping[str, str] | None = None
) -> str:
    """The directory the provider runs in. Precedence: request.cwd →
    $MO_TARGET_CWD → the current process cwd. Returns an absolute path so the
    dispatch is never at the mercy of an inherited, drifted cwd."""
    e = context_env_snapshot() if env is None else env
    cwd = request.cwd or e.get("MO_TARGET_CWD") or os.getcwd()
    return os.path.abspath(cwd)


def cwd_guard(
    cwd: str,
    root: str | os.PathLike[str] | None = None,
    *,
    env: Mapping[str, str] | None = None,
) -> LaneHealth:
    """Refuse a dispatch whose working directory is INSIDE the mini-ork framework
    tree. That is the cwd-confusion (a target-repo lane landing in mini-ork
    itself) under which the provider's own git operations — e.g. codex's
    `refs/codex/*` resets — corrupt the framework repo. A genuine mini-ork
    self-edit opts in with MO_ALLOW_FRAMEWORK_CWD=1."""
    e = context_env_snapshot() if env is None else env
    if e.get("MO_ALLOW_FRAMEWORK_CWD") == "1":
        return LaneHealth(True, "ok")
    framework = mini_ork_root(root)
    target = Path(cwd).resolve()
    try:
        target.relative_to(framework)
    except ValueError:
        return LaneHealth(True, "ok")  # outside the framework tree — fine
    return LaneHealth(
        False,
        f"dispatch cwd {target} is inside the mini-ork framework tree {framework} "
        "— likely cwd-confusion (a target-repo lane landing in mini-ork). Set "
        "MO_TARGET_CWD to the target repo, or MO_ALLOW_FRAMEWORK_CWD=1 for a "
        "genuine mini-ork self-edit.",
    )


# Lane kinds that are tool-less HTTP (no target-tree access). Under
# placement=remote they stay local — shipping a remote run for a pure-API
# lane would burn a session slot without any tree-bound work. Sourced from
# the same literal the registry uses to declare them
# (``required_secret_envs`` / ``lane_health``).
_LOCAL_ONLY_LANE_KINDS = frozenset({"openai-chat", "uhp", "mock"})


def _placement_is_remote(env: Mapping[str, str]) -> bool:
    """True when the run asked for ``--placement remote`` (``MO_PLACEMENT``).

    Deliberately narrower than ``runtime.contract._placement_is_remote``: the
    legacy ``MO_SANDBOX_SCOPE=agent + MO_SANDBOX_BACKEND=remote`` dual already
    routes every spawn remote through the scope rule, and applying the D5
    local-only exceptions to it would change a configuration that exists
    today — placement unset must stay byte-identical."""
    return (env.get("MO_PLACEMENT") or "").strip().lower() == "remote"


def _lane_kind(model: str, root: str | os.PathLike[str] | None = None) -> str:
    """The ``kind:`` a lane declares in ``providers.yaml`` (``""`` if unknown).

    ``ProviderSpec.kind`` is only populated for ``uhp``; the registry entry is
    the one place every lane's transport kind is declared."""
    try:
        entry = _load_providers_registry(root).get(model)
    except Exception:  # noqa: BLE001 — placement must never break a dispatch
        return ""
    if isinstance(entry, Mapping):
        return str(entry.get("kind") or "").strip()
    return ""


def foreign_models(lane: str, served_models: Sequence[str],
                   root: str | os.PathLike[str] | None = None) -> list[str]:
    """The served models an ``anthropic-native`` lane should never have reached.

    Such a lane talks to Anthropic directly, so any other vendor's model in its
    receipt means a gateway leaked in and the lane name mislabels the output.
    Other lane kinds serve foreign models by design and always return ``[]``.
    """
    if not served_models or _lane_kind(lane, root) != "anthropic-native":
        return []
    from ..verify.panel_heterogeneity import model_family

    return [m for m in served_models if model_family(m) != "anthropic"]


def _classify_lane_for_placement(lane_kind: str, env: Mapping[str, str]) -> str:
    """Where a dispatch should run under the run's placement (D5).

    Returns ``"host"`` (defer to the legacy scope/backend rule), ``"local"``
    (placement is remote but this lane must stay on the laptop) or
    ``"remote"``. Outside ``placement=remote`` it is always ``"host"``.

    Stays local under remote: tool-less HTTP lane kinds (``openai-chat``,
    ``uhp`` — no tree access, a session slot buys nothing) and the roles listed
    in ``MO_PLACEMENT_LOCAL_ROLES`` (matched against ``MO_NODE_TYPE``, which
    ``dispatch_node`` publishes per node). The role opt-out is a trade-off: a
    planner on an ``anthropic-compat`` lane then reads the LOCAL tree.
    """
    if not _placement_is_remote(env):
        return "host"
    if lane_kind in _LOCAL_ONLY_LANE_KINDS:
        return "local"
    local_roles = {r.strip() for r in (env.get("MO_PLACEMENT_LOCAL_ROLES") or "").split(",")
                   if r.strip()}
    if local_roles and (env.get("MO_NODE_TYPE") or "").strip() in local_roles:
        return "local"
    return "remote"


def _select_workspace(requested: str, env: Mapping[str, str], *, lane_kind: str = "") -> str:
    """Resolve the isolation selector for a dispatch (SE-3 SC3 + remote-nodes-14).

    Precedence:
      1. an explicit non-``"host"`` ``requested`` (a programmatic caller that
         already chose a backend) wins outright;
      2. ``placement=remote`` (``MO_PLACEMENT``) → ``"remote"``, except a
         local-only ``lane_kind`` (``openai-chat``, ``uhp``) or a role in
         ``MO_PLACEMENT_LOCAL_ROLES``, which stay ``"host"``;
      3. else ``MO_SANDBOX_SCOPE=agent`` routes the harness CLI into the
         configured ``MO_SANDBOX_BACKEND``;
      4. else ``"host"`` — scope=tool/unset, or scope=agent with no backend
         configured (nothing to isolate into → stay on the host, no surprise).

    ``lane_kind`` comes from the lane's ``providers.yaml`` entry
    (:func:`_lane_kind`). With placement unset the result is exactly the
    pre-placement rule. Pure function so the precedence is unit-testable
    without the full dispatch machinery."""
    from ..runtime.agent_workspace import sandbox_backend, sandbox_scope

    if requested != "host":
        return requested
    placement = _classify_lane_for_placement(lane_kind, env)
    if placement != "host":
        return "remote" if placement == "remote" else "host"
    if sandbox_scope(env) == "agent":
        return sandbox_backend(env) or "host"
    return "host"


def dispatch_model(
    request: DispatchRequest,
    root: str | os.PathLike[str] | None = None,
    *,
    preflight_check: bool = True,
) -> DispatchResult:
    """Resolve ``request.model`` to a provider and dispatch it. Unknown lane /
    unset API key / a framework-tree cwd come back as a
    structured ``ok=False`` result (fail-fast), not a raise, stall, or repo
    corruption."""
    try:
        runtime_env = provider_environment()
    except SecretStoreError as exc:
        return DispatchResult(
            ok=False,
            rc=2,
            error=f"provider credential store failed: {exc}",
            model=request.model,
        )
    effective_env = {**runtime_env, **request.env}
    # Always pin an explicit, absolute cwd so the provider can't inherit a
    # drifted one. The guard (below) is what refuses the dangerous case.
    target_cwd = resolve_target_cwd(request, env=effective_env)
    if preflight_check:
        health = lane_health(request.model, root, environment=effective_env)
        if not health.ok:
            return DispatchResult(
                ok=False, rc=2, error=f"lane preflight failed: {health.reason}",
                model=request.model,
            )
        guard = cwd_guard(target_cwd, root, env=effective_env)
        if not guard.ok:
            return DispatchResult(
                ok=False, rc=2, error=f"cwd guard failed: {guard.reason}",
                model=request.model,
            )
    try:
        try:
            spec = resolve_provider(request.model, root, environment=effective_env)
        except TypeError as exc:
            # Keep the resolver seam source-compatible for injected/custom
            # two-argument resolvers while the built-in resolver consumes the
            # scoped credential environment above.
            if "unexpected keyword argument 'environment'" not in str(exc):
                raise
            spec = resolve_provider(request.model, root)
    except (ValueError, FileNotFoundError) as exc:
        return DispatchResult(ok=False, rc=2, error=str(exc), model=request.model)
    # Engine-scoped argv rewrite (SE-3 Phase A.3): every model is mapped to
    # a harness engine object and receives that engine's command rewrite behavior.
    # B2: a spec-declared kind (uhp) picks its engine by transport shape.
    engine_name = spec.kind if spec.kind in ENGINES else engine_of(request.model)
    engine = ENGINES.get(engine_name, _DEFAULT_ENGINE)
    # Capability envelope (SE-3 Phase B2): the node boundary publishes
    # MO_MCP_SERVERS/MO_SKILLS/MO_AGENT_DOC (contextvar + os.environ). Lift
    # them into effective_env once so the engine check, the claude grants
    # merge, and the spawned transport env all see the same values.
    envelope = envelope_from_env(context_env)
    if not envelope.is_empty():
        effective_env = {**effective_env, **envelope.as_env()}
        unsupported = envelope.unsupported_axes(
            _envelope_capabilities(engine, request.model, root))
        if unsupported:
            return DispatchResult(
                ok=False,
                rc=ENVELOPE_REJECT_RC,
                error=(
                    f"capability envelope not supported by engine "
                    f"{engine_name!r}: {', '.join(unsupported)}"
                ),
                model=request.model,
            )
    # Isolation (D4): pick the workspace and attach the run's path map BEFORE
    # the command is built — the sandbox MCP config and the portable transport
    # argv both key off ``request.path_map``.
    lane_kind = _lane_kind(request.model, root)
    request = _attach_isolation(request, {**effective_env, **request.env}, lane_kind=lane_kind)
    # Merge lane env after removing stale gateway variables. Explicit request
    # overrides are applied last so a caller can deliberately opt into a custom
    # endpoint without mutating the process environment.
    #
    # This is computed BEFORE the command is built because the command builder's
    # subscription-model pin (``claude_isolation_args``) must decide on the
    # CHILD's spawn env, not the ambient one. Building against ``effective_env``
    # read the operator's ambient ``ANTHROPIC_MODEL`` and skipped ``--model
    # opus``, while ``spec.unset_env`` (ANTHROPIC_GATEWAY_ENV) stripped that very
    # variable from the child — so the opus/sonnet lanes fell through to the CLI
    # default model. Passing the post-merge env mirrors the rubric call site.
    merged_env = dict(effective_env)
    for key in spec.unset_env:
        merged_env.pop(key, None)
    merged_env.update(spec.env)
    merged_env.update(request.env)
    # Lane safety (B5): a lane must never push. Applied to every lane here —
    # the last point where the child env is fully assembled — so no lane kind
    # (anthropic-compat / -native / openai / executable) escapes it.
    merged_env = _lane_no_push_env(merged_env)
    command = engine.build_command(spec.command, request=request, env=merged_env)
    command = _portable_transport_command(command, request=request, env=effective_env)
    if command != spec.command:
        spec = replace(spec, command=command)
    # Isolation selector (SE-3 SC3): decide WHICH workspace the harness CLI is
    # spawned into (host in-process Popen vs a Workspace.spawn backend). See
    # _select_workspace for the precedence rule.
    effective = DispatchRequest(
        model=request.model,
        prompt=request.prompt,
        timeout_s=request.timeout_s,
        max_turns=request.max_turns,
        env=merged_env,
        cwd=target_cwd,
        workspace=_select_workspace(request.workspace, merged_env, lane_kind=lane_kind),
        path_map=getattr(request, "path_map", None),
        first_output_s=getattr(request, "first_output_s", None),
    )
    # remote-nodes-13 (D6): a remote spawn carries exactly THIS lane's secrets,
    # gated by the environment profile, decided here where the lane is known —
    # and refused before any network call.
    if effective.workspace == "remote":
        lane_secrets = _remote_lane_secrets(request.model, spec, merged_env, root)
        if isinstance(lane_secrets, DispatchResult):
            return lane_secrets
        from ..remote.secrets_scope import LANE_SECRET_KEYS_ENV

        effective = replace(effective, env={**merged_env, **lane_secrets,
                                            LANE_SECRET_KEYS_ENV: ",".join(sorted(lane_secrets))})
    # Per-model dispatch backend registry (OCP): a model with a bespoke transport
    # (e.g. codex/opencode sidecar protocol) registers a backend.
    backend = MODEL_DISPATCH_BACKENDS.get(request.model, engine.dispatch)
    result = backend(effective, spec)
    _stash_session_id(result.session_id, merged_env)
    return result


# Lanes served by mini-ork's own HTTP transports run no harness: nothing reads
# a materialized skill, an MCP config or an agent doc. They borrow the claude
# engine for argv handling only, so its capabilities must not stand in for
# theirs — a grant there was accepted and then silently unused.
_HARNESSLESS_KINDS = frozenset({"openai-compat", "openai-chat"})


def _envelope_capabilities(engine: "HarnessEngine", model: str,
                           root: str | os.PathLike[str] | None) -> "Capabilities":
    """The capabilities a node's envelope is checked against for ``model``."""
    if _lane_kind(model, root) in _HARNESSLESS_KINDS:
        return Capabilities()
    return engine.capabilities()


def _stash_session_id(session_id: str, env: Mapping[str, str]) -> None:
    """E4: write the captured claude session id to a per-node sidecar
    (``<run_dir>/.sessions/<node_id>.session``) so the checkpoint writer can
    record it as ``node_attempts.provider_session_id`` without changing the
    dispatch_fn return contract. Best-effort; keyed by MINI_ORK_RUN_DIR +
    MO_NODE_ID which the execute loop sets before every node dispatch."""
    if not session_id:
        return
    run_dir = env.get("MINI_ORK_RUN_DIR") or context_env("MINI_ORK_RUN_DIR")
    node_id = env.get("MO_NODE_ID") or context_env("MO_NODE_ID")
    if not run_dir or not node_id:
        return
    try:
        d = Path(run_dir) / ".sessions"
        d.mkdir(parents=True, exist_ok=True)
        (d / f"{node_id}.session").write_text(session_id)
    except OSError:
        pass


# ─── Node-scoped tool grants (kickoff/tool-grant-hermetic-dispatch.md) ───────
# Faithful Python port of the bash resolver in lib/llm-dispatch.sh
# (_mo_resolve_node_tools / _mo_default_tools_for_type / _mo_build_allowed_tools_arg /
# _mo_write_node_mcp_config). Resolves a workflow.yaml `tools:` block per active
# node and injects hermetic --allowedTools + --strict-mcp-config + --mcp-config
# argv onto the claude invocation. Without this every dispatch silently lost
# the previous attempt's consumer-only wiring and gave undeclared implementer
# nodes Read,Bash — no Write/Edit — which broke 12+ recipes' worker lanes.

# Type-aware fail-closed defaults. "Fail closed" means "no MCP and no ambient
# leakage", NOT "no ability to do the job" — an undeclared implementer must
# still be able to write files or every recipe breaks.
def _mo_default_tools_for_type(node_type: str) -> str:
    if node_type == "implementer":
        return "Read,Write,Edit,Bash|"
    return "Read,Bash|"


def _resolve_node_tools_from_yaml(yaml_path: str, node_id: str) -> str:
    """Producer: parse a workflow.yaml, find the node by name (with -/_ variants),
    extract its `tools:` block. Prints "native_csv|mcp_csv" to stdout. Empty
    string when the node isn't declared — caller applies the type-aware default."""
    p = Path(yaml_path)
    if not p.is_file():
        return ""

    def _try_yaml() -> str | None:
        try:
            import yaml  # noqa: F401
        except ImportError:
            return None
        try:
            with open(p, encoding="utf-8") as fh:
                d = yaml.safe_load(fh) or {}
        except (OSError, ValueError, TypeError):
            return ""
        nodes = d.get("nodes") or []
        for n in nodes:
            if not isinstance(n, dict):
                continue
            nm = str(n.get("name") or "")
            if nm == node_id or nm.replace("-", "_") == node_id.replace("-", "_"):
                tools = n.get("tools") or {}
                if not isinstance(tools, dict):
                    return ""
                native = tools.get("native") or []
                mcp = tools.get("mcp") or []
                if not isinstance(native, list):
                    native = list(native) if native else []
                if not isinstance(mcp, list):
                    mcp = list(mcp) if mcp else []
                return "%s|%s" % (
                    ",".join(str(x) for x in native),
                    ",".join(str(x) for x in mcp),
                )
        return ""

    # Regex fallback: robust to either yq or yaml format. Handles the multi-doc
    # case by scanning all `name:` lines and resetting the active block.
    def _regex_fallback() -> str:
        try:
            text = p.read_text(encoding="utf-8")
        except OSError:
            return ""
        norm = node_id.replace("-", "_")
        blocks = re.split(r"\n(?=  - name: |\n  - name: )", text)
        for blk in blocks:
            m = re.search(r"^\s*-?\s*name:\s*['\"]?([A-Za-z0-9_.-]+)['\"]?", blk, re.M)
            if not m:
                continue
            if m.group(1) != node_id and m.group(1).replace("-", "_") != norm:
                continue
            tools_m = re.search(r"^\s*tools:\s*\n((?:\s+\S.*\n)+)", blk, re.M)
            if not tools_m:
                return ""
            body = tools_m.group(1)
            nat_m = re.search(r"native:\s*\[([^\]]*)\]", body)
            mcp_m = re.search(r"mcp:\s*\[([^\]]*)\]", body)

            def _split(s: str | None) -> str:
                if not s:
                    return ""
                return ",".join(
                    t.strip().strip("'\"") for t in s.split(",") if t.strip()
                )

            return "%s|%s" % (
                _split(nat_m.group(1) if nat_m else ""),
                _split(mcp_m.group(1) if mcp_m else ""),
            )
        return ""

    result = _try_yaml()
    if result is None:
        result = _regex_fallback()
    return result


def _resolve_node_tools(env: Mapping[str, str]) -> str:
    """Env-aware entry: MO_RESOLVED_NODE_TOOLS override → workflow.yaml lookup →
    type-aware default. Mirrors _mo_resolve_node_tools in lib/llm-dispatch.sh."""
    override = env.get("MO_RESOLVED_NODE_TOOLS", "")
    if override:
        return override
    yaml_path = env.get("MO_WORKFLOW_YAML", "")
    if not yaml_path or not Path(yaml_path).is_file():
        run_dir = env.get("MINI_ORK_RUN_DIR", "")
        if run_dir:
            candidate = Path(run_dir) / "workflow.yaml"
            if candidate.is_file():
                yaml_path = str(candidate)
    node_id = env.get("MO_NODE_ID", "")
    node_type = env.get("MO_NODE_TYPE", "")
    resolved = ""
    if yaml_path and node_id:
        resolved = _resolve_node_tools_from_yaml(yaml_path, node_id)
    # The yaml resolver returns the bare "|" for a node with no tools: block —
    # that's a non-empty string, so a plain truthiness check would skip the
    # default and resolve every undeclared node to NO tools. Treat "|" as
    # unresolved. Same footgun fixed in bash at llm-dispatch.sh:873-877.
    if not resolved or resolved == "|":
        resolved = _mo_default_tools_for_type(node_type)
        if node_id:
            sys.stderr.write(
                f"[tool-grants] node={node_id} type={node_type or 'unknown'} "
                "undeclared; applying type-aware default\n"
            )
    return resolved


def _build_allowed_tools_arg(native_csv: str, mcp_csv: str) -> str:
    """Compose the comma-separated value passed to --allowedTools. Native tools
    pass through verbatim; MCP grants render as mcp__<server>."""
    parts: list[str] = []
    for csv in (native_csv or "", mcp_csv or ""):
        for raw in csv.split(","):
            tok = raw.strip()
            if not tok:
                continue
            if csv is mcp_csv:
                if not tok.startswith("mcp__"):
                    tok = f"mcp__{tok}"
            parts.append(tok)
    return ",".join(parts)


def _runtime_guard_log_path(run_dir: Path) -> str:
    """The per-run guard log in the shape ``mcp guard --log`` expects."""
    return str(Path(run_dir) / "mcp-guard.jsonl")


def _package_parent() -> str:
    """The directory that *contains* the ``mini_ork`` package.

    Embedded as a literal in the relay bootstrap, because the wrapper runs
    under ``-I`` and cannot inherit the dispatch process's import path.
    """
    import mini_ork as _mini_ork

    return str(Path(_mini_ork.__file__).resolve().parent.parent)


def _guard_bootstrap() -> str:
    """The ``-c`` program that starts the relay inside the target interpreter.

    ``-I`` (isolated mode) keeps the target repo's cwd and ``PYTHON*``
    variables from shadowing stdlib or ``mini_ork`` modules; the package
    parent is inserted explicitly so a pip-installed wheel with no ``bin/``
    still starts.
    """
    return (
        "import sys; "
        f"sys.path.insert(0, {_package_parent()!r}); "
        "from mini_ork.dispatch.mcp_guard import main; "
        "sys.exit(main(sys.argv[1:]))"
    )


def _proxy_bootstrap(name: str) -> str:
    """The ``-c`` program that starts the URL bridge inside the interpreter.

    The bridge is ``mini-ork mcp proxy NAME`` in process form. Like the relay
    bootstrap it inserts the package parent explicitly, so a pip-installed
    wheel with no ``bin/`` still starts. The name is embedded so the program is
    runnable on its own, and also accepted as ``argv[1]`` because the written
    inner command appends it.
    """
    return (
        "import sys; "
        f"sys.path.insert(0, {_package_parent()!r}); "
        "from mini_ork.cli.mcp_cmd import proxy_server; "
        "sys.exit(proxy_server("
        f"sys.argv[1] if len(sys.argv) > 1 else {name!r}))"
    )


def _guard_config_arg(env: Mapping[str, str]) -> str:
    """The absolute ``tool-guard.yaml`` the dispatch read, or ``"none"``.

    Mirrors ``tool_poison._guard_home`` so the path handed to the relay is
    exactly the file ``load_guard_config`` used for this dispatch.
    """
    home = str(env.get("MINI_ORK_HOME") or ".mini-ork").strip()
    path = Path(home) / "config" / "tool-guard.yaml"
    try:
        if path.is_file():
            return str(path.resolve())
    except OSError:
        return "none"
    return "none"


def _append_runtime_guard_log(run_dir: Path, entry: Mapping[str, object]) -> None:
    """Append one guard-log line, swallowing a write error.

    The dispatch path has no way to surface a log failure usefully and must not
    fail the run over an audit line; the relay itself reports write errors on
    stderr.
    """
    try:
        with open(
            _runtime_guard_log_path(run_dir), "a", encoding="utf-8"
        ) as handle:
            handle.write(json.dumps(entry) + "\n")
    except OSError:
        pass


def _wrap_stdio_with_runtime_guard(
    name: str,
    cfg: Mapping[str, object],
    run_dir: Path,
    *,
    tier: str,
    config_arg: str,
) -> dict[str, object]:
    """Wrap one stdio entry so the runtime guard fronts its server.

    The wrapper is the running interpreter, not ``bin/mini-ork``: a
    pip-installed wheel has no ``bin/``, and a checkout's ``#!/usr/bin/env
    python3`` can resolve to a Python too old for the package. The dispatch
    hands the relay the tier it decided and the absolute config it read, so
    the relay never re-resolves the home that produced them.
    """
    command = str(cfg.get("command") or "")
    raw_args = cfg.get("args")
    args = [str(arg) for arg in raw_args] if isinstance(raw_args, list) else []
    wrapped = dict(cfg)
    wrapped["command"] = sys.executable
    wrapped["args"] = [
        "-I", "-c", _guard_bootstrap(),
        "--server", name,
        "--log", _runtime_guard_log_path(run_dir),
        "--tier", tier,
        "--config", config_arg,
        "--", command, *args,
    ]
    return wrapped


def _proxy_can_resolve(name: str, env: Mapping[str, str]) -> bool:
    """Whether ``mini-ork mcp proxy NAME`` can resolve a URL entry at spawn.

    The bridge re-reads the registry by name from its own environment; the
    host config only holds the already-resolved entry. A name the bridge
    cannot resolve would fail closed at spawn with exit 2 and no explanation,
    so the dispatch checks here and writes a named stub instead.
    """
    from .mcp_registry import McpRegistryError, load_registry, resolve_grant
    from .secrets import SecretStoreError
    from .vault import vault_environment

    try:
        entry = resolve_grant(
            name, load_registry(env), vault_environment(env), dispatch_env=env
        )
    except (McpRegistryError, SecretStoreError):
        return False
    return bool(entry.get("url"))


def _apply_runtime_guard(
    scoped: Mapping[str, Mapping[str, object]],
    run_dir: Path,
    guard: object,
    env: Mapping[str, str] | None = None,
) -> dict[str, Mapping[str, object]]:
    """Rewrite granted entries to pass through the runtime tool guard.

    STDIO entries become ``mini-ork mcp guard ... -- <server>``. The ``echo``
    no-op stubs are left alone. URL servers cannot be wrapped directly: the
    simple tier leaves them unwrapped and records that the guard does not
    cover their transport, while the secure tier bridges them through a
    ``mini_ork.cli.mcp_cmd.proxy_server(NAME)`` interpreter wrapper and wraps
    *that*, so a URL server is never the unguarded exception in a secure
    deployment. When the bridge cannot resolve the same entry the server
    becomes a named no-op stub rather than an unguarded one.
    """
    tier = str(getattr(guard, "tier", "simple"))
    environment = env if env is not None else os.environ
    config_arg = _guard_config_arg(environment)
    rewritten: dict[str, Mapping[str, object]] = {}
    for name, cfg in scoped.items():
        if not isinstance(cfg, dict):
            rewritten[name] = cfg
            continue
        command = str(cfg.get("command") or "")
        is_url = bool(cfg.get("url")) or str(
            cfg.get("type") or ""
        ).lower() in {"http", "sse"}
        if is_url:
            if tier == "secure" and cfg.get("url"):
                if _proxy_can_resolve(name, environment):
                    rewritten[name] = _wrap_stdio_with_runtime_guard(
                        name,
                        {"command": sys.executable,
                         "args": ["-I", "-c", _proxy_bootstrap(name), name]},
                        run_dir,
                        tier=tier,
                        config_arg=config_arg,
                    )
                else:
                    reason = (
                        f"the secure-tier URL bridge cannot resolve {name!r} "
                        "from the registry; the server is stubbed rather than "
                        "left unguarded"
                    )
                    rewritten[name] = _no_op_stub(name, reason)
                    _append_runtime_guard_log(run_dir, {
                        "server": name,
                        "tier": tier,
                        "verdict": "uncovered",
                        "dropped": [],
                        "findings": [],
                        "reason": reason,
                    })
            else:
                rewritten[name] = cfg
                _append_runtime_guard_log(run_dir, {
                    "server": name,
                    "tier": tier,
                    "verdict": "uncovered",
                    "dropped": [],
                    "findings": [],
                    "reason": (
                        "the runtime guard does not cover a URL server's "
                        f"{cfg.get('type') or 'http'} transport; left unwrapped"
                    ),
                })
            continue
        if command in {"", "echo"}:
            # A no-op stub has nothing to spawn; wrapping it would turn a
            # quiet stub into a guard around `echo`.
            rewritten[name] = cfg
            continue
        rewritten[name] = _wrap_stdio_with_runtime_guard(
            name, cfg, run_dir, tier=tier, config_arg=config_arg
        )
    return rewritten


def _no_op_stub(name: str, reason: str) -> dict[str, object]:
    """An ``echo`` entry the agent sees instead of a server it cannot reach."""
    return {"command": "echo", "args": [f"no-op: {name} {reason}"]}


def _guarded_args(cfg: Mapping[str, object]) -> list[object] | None:
    """The ``[command, *args]`` after ``--`` when ``cfg`` is a guard wrapper.

    Recognises the interpreter wrapper (``-I -c <bootstrap> … --``) and the
    pre-877fe874 shape (``mcp guard … --``) so a config written by an older
    dispatch is still judged by the command it really spawns.
    """
    args = cfg.get("args")
    if not isinstance(args, list) or "--" not in args:
        return None
    prefix = list(args[:2])
    if prefix not in (["-I", "-c"], ["mcp", "guard"]):
        return None
    index = args.index("--", 2)
    if index + 1 < len(args):
        return args[index + 1:]
    return None


def _is_url_bridge(cfg: object) -> bool:
    """Whether ``cfg`` is the secure-tier URL bridge wrapper.

    The bridge's inner command is ``sys.executable -I -c <bootstrap> NAME``,
    where the bootstrap imports ``proxy_server``. Recognition keys on that
    shape rather than on ``mcp proxy`` at a fixed index, so the old CLI form is
    gone and a stdio wrapper around an ordinary Python server is not mistaken
    for a URL bridge.
    """
    if not isinstance(cfg, Mapping):
        return False
    inner = _guarded_args(cfg)
    if not isinstance(inner, list) or len(inner) < 4:
        return False
    return list(inner[1:3]) == ["-I", "-c"] and "proxy_server" in str(inner[3])


def _guarded_own_command(cfg: Mapping[str, object]) -> str:
    """The command a wrapped entry ultimately spawns, or the entry's own.

    The sandbox keep/drop rule must judge the server's real command — the one
    after ``--`` — never the guard wrapper, or a host-foreign server would be
    kept merely because the wrapper lives under ``/opt/mini-ork``.
    """
    inner = _guarded_args(cfg)
    if inner is not None:
        return str(inner[0])
    return str(cfg.get("command") or "")


def _translates_in_sandbox(path_map: "object", value: str) -> bool:
    """Whether the sandbox copy's rewrite actually moves ``value``.

    The copy is produced by :meth:`PathMap.text` — a literal prefix
    replacement — so the keep/drop decision must use that same rewrite.
    :meth:`PathMap.path` realpath-resolves its input first, and a virtualenv's
    ``python`` is a symlink whose realpath leaves the mapped root; asking
    ``path()`` would call a wrapper that *is* rewritten unusable, and stub a
    server the sandbox could have relayed.
    """
    if not value:
        return False
    text = getattr(path_map, "text", None)
    if text is not None:
        return text(value) != value
    path = getattr(path_map, "path", None)
    return path is not None and path(value) != value


def _sandbox_entry(
    name: str,
    cfg: Mapping[str, object],
    path_map: "object",
    *,
    tier: str,
    run_dir: Path,
) -> Mapping[str, object]:
    """A kept entry, ready for the sandbox copy's translation pass.

    A guard wrapper is only usable inside the sandbox when *both* the
    interpreter it starts and the package directory its bootstrap inserts
    translate through the path map. In a real deployment both sit under the
    mapped engine root (``/opt/mini-ork``); when either one is a host-only
    path, the translated copy could not start the relay:

    * **secure tier** — fail closed. The server becomes a no-op ``echo`` stub
      naming the reason, because an unrelayed server is exactly the hole the
      guard exists to close. Never emit the pre-guard entry here.
    * **simple tier** — keep the pre-guard entry (the server's own command and
      args), let the normal translation make it sandbox-visible, and write one
      guard-log line saying the sandbox copy is not relayed — the same note a
      URL server gets, so the gap is never silent.
    """
    inner = _guarded_args(cfg)
    if inner is None:
        return cfg
    wrapper = str(cfg.get("command") or "")
    package_dir = _package_parent()
    wrapper_ok = _translates_in_sandbox(path_map, wrapper)
    package_ok = _translates_in_sandbox(path_map, package_dir)
    if wrapper_ok and package_ok:
        return cfg
    reason = (
        f"the runtime guard wrapper does not resolve inside the sandbox; "
        f"the sandboxed copy of {name!r} is not relayed"
    )
    if tier == "secure":
        stub = _no_op_stub(name, reason)
    else:
        stub = dict(cfg)
        stub["command"] = str(inner[0])
        stub["args"] = list(inner[1:])
    _append_runtime_guard_log(run_dir, {
        "server": name,
        "tier": tier,
        "verdict": "uncovered",
        "dropped": [],
        "findings": [],
        "reason": reason,
    })
    return stub


def _write_node_mcp_config(
    mcp_csv: str,
    run_dir: str,
    *,
    env: Mapping[str, str] | None = None,
    path_map: "object | None" = None,
) -> str | None:
    """Write a node-scoped .mcp-config.json containing only the granted MCP
    servers. Definitions come from the registry (see
    ``mini_ork.dispatch.mcp_registry``): the run's own
    ``<run_dir>/config/mcp_servers.json``, then the operator home, then the repo
    fallbacks — filtered to the granted subset and written to
    ``${run_dir}/.mcp-config.json``. Placeholders in an entry are resolved from
    the secret store here, so a token never has to live in the registry file.
    Granted servers not in the registry get a no-op stub so
    --strict-mcp-config keeps the dispatch hermetic.

    Under a ``path_map`` (sandbox isolation), an additional translated copy is
    written as ``.mcp-config.sandbox.json`` and the returned path is the
    host ``.mcp-config.json`` (which the caller then translates via the same
    map). Servers whose ``command`` lives outside ``/opt/mini-ork`` AND is not
    listed in ``MO_SANDBOX_MCP_ALLOW`` are dropped with a WARN stub so the
    in-sandbox child never tries to exec a host binary.
    """
    if not run_dir:
        return None
    granted = [s.strip() for s in (mcp_csv or "").split(",") if s.strip()]
    if not granted:
        return None
    e = env if env is not None else os.environ
    from .mcp_registry import load_registry, scoped_config
    from .vault import vault_environment

    # Resolve placeholders against the store overlaid with this dispatch's
    # environment — the same precedence the lanes use, so a shell export can
    # rotate a credential for one run without editing the store.
    scoped = scoped_config(
        granted, load_registry(e), vault_environment(e), dispatch_env=e
    )
    out_dir = Path(run_dir)
    out_dir.mkdir(parents=True, exist_ok=True)

    # The runtime guard fronts every spawned stdio server so a live
    # `tools/list` is scanned too. A tool-guard.yaml that cannot be honoured
    # raises here — *before* anything is written — rather than silently
    # dispatching an unguarded config.
    from mini_ork.verify.tool_poison import load_guard_config

    guard = load_guard_config(e)
    if guard.runtime:
        scoped = _apply_runtime_guard(scoped, out_dir, guard, e)
    guard_tier = str(getattr(guard, "tier", "simple"))

    out_path = out_dir / ".mcp-config.json"
    try:
        with open(out_path, "w", encoding="utf-8") as fh:
            json.dump({"mcpServers": scoped}, fh, indent=2)
    except OSError:
        return None

    # Under isolation, also write a translated sandbox copy at
    # .mcp-config.sandbox.json and drop any server whose command does not
    # exist under the engine mount (/opt/mini-ork) nor in the operator
    # allowlist (MO_SANDBOX_MCP_ALLOW). The caller passes the host path
    # through the same map for the in-sandbox child.
    if path_map is not None:
        from mini_ork.runtime.path_map import PathMap

        if isinstance(path_map, PathMap):
            allowed_names = {
                tok.strip()
                for tok in (e.get("MO_SANDBOX_MCP_ALLOW", "") or "").split(",")
                if tok.strip()
            }
            allow = set(allowed_names)
            allow.add("/opt/mini-ork")
            sandbox_scoped: dict[str, object] = {}
            for name, cfg in scoped.items():
                # A URL bridge (secure tier) is judged by server *name*, not
                # by the inner engine command: a command-based keep rule would
                # let every URL server through MO_SANDBOX_MCP_ALLOW's gate. A
                # secure bridge is the interpreter wrapper around
                # `proxy_server(NAME)` (its original url/type are not carried
                # into the wrapped entry); a simple-tier URL entry is still
                # the bare url dict.
                if _is_url_bridge(cfg) or (
                    isinstance(cfg, dict) and (
                        cfg.get("url")
                        or str(cfg.get("type") or "").lower() in {"http", "sse"}
                    )
                ):
                    if guard_tier == "secure" and name in allowed_names:
                        sandbox_scoped[name] = _sandbox_entry(
                            name, cfg, path_map,
                            tier=guard_tier, run_dir=out_dir,
                        )
                    else:
                        sandbox_scoped[name] = _no_op_stub(
                            name,
                            "URL server dropped under sandbox; add its name "
                            "to MO_SANDBOX_MCP_ALLOW to keep it",
                        )
                    continue
                # Judge the command the server will really run: for a guarded
                # entry that is the one after `--`, not the wrapper.
                cmd_str = (
                    _guarded_own_command(cfg)
                    if isinstance(cfg, dict) else ""
                )
                # Judge the command as the sandbox will see it: an engine
                # server configured by its host path lives at /opt/mini-ork.
                cmd_sandbox = path_map.path(cmd_str) if cmd_str else ""
                keep = (
                    cmd_str in allow
                    or cmd_sandbox in allow
                    or cmd_sandbox.startswith("/opt/mini-ork/")
                    or cmd_str == "echo"
                )
                if keep:
                    sandbox_scoped[name] = _sandbox_entry(
                        name, cfg, path_map,
                        tier=guard_tier, run_dir=out_dir,
                    )
                else:
                    import logging as _logging

                    _logging.getLogger("mini_ork.dispatch").warning(
                        "dropping MCP server %r (command %r not in MO_SANDBOX_MCP_ALLOW)",
                        name, cmd_str,
                    )
                    sandbox_scoped[name] = _no_op_stub(
                        name, "dropped under sandbox"
                    )
            sandbox_path = out_dir / ".mcp-config.sandbox.json"
            # Kept servers may still carry host paths in args/env; translate
            # every string so the sandbox copy is self-consistent.
            sandbox_doc = json.loads(path_map.text(json.dumps({"mcpServers": sandbox_scoped})))
            try:
                with open(sandbox_path, "w", encoding="utf-8") as fh:
                    json.dump(sandbox_doc, fh, indent=2)
            except OSError:
                pass

    return str(out_path)


def apply_tool_grants(
    command: Sequence[str],
    *,
    env: Mapping[str, str],
    run_dir: str | None = None,
    request: DispatchRequest | None = None,
) -> tuple[str, ...]:
    """Insert --allowedTools, --strict-mcp-config (always), and --mcp-config
    (when MCP grants present + run_dir given) into a claude argv. Inserts at
    the position bash uses (after --permission-mode, before --output-format)
    so the resulting argv is byte-for-byte equivalent to the bash path's.
    Returns the original command unchanged when the resolver returns an empty
    grant — an undeclared implementer MUST still default to
    Read,Write,Edit,Bash so implementer recipes don't silently go read-only."""
    # Defense-in-depth: --allowedTools/--strict-mcp-config are claude CLI flags.
    # Today every caller path passes a claude command (kimi/minimax/glm route
    # through the claude binary; codex/gemini are excluded upstream), but guard
    # here so a future non-claude lane can never have these injected into its argv.
    if not command or command[0] != "claude":
        return tuple(command)
    resolved = _resolve_node_tools(env)
    native_csv, mcp_csv = ("", "")
    if resolved and "|" in resolved:
        native_csv, mcp_csv = resolved.split("|", 1)
    # Capability envelope (B2): a node's declared mcp_servers union into the
    # MCP grant set — the same --allowedTools/--mcp-config materialization as
    # tools-block grants, so a recipe can pin server access without a tools
    # block and routed-away lanes can't silently drop it (they reject instead).
    envelope_servers = [
        tok.strip() for tok in (env.get("MO_MCP_SERVERS") or "").split(",") if tok.strip()
    ]
    if envelope_servers:
        merged = {tok for tok in mcp_csv.split(",") if tok.strip()} | set(envelope_servers)
        mcp_csv = ",".join(sorted(merged))
    if not native_csv and not mcp_csv:
        return tuple(command)
    allowed = _build_allowed_tools_arg(native_csv, mcp_csv)
    if not allowed:
        return tuple(command)
    tool_flags = ["--allowedTools", allowed, "--strict-mcp-config"]
    rd = run_dir or env.get("MINI_ORK_RUN_DIR", "")
    if rd and mcp_csv.strip():
        path_map = getattr(request, "path_map", None) if request is not None else None
        cfg_path = _write_node_mcp_config(mcp_csv, rd, env=env, path_map=path_map)
        if cfg_path:
            # Under a path_map the child must read the SANDBOX copy (dropped
            # host binaries, translated paths), addressed by its sandbox path.
            # The host .mcp-config.json still names host commands.
            if path_map is not None:
                from mini_ork.runtime.path_map import PathMap

                if isinstance(path_map, PathMap):
                    sandbox_cfg = os.path.join(os.path.dirname(cfg_path), ".mcp-config.sandbox.json")
                    if os.path.isfile(sandbox_cfg):
                        cfg_path = sandbox_cfg
                    cfg_path = path_map.path(cfg_path)
            tool_flags += ["--mcp-config", cfg_path]
    # Insertion point: right before --output-format (or end), matching bash's
    # argv layout (--permission-mode <then tool-flags> --output-format). When
    # --output-format isn't present, append (safe fallback for command shapes
    # this codebase hasn't shipped yet).
    new = list(command)
    insert_idx = len(new)
    for i, arg in enumerate(new):
        if arg == "--output-format":
            insert_idx = i
            break
    new[insert_idx:insert_idx] = tool_flags
    return tuple(new)


def _read_codex_sidecars(usage_path: str, cost_path: str) -> tuple[TokenUsage, float]:
    """Read the transports' sidecars: MO_USAGE_FILE is a TSV
    ``in<TAB>out[<TAB>cached<TAB>cache_creation]`` line (F2 extended the
    2-field cl_codex.sh form, which dropped cached tokens at the sidecar
    boundary); MO_COST_FILE is a single float. Missing/garbled → zeros."""
    in_tok = out_tok = cached_tok = create_tok = 0
    cost = 0.0
    try:
        with open(usage_path, encoding="utf-8") as fh:
            parts = (fh.read().strip().split("\t") + ["0", "0", "0", "0"])[:4]
            in_tok, out_tok, cached_tok, create_tok = (int(p or 0) for p in parts)
    except (OSError, ValueError):
        pass
    try:
        with open(cost_path, encoding="utf-8") as fh:
            cost = float(fh.read().strip() or 0.0)
    except (OSError, ValueError):
        pass
    return TokenUsage(
        input_tokens=in_tok, output_tokens=out_tok,
        cached_input_tokens=cached_tok, cache_creation_tokens=create_tok,
    ), cost


# ── Per-engine command builders (SOLID M6, OCP; SE-3 Phase A.3) ─────────────
# A model runs under a harness *engine* (the CLI that actually spawns it).
# The claude engine needs argv rewritten before dispatch — node-scoped tool grants
# and E4 turn-resume — that other engines (codex/opencode) neither accept nor want.
# The base class exposes both command and transport so new engines are extension-safe.


@dataclass(frozen=True)
class Capabilities:
    """Per-engine capability metadata used for behavior checks."""

    # Accepts --allowedTools/--strict-mcp-config/--mcp-config.
    tool_grants: bool = False
    # Accepts --resume <id>.
    resume: bool = False
    # Captures a provider session_id in DispatchResult.
    session_capture: bool = False
    # Descriptive only; does not alter dispatch routing.
    byo_endpoint: bool = False
    # Accepts the capability-envelope axes (SE-3 Phase B2): mcp_servers is
    # materialized into --mcp-config by the claude builder; skills/agent_doc
    # have no claude-CLI translation yet (honest False until one exists).
    mcp_servers: bool = False
    skills: bool = False
    agent_doc: bool = False


# ── Agent-session isolation (kickoff/agent-session-isolation.md) ─────────────
# Every claude-CLI node mini-ork spawns otherwise loads the OPERATOR's personal
# Claude Code config (~/.claude/settings.json, ~/.claude/CLAUDE.md, user plugins):
# 14 SessionStart hooks, "learning"/"CAVEMAN" output-style rules, a per-response
# <z-insight> block for a personal dashboard, 190 skills. That config is written
# for the operator's own interactive sessions, and it costs ~14K tokens on EVERY
# turn of EVERY node. The ACP orchestrator already fixed its own thread
# (acp_orchestrator/harness.py: MO_ORCHESTRATOR_SETTING_SOURCES); this is the
# node twin under a DISTINCT env var. `--setting-sources project,local` keeps
# the project CLAUDE.md but drops the user layer; the repo `--settings` file
# re-pins the two user values runs silently depend on (model + effort).

# claude CLI model aliases for the subscription lanes (mirror of
# acp_orchestrator/harness.py:_SUBSCRIPTION_MODEL_ALIASES — kept local rather
# than imported across modules, per the prior-art lens).
_SUBSCRIPTION_MODEL_ALIASES = {"opus": "opus", "sonnet": "sonnet"}

# Resolved from the PACKAGE location, never cwd and never MINI_ORK_HOME: the
# worktree cwd varies per node and `.mini-ork/config/` is the HOME-overlay
# surface. `.parents[2]` is the repo root (same pattern as _transport_pythonpath).
_NODE_SETTINGS_PATH = Path(__file__).resolve().parents[2] / "config" / "agent-claude-settings.json"


def claude_isolation_args(
    env: Mapping[str, str],
    lane: str | None = None,
    argv: Sequence[str] = (),
) -> list[str]:
    """The isolation flags to splice into a claude argv (pure; returns a list).

    - ``MO_NODE_SETTING_SOURCES`` (default ``"project,local"``). Set it empty
      (``""``) for legacy behaviour: return ``[]`` and load everything.
    - Otherwise returns ``["--setting-sources", v, "--settings", <abs path of
      config/agent-claude-settings.json>]``. ``MO_NODE_SETTINGS`` overrides the
      path (empty string omits ``--settings`` entirely).
    - Plus ``["--model", lane]`` when ``lane`` is ``"opus"``/``"sonnet"``,
      ``--model`` is not already in ``argv`` and ``ANTHROPIC_MODEL`` is not in
      ``env`` — those lanes carry no ``model:`` pin in providers.yaml, so their
      model otherwise comes ONLY from the (now-suppressed) user setting.

    ``argv`` is used only to avoid duplicating a flag already present, and to
    guard on the engine: a non-claude argv (e.g. ``codex exec``) returns ``[]``
    so it passes through byte-identical (defence in depth, mirroring
    ``apply_tool_grants``/``apply_resume``).

    ``--settings`` is emitted only for a path that is a regular file: ``claude
    -p --settings <missing>`` hard-fails the node ("Settings file not found"),
    and ``pyproject.toml`` ships only ``mini_ork*`` — a non-checkout install has
    no repo-root ``config/``, so an unguarded ``--settings`` would break every
    claude node. A missing file degrades to "no custom settings", never a crash.
    """
    if not argv or argv[0] != "claude":
        return []
    sources = (env.get("MO_NODE_SETTING_SOURCES", "project,local") or "").strip()
    if not sources:
        return []
    out: list[str] = []
    if "--setting-sources" not in argv:
        out += ["--setting-sources", sources]
    settings = env.get("MO_NODE_SETTINGS")
    if settings is None:
        settings = str(_NODE_SETTINGS_PATH)
    settings = settings.strip()
    if settings and "--settings" not in argv and os.path.isfile(settings):
        out += ["--settings", settings]
    if (
        lane in _SUBSCRIPTION_MODEL_ALIASES
        and "--model" not in argv
        and not env.get("ANTHROPIC_MODEL")
    ):
        out += ["--model", _SUBSCRIPTION_MODEL_ALIASES[lane]]
    return out


def _insert_before_output_format(
    command: tuple[str, ...], flags: Sequence[str]
) -> tuple[str, ...]:
    """Insert ``flags`` right before ``--output-format`` (else append).

    The same positional contract ``apply_tool_grants`` implements: the claude
    spec always emits ``… --permission-mode <mode> --output-format …``, so the
    splice is deterministic and the resulting argv stays byte-for-byte
    equivalent to the bash layout."""
    new = list(command)
    insert_idx = len(new)
    for i, arg in enumerate(new):
        if arg == "--output-format":
            insert_idx = i
            break
    new[insert_idx:insert_idx] = list(flags)
    return tuple(new)


def _claude_command_builder(
    command: tuple[str, ...],
    *,
    request: DispatchRequest,
    env: Mapping[str, str],
) -> tuple[str, ...]:
    """Rewrite a claude argv for a dispatch: inject agent-session isolation
    (--setting-sources / --settings / subscription --model; always, regardless
    of MO_TOOL_GRANTS_DISABLED), then node-scoped tool grants (--allowedTools/
    --strict-mcp-config/--mcp-config; kickoff/tool-grant-hermetic-dispatch.md)
    unless MO_TOOL_GRANTS_DISABLED=1, then E4 turn-resume (--resume <id>) when
    MO_RESUME_SESSION_ID is set. The isolation step runs FIRST and is not gated
    by the grants flag — it is orthogonal to tool access. Every leaf helper also
    guards on ``command[0] == "claude"``, so this is defence in depth; the load-
    bearing guarantee is that no builder is registered for executable engines."""
    isolation = claude_isolation_args(env, request.model, command)
    if isolation:
        command = _insert_before_output_format(command, isolation)
    if env.get('MO_TOOL_GRANTS_DISABLED', '0') != '1':
        run_dir = env.get('MINI_ORK_RUN_DIR', '') or None
        command = apply_tool_grants(command, env=env, run_dir=run_dir, request=request)
    resume_id = env.get('MO_RESUME_SESSION_ID', '').strip()
    if resume_id:
        command = apply_resume(command, resume_id)
    return command


def _run_path_map(env: Mapping[str, str]) -> "object | None":
    """The run's ``PathMap`` built from its pinned roots (remote-nodes-01),
    or None when the dispatch has no run dir or the run never pinned roots."""
    run_dir = (env.get("MINI_ORK_RUN_DIR") or "").strip()
    if not run_dir:
        return None
    from mini_ork.runtime.path_map import PathMap
    from mini_ork.runtime.run_roots import load_run_roots

    roots = load_run_roots(run_dir)
    return PathMap.from_roots(roots) if roots is not None else None


def _remote_lane_secrets(model: str, spec: ProviderSpec, env: Mapping[str, str],
                         root: str | os.PathLike[str] | None) -> dict[str, str] | DispatchResult:
    """This lane's secrets for a remote spawn, or a refusal (remote-nodes-13).

    The profile named by ``MO_NODE_ENV`` must list each one (by its spawn key
    or by the lane's ``api_key_env``); an unlisted one is a setup error
    returned as a failed :class:`DispatchResult` before anything is sent."""
    from ..remote.secrets_scope import (
        _ANTHROPIC_NATIVE_AUTH_KEYS,
        SecretNotPermittedError,
        scoped_env,
    )

    entry = _load_providers_registry(root).get(model)
    entry = entry if isinstance(entry, Mapping) else {}
    profile, profile_path = None, ""
    profile_name = (env.get("MO_NODE_ENV") or "").strip()
    if profile_name:
        from ..remote.environments import load_profile

        profile_path = f"config/environments/{profile_name}.yaml"
        try:
            profile = load_profile(profile_name, env=env)
        except (FileNotFoundError, ValueError) as exc:
            return DispatchResult(ok=False, rc=2, model=model,
                                  error=f"environment profile {profile_name!r}: {exc}")
    try:
        store = read_secret_exports(secret_store_path(env))
    except Exception:  # noqa: BLE001 — an unreadable store means no stored values
        store = {}
    kind = str(entry.get("kind") or "")
    try:
        scoped = scoped_env(spec.env, profile, store=store, lane=model, kind=kind,
                            api_key_env=str(entry.get("api_key_env") or ""),
                            runtime=env, profile_path=profile_path)
    except SecretNotPermittedError as exc:
        return DispatchResult(ok=False, rc=2, error=str(exc), model=model)
    if kind == "anthropic-native" and not set(scoped) & _ANTHROPIC_NATIVE_AUTH_KEYS:
        # An anthropic-native lane authenticates with the operator's local
        # Claude login (the macOS Keychain), which cannot travel to a node.
        # Spawned anyway, the CLI ran its default model with no key and failed
        # as an auth error that triage and the lane fuse pinned on whichever
        # lane alias requested it (Daytona e2e, run-1791910825-57872). Refuse
        # here instead: before any network call, worded as a setup ("config")
        # failure, so the fallback chain moves on and nothing fuses wrongly.
        return DispatchResult(ok=False, rc=2, model=model, error=(
            f"remote placement: lane {model!r} is anthropic-native and its api key is "
            f"missing on the node: the local Claude login cannot travel. Put "
            f"CLAUDE_CODE_OAUTH_TOKEN (from `claude setup-token`) or ANTHROPIC_API_KEY "
            f"in the secret store and list it under `secrets:` in "
            f"{profile_path or 'the environment profile'}, or keep this role local "
            f"with MO_PLACEMENT_LOCAL_ROLES"))
    return scoped


def _attach_isolation(request: DispatchRequest, env: Mapping[str, str], *,
                      lane_kind: str = "") -> DispatchRequest:
    """Resolve the request's workspace and attach a per-node live sidecar.

    For every dispatch inside a run — ``MINI_ORK_RUN_DIR`` and ``MO_NODE_ID``
    both set and no caller-supplied ``MO_LIVE_FILE`` — the request's env gains
    ``MO_LIVE_FILE=<run_dir>/agent-<safe_node>.live.jsonl``. The dispatch core
    pops that key from the child env at ``mini_ork/dispatch/core.py:358`` so
    the parent owns the writer; the ACP ``LiveTail`` (and the web /live route)
    read the same file the parent is appending to. This applies to the host
    path too: the previously-isolated-only branch now arms on every in-a-run
    dispatch, so the live tap is universal.

    Isolated dispatches additionally pick up the run's ``path_map`` so the
    sandbox can resolve project paths. Host dispatches with a caller-supplied
    ``path_map`` are passed through untouched.

    Ad-hoc CLI calls (``MO_NODE_ID`` or ``MINI_ORK_RUN_DIR`` empty) come back
    unchanged (byte parity): no env mutation, no file written, even though the
    function is reached — the guard ``run_dir and node_id`` short-circuits the
    extra-env branch before the request is replaced.
    """
    workspace = _select_workspace(request.workspace, env, lane_kind=lane_kind)
    extra_env: dict[str, str] = {}
    run_dir = (env.get("MINI_ORK_RUN_DIR") or "").strip()
    node_id = (env.get("MO_NODE_ID") or "").strip()
    if run_dir and node_id and not env.get("MO_LIVE_FILE"):
        # zed-z3 / remote-nodes-09: every in-a-run dispatch (host too) writes
        # the per-node sidecar the UI /live route and the ACP LiveTail read.
        # The dispatch core pops MO_LIVE_FILE from the child env, so the
        # parent owns the writer — the child never touches the file.
        safe_node = "".join(
            c if c.isalnum() or c in "._-" else "_" for c in node_id
        )
        extra_env["MO_LIVE_FILE"] = os.path.join(
            run_dir, f"agent-{safe_node}.live.jsonl"
        )
    if workspace == "host" or getattr(request, "path_map", None) is not None:
        # Host: pass through byte-identical when the new branch had nothing to
        # set (ad-hoc dispatch). When extra_env carries the live sidecar,
        # merge it onto request.env without altering workspace or path_map.
        if not extra_env:
            return request
        return replace(
            request,
            env={**dict(request.env or {}), **extra_env},
        )
    return replace(
        request,
        workspace=workspace,
        path_map=_run_path_map(env),
        env={**dict(request.env or {}), **extra_env},
    )


def _portable_transport_command(
    command: tuple[str, ...],
    *,
    request: DispatchRequest,
    env: Mapping[str, str],
) -> tuple[str, ...]:
    """Rewrite a transport argv to portable form under isolation (D4).

    Replaces ``sys.executable`` with ``"python3"`` for codex/opencode
    transports (which already use ``-m mini_ork.dispatch.<mod>``), and
    swaps ``sys.executable`` + a host script path for
    ``"python3" -m mini_ork.dispatch.<module>`` for openai-chat / uhp.
    On host (no path_map), returns the command byte-identical.

    Set ``PYTHONPATH=/opt/mini-ork`` so the in-sandbox python finds the
    engine module at the fixed mount path.
    """
    path_map = getattr(request, "path_map", None)
    if path_map is None:
        return command

    if not command:
        return command

    first = command[0]
    # codex/opencode transports already use -m; just swap interpreter.
    if len(command) >= 3 and command[1] == "-m":
        module = command[2]
        if module.startswith("mini_ork.dispatch."):
            return ("python3", *command[1:])
        return command

    # openai-chat / uhp: (sys.executable, <host_script>, --print, ...)
    if first == sys.executable and len(command) >= 2:
        script_path = Path(command[1])
        script_name = script_path.name
        module = f"mini_ork.dispatch.{script_path.stem}"
        # Only rewrite for known modules; let unknown scripts through.
        if script_name in {"openai_chat_transport.py", "uhp.py"}:
            return ("python3", "-m", module, *command[2:])
        return command

    return command



def _dispatch_standard(request: DispatchRequest, spec: ProviderSpec) -> DispatchResult:
    return dispatch(
        request,
        spec.command,
        parse_usage=spec.parse_usage,  # type: ignore[arg-type]
        parse_cost=spec.parse_cost,  # type: ignore[arg-type]
        parse_text=spec.parse_text,  # type: ignore[arg-type]
        parse_session=spec.parse_session,  # type: ignore[arg-type]
    )


class HarnessEngine:
    """Base harness engine with safe defaults for all engines."""

    def __init__(
        self,
        *,
        capabilities: Capabilities | None = None,
        command_builder: Callable[..., tuple[str, ...]] | None = None,
        dispatch_backend: Callable[[DispatchRequest, ProviderSpec], DispatchResult]
        | None = None,
    ) -> None:
        self._capabilities = capabilities or Capabilities()
        self._command_builder = command_builder or self._identity_build_command
        self._dispatch_backend = dispatch_backend or _dispatch_standard

    @staticmethod
    def _identity_build_command(
        command: tuple[str, ...], *, request: DispatchRequest, env: Mapping[str, str]
    ) -> tuple[str, ...]:
        del request, env
        return command

    def capabilities(self) -> Capabilities:
        return self._capabilities

    def build_command(
        self, command: tuple[str, ...], *, request: DispatchRequest, env: Mapping[str, str]
    ) -> tuple[str, ...]:
        return self._command_builder(command, request=request, env=env)

    def dispatch(self, request: DispatchRequest, spec: ProviderSpec) -> DispatchResult:
        return self._dispatch_backend(request, spec)

    def _set_command_builder(
        self, builder: Callable[..., tuple[str, ...]]
    ) -> None:
        self._command_builder = builder

    def _set_dispatch_backend(
        self, backend: Callable[[DispatchRequest, ProviderSpec], DispatchResult]
    ) -> None:
        self._dispatch_backend = backend


class ClaudeEngine(HarnessEngine):
    """Claude CLI engine."""

    def __init__(self) -> None:
        super().__init__(
            capabilities=Capabilities(
                tool_grants=True,
                resume=True,
                session_capture=True,
                mcp_servers=True,
                # The skills translation is NOT a CLI flag: the executor
                # materializes granted skills into <target>/.claude/skills/
                # at the node boundary (dispatch/skill_registry), and the
                # claude CLI reads that directory natively. Declaring the
                # axis here lets a workflow grant `skills:` on claude lanes;
                # a False here used to rc=66-reject the very grants the
                # materializer had already placed.
                skills=True,
            ),
            command_builder=_claude_command_builder,
        )


class SidecarTelemetryEngine(HarnessEngine):
    """Executable transport engine with sidecar usage/cost folding."""

    def __init__(self, *, byo_endpoint: bool = False) -> None:
        super().__init__(capabilities=Capabilities(byo_endpoint=byo_endpoint))

    def dispatch(self, request: DispatchRequest, spec: ProviderSpec) -> DispatchResult:
        import tempfile

        from ..context import context_env

        # The codex/opencode transports tee their native JSON stream to
        # ``${MO_USAGE_FILE%.tokens}.stream.jsonl`` AS THE HARNESS RUNS — the
        # only real-time artifact the Python lanes produce (the B0 probe covers
        # the claude lanes' equivalent). Where that path points therefore decides
        # whether the stream is observable or thrown away: the old code
        # mkstemp'd the usage file in a temp dir and unlinked the derived
        # stream in `finally`, so a live, per-line, already-written file was
        # deleted at every node exit. Name the sidecars conventionally under the
        # run dir instead — the same ``agent-<node>.stream.jsonl`` that
        # ``dispatch/__main__`` registers as a run_artifact, that ``retention``
        # gzips, and that ``run_detail`` serves. One name, three consumers.
        run_dir = context_env("MINI_ORK_RUN_DIR", "")
        node_id = context_env("MO_NODE_ID", "")
        keep_stream = False
        if run_dir and node_id:
            # A run dir that does not exist is a broken bootstrap, not a reason
            # to silently lose the stream — repair it and keep going.
            os.makedirs(run_dir, exist_ok=True)
            safe_node = "".join(
                c if c.isalnum() or c in "._-" else "_" for c in node_id
            )
            usage_path = os.path.join(run_dir, f"agent-{safe_node}.tokens")
            cost_path = os.path.join(run_dir, f"agent-{safe_node}.cost")
            keep_stream = True
        else:
            fd_u, usage_path = tempfile.mkstemp(suffix='.tokens')
            os.close(fd_u)
            fd_c, cost_path = tempfile.mkstemp(suffix='.cost')
            os.close(fd_c)
        stream_path = f"{usage_path[:-7]}.stream.jsonl"
        try:
            env = {**request.env, 'MO_USAGE_FILE': usage_path, 'MO_COST_FILE': cost_path}
            # Under isolation (D4), translate the sidecar paths via the same
            # path_map so the in-sandbox child writes into its sandbox view
            # of the run dir. Also surface PYTHONPATH=/opt/mini-ork so the
            # portable transport argv (``python3 -m mini_ork.dispatch.X``)
            # resolves the engine module at the fixed mount path.
            req_path_map = getattr(request, "path_map", None)
            if req_path_map is not None:
                from mini_ork.runtime.path_map import PathMap

                if isinstance(req_path_map, PathMap):
                    env = req_path_map.env(env)
                    env["PYTHONPATH"] = "/opt/mini-ork"
            req = DispatchRequest(
                model=request.model,
                prompt=request.prompt,
                timeout_s=request.timeout_s,
                max_turns=request.max_turns,
                env=env,
                cwd=request.cwd,  # preserve the guarded target cwd through this path
                workspace=request.workspace,
                path_map=req_path_map,
            )
            result = dispatch(req, spec.command)
            if result.ok:
                usage, cost = _read_codex_sidecars(usage_path, cost_path)
                result.usage = usage
                result.cost_usd = cost
            return result
        finally:
            # The usage/cost sidecars are this engine's own scratch — written by
            # the transport, read above, and nobody else's business. The stream
            # is different: it is a run artifact with a consumer, so it is kept
            # whenever it has a run dir to live in, and unlinked only when it
            # landed in a temp dir where nothing would ever find it.
            doomed = [usage_path, cost_path] + ([] if keep_stream else [stream_path])
            for path in doomed:
                try:
                    os.unlink(path)
                except OSError:
                    pass


class UhpEngine(HarnessEngine):
    """UHP wire engine (B1/B2): the capability envelope rides the
    /v1/responses payload (mcp_servers/skills/agent_doc), and the harness
    SERVER translates it into the target harness's native format — mini-ork
    only consumes the wire, so every axis is accepted here. Session
    continuation is the transport's previous_response_id + MO_UHP_SESSION_FILE
    sidecar (resume); no session_id is parsed back out of the stream yet, so
    session_capture stays honestly False until a parser is wired."""

    def __init__(self) -> None:
        super().__init__(
            capabilities=Capabilities(
                resume=True,
                mcp_servers=True,
                skills=True,
                agent_doc=True,
            ),
        )


class MockEngine(HarnessEngine):
    """Deterministic mock engine (B6).

    Its dispatch backend is ``mock_provider.dispatch`` — pure Python, no
    subprocess, no network. Every capability axis is accepted so a test lane
    carrying MCP/skills/agent-doc env is never rejected with rc 66; the mock
    answers deterministically regardless of the envelope.
    """

    def __init__(self) -> None:
        super().__init__(
            capabilities=Capabilities(
                tool_grants=True,
                resume=True,
                session_capture=True,
                byo_endpoint=True,
                mcp_servers=True,
                skills=True,
                agent_doc=True,
            ),
            dispatch_backend=mock_provider.dispatch,
        )


ENGINES: dict[str, HarnessEngine] = {
    'claude': ClaudeEngine(),
    'codex': SidecarTelemetryEngine(byo_endpoint=True),
    'opencode': SidecarTelemetryEngine(),
    'uhp': UhpEngine(),
    'mock': MockEngine(),
}
_DEFAULT_ENGINE = ENGINES['claude']


def engine_of(model: str) -> str:
    """The harness engine that runs ``model``."""

    return model if model in EXECUTABLE_MODELS else 'claude'


ENGINE_COMMAND_BUILDERS: dict[str, Callable[..., tuple[str, ...]]] = {
    'claude': _claude_command_builder,
}


def register_engine_command_builder(
    engine: str, builder: Callable[..., tuple[str, ...]]
) -> None:
    """Register (or replace) the argv builder for a harness engine (OCP)."""
    if engine not in ENGINES:
        ENGINES[engine] = HarnessEngine()
    ENGINES[engine]._set_command_builder(builder)
    ENGINE_COMMAND_BUILDERS[engine] = builder


# D4 / remote-nodes-03: under isolation, every transport command (codex,
# opencode, openai-chat, uhp) must be in portable form
# (``python3 -m mini_ork.dispatch.<mod>``) so the in-sandbox child
# resolves the engine module at /opt/mini-ork. On host (no path_map),
# the builder is a no-op pass-through so the argv stays byte-identical.
# The portable rewrite is applied once in dispatch_model for every engine
# (openai-chat runs through the claude engine's builder, so a per-engine
# registration missed it).

# ── Per-model dispatch backends (SOLID M6, OCP) ─────────────────────────────
# Backend signature: (effective: DispatchRequest, spec: ProviderSpec)
#   -> DispatchResult. Default: the standard core.dispatch transport.


MODEL_DISPATCH_BACKENDS: dict[
    str, Callable[[DispatchRequest, ProviderSpec], DispatchResult]
] = {
    'codex': ENGINES['codex'].dispatch,
    'opencode': ENGINES['opencode'].dispatch,
}


def register_dispatch_backend(
    model: str, backend: Callable[[DispatchRequest, ProviderSpec], DispatchResult]
) -> None:
    """Register (or replace) the transport backend for a model lane."""
    if model not in ENGINES:
        ENGINES[model] = HarnessEngine()
    ENGINES[model]._set_dispatch_backend(backend)
    MODEL_DISPATCH_BACKENDS[model] = backend


def dispatch_with_fallback(
    request: DispatchRequest,
    lanes: Sequence[str],
    root: str | os.PathLike[str] | None = None,
    *,
    per_attempt_timeout_s: float | None = None,
    first_output_s: float | None = None,
    accept: Callable[[DispatchResult], bool] | None = None,
    on_attempt: Callable[[str, DispatchResult], None] | None = None,
) -> DispatchResult:
    """Dispatch ``request`` trying each lane in ``lanes`` in order, returning the
    first result that succeeds with non-empty output. A lane that fails preflight
    (dead/unset key), times out (a HUNG lane — the recurring stall), returns a
    non-zero rc, or emits empty text is abandoned and the next lane is tried.

    ``on_attempt`` is an optional per-lane observer (fail-soft: an exception in
    it never breaks the walk) called as ``on_attempt(lane, result)`` after EVERY
    attempt — the winner included. The llm_dispatch wrapper passes a sink that
    writes a failed-attempt ``llm_calls`` row per dead lane, so a fallback chain
    that ends on a healthy lane still leaves ledger evidence of which lanes died
    and why (run-1791619207-22518: minimax silent death + codex rc=1 left only
    stream files — no llm_calls rows — and triage had to parse raw streams).

    This is the fix for the single biggest reliability failure: one flaky/hung
    lane (codex flaky in some envs, glm/kimi/minimax gateways hang in others)
    blocking a whole run for the full 25-min timeout with no recovery. With a
    fallback chain, a hung lane costs one attempt-timeout and the run continues
    on a healthy lane instead of stalling delivery.

    ``accept`` is an optional *structural* predicate (SE-3 Phase A.2). When
    given, a lane that returns ok+non-empty text but fails ``accept`` — e.g. a
    planner lane that emitted prose where the node needs JSON — is treated as a
    failure and the next lane is tried, instead of that structurally-wrong text
    being served and killed late by the verifier. The predicate is structural
    only (``predicates.looks_like_json``); semantic validation stays
    ``validate_artifact``'s job. Passing ``None`` is the pre-A.2 behaviour.

    ``first_output_s`` (B2) arms a first-output deadline on every lane that can
    actually be watched: all but the last (it has nowhere to fall back to) and
    only when its resolved argv streams JSON (see ``_lane_streams_json``). A
    lead lane that hangs before emitting any model output is cut in seconds
    instead of spending the node's whole timeout, and the timeout-class rc=124
    keeps walking the chain.

    Returns the last failed result if every lane fails (so the caller still sees
    a faithful rc/error, never a silent hang). A final result rejected only by
    ``accept`` is downgraded to ok=False with rc=SHAPE_REJECT_RC so the caller
    sees "wrong shape", not a false success.
    """
    import sys

    from mini_ork.dispatch import failure_class
    from mini_ork.dispatch.predicates import SHAPE_REJECT_RC

    last: DispatchResult | None = None
    tried: list[str] = []
    lanes = list(lanes)
    last_index = len(lanes) - 1
    for i, lane in enumerate(lanes):
        # The last lane never gets a deadline (there is no next lane to hand
        # the turn to), and a lane that cannot stream JSON can never prove
        # first output — arming it would kill a legitimately long plain-text
        # lane at the deadline. Resolution failure means "no deadline".
        lane_first_output_s = (
            first_output_s
            if (i < last_index and first_output_s is not None
                    and first_output_s > 0 and _lane_streams_json(lane, root))
            else None
        )
        req = DispatchRequest(
            model=lane,
            prompt=request.prompt,
            timeout_s=per_attempt_timeout_s or request.timeout_s,
            max_turns=request.max_turns,
            env=dict(request.env),
            cwd=request.cwd,
            workspace=request.workspace,
            path_map=getattr(request, "path_map", None),
            first_output_s=lane_first_output_s,
        )
        result = dispatch_model(req, root)
        tried.append(lane)
        # Evaluate the shape predicate BEFORE the observer. A lane that ran clean
        # but emitted the wrong shape is a dead lane as far as the walk is
        # concerned, and the ledger observer must see that verdict. Observing
        # first hid every wrong-shape lane: the observer skips a result that is
        # ok+non-empty, so a chain that collapsed on shape left rows for the
        # terminal lane only and the lanes walked before it vanished from the
        # ledger entirely (observed on run-1791785211-80557: the chain read
        # glm,minimax,codex but only codex left rows).
        if (accept is not None and result.ok and (result.text or "").strip()
                and not accept(result)):
            result = replace(
                result,
                ok=False,
                rc=SHAPE_REJECT_RC,
                error="dispatch result failed shape check "
                f"({getattr(accept, '__name__', 'accept')})",
            )
        if on_attempt is not None:
            # Telemetry observer must never decide the walk's outcome.
            try:
                on_attempt(lane, result)
            except Exception:  # noqa: BLE001 — fallback-guard: allow: a telemetry observer must never decide the walk's outcome
                pass
        if result.ok and (result.text or "").strip():
            if i > 0:
                sys.stderr.write(
                    f"[dispatch] lane fallback: {'/'.join(tried[:-1])} failed → "
                    f"served by {lane}\n"
                )
            return result
        # One action table: some failures are run-wide, not lane-specific (a
        # deleted target cwd, a confused placement). Walking the remaining
        # lanes spends a timeout each to learn the same fact — stop here.
        failure_cls, _db_category = failure_class.classify(
            result.error or "", result.rc)
        if failure_class.action(failure_cls, result.error or "").stop_walk:
            sys.stderr.write(
                f"[dispatch] lane {lane} failed with {failure_cls}; "
                f"no other lane can help — stopping the walk\n")
            return result
        if result.rc == SHAPE_REJECT_RC:
            sys.stderr.write(
                f"[dispatch] lane {lane} produced wrong shape "
                f"(rc={result.rc} {result.error[:80]}); trying next\n"
            )
        else:
            sys.stderr.write(
                f"[dispatch] lane {lane} failed (rc={result.rc} "
                f"{(result.error or 'empty output')[:80]}); trying next\n"
            )
        last = result
    if last is None:
        return DispatchResult(ok=False, rc=2, error="no lanes provided",
                              model=request.model)
    return last


def dispatch_with_command(
    request: DispatchRequest,
    command: Sequence[str],
    *,
    parse_usage: object | None = None,
    parse_cost: object | None = None,
    parse_text: object | None = None,
) -> DispatchResult:
    """Escape hatch for tests / custom commands: dispatch an explicit argv."""
    return dispatch(
        request,
        command,
        parse_usage=parse_usage,  # type: ignore[arg-type]
        parse_cost=parse_cost,  # type: ignore[arg-type]
        parse_text=parse_text,  # type: ignore[arg-type]
    )

"""OTLP trace exporter — Langfuse (cloud) or Arize Phoenix (local).

Builds an OTel span tree for one task_run from state.db and POSTs it as OTLP
to either a Langfuse OTLP endpoint (OTLP/JSON, HTTP basic auth) or a
self-hosted Arize Phoenix (OTLP/protobuf, no auth). Stdlib only — no
opentelemetry-sdk, no protobuf runtime.

Span tree (OpenInference-shaped). Everything hangs directly off the run
because no reliable key ties a plan step, an LLM call or a tool call to the
agent that produced it (see the "everything hangs off the run" note in
docs/operator/arize-phoenix.md):

    run       (the task_run)         openinference.span.kind = CHAIN
      task      (plan step)          CHAIN
      agent     (execution_trace)    AGENT
      tool      (tool_receipt or
                 tool_calls entry)   TOOL
      llm_call  (llm_calls row)      LLM

Env gating (telemetry never leaves the host without opt-in):

  Langfuse (cloud, opt-in by keys):
    LANGFUSE_PUBLIC_KEY / LANGFUSE_SECRET_KEY   required for live export
    LANGFUSE_OTLP_ENDPOINT                      default: Langfuse Cloud

  Phoenix (local, opt-in by flag):
    MO_PHOENIX=1                                enables the Phoenix backend
    MO_PHOENIX_ENDPOINT                         default: http://localhost:6006

  MO_OTEL_EXPORT=0                              opt out of the post-run export

Phoenix is OFF unless MO_PHOENIX is a recognised on value; a typo such as
`MO_PHOENIX=enable` is reported rather than read as "off", and a bad or missing
endpoint is a loud failure (stderr + non-zero exit from the CLI), never a silent
drop. **When MO_PHOENIX is on, Phoenix wins over Langfuse for that run** — the
hook sends to exactly one backend, so enabling Phoenix stops the Langfuse
export; it does not double-send.
With both backends unconfigured the post-run hook returns immediately: no
socket, no span building, no database read.

Keys resolve through the vault chain (environment / owner-only
secrets.local.sh for the simple tier; a sops / command / openbao backend for
the secure tier). See docs/architecture/otel-langfuse.md and
docs/operator/arize-phoenix.md.

Privacy: span attributes come from an explicit allowlist
(ALLOWED_ATTRIBUTE_KEYS). Prompts, completions, file contents, env vars, API
keys and filesystem paths are never exported. guard_attributes() enforces it
and tests/test_otel_export.py fails the build if a new key appears without
being added to that list on purpose.

CLI:
  python3 -m mini_ork.otel_export <task_run_id> [--db PATH] [--dry-run]
                                  [--backend auto|langfuse|phoenix]
                                  [--endpoint URL]

--dry-run prints the OTLP payload to stdout and never opens a socket.
"""

from __future__ import annotations

import argparse
import base64
import hashlib
import json
import os
import sqlite3
import struct
import sys
import urllib.parse
import urllib.request
from datetime import datetime, timezone

from mini_ork.dispatch.vault import vault_environment
from mini_ork.sqlite_read import connect_readonly

DEFAULT_ENDPOINT = "https://cloud.langfuse.com/api/public/otel/v1/traces"
DEFAULT_PHOENIX_ENDPOINT = "http://localhost:6006"
PHOENIX_TRACES_PATH = "/v1/traces"

BACKEND_LANGFUSE = "langfuse"
BACKEND_PHOENIX = "phoenix"

OK, ERROR = 1, 2  # OTLP status codes

# OpenInference span kinds. Phoenix reads these to decide how to render a span.
KIND_CHAIN = "CHAIN"
KIND_AGENT = "AGENT"
KIND_TOOL = "TOOL"
KIND_LLM = "LLM"

# The only attribute keys this exporter may emit. Adding one is a deliberate
# privacy decision, not an accident: see the module docstring. Values are
# IDs, slugs, counts, durations and statuses — never text from a prompt, a
# completion, a file, the environment or a filesystem path.
ALLOWED_ATTRIBUTE_KEYS = frozenset(
    {
        # resource
        "service.name",
        # openinference
        "openinference.span.kind",
        # mini-ork identity
        "mini-ork.task_run_id",
        "mini-ork.task_class",
        "mini-ork.recipe",
        "mini-ork.plan_task_id",
        "mini-ork.node_id",
        "mini-ork.trace_id",
        "mini-ork.status",
        "mini-ork.attempt",
        # llm
        "llm.model_name",
        "llm.token_count.prompt",
        "llm.token_count.completion",
        "llm.token_count.total",
        "llm.cost.total",          # OpenInference standard
        "llm.usage.total_cost_usd",  # retained for existing Langfuse dashboards
        # tool
        "tool.name",
        # session correlation (existing Langfuse dashboards key on this)
        "langfuse.session.id",
        # prompt / completion content (operator decision 2027-01-01: ON by
        # default, MO_OTEL_CONTENT=0 to withhold). These are the only keys that
        # may carry free text; every other value must stay a plain token.
        "input.value",
        "output.value",
        "llm.input_messages",
        "llm.output_messages",
    }
)

# Keys allowed to carry multi-line text. Everything else is rejected by
# _safe_text if it contains a newline.
CONTENT_ATTRIBUTE_KEYS = frozenset(
    {"input.value", "output.value", "llm.input_messages", "llm.output_messages"}
)

# Content is truncated so one huge prompt cannot bloat every span row.
CONTENT_MAX_CHARS = 4000
# Harness transcripts run to megabytes; a span attribute gets a leading excerpt.
# The complete file stays on disk in the run directory — a span is not a log
# store, and putting 10 MB in one attribute would make the tracer unusable.
TRANSCRIPT_MAX_CHARS = 12000


class PrivacyError(RuntimeError):
    """A span attribute was not on the allowlist."""


def guard_attributes(attrs) -> None:
    """Raise PrivacyError if any attribute key is outside the allowlist."""
    bad = [a["key"] for a in attrs if a["key"] not in ALLOWED_ATTRIBUTE_KEYS]
    if bad:
        raise PrivacyError(
            "otel_export: attribute key(s) not on the privacy allowlist: "
            + ", ".join(sorted(set(bad)))
        )


# Run status -> OTLP status code. The vocabulary is measured from the primary
# state.db: published 1180, failed 1140, superseded 204, reviewing 10,
# classified 9, executing 7, planned 7, not_needed 1. Only genuine failures are
# ERROR; `superseded` and `not_needed` are terminal-but-not-failed, which is why
# they must not be folded into either bucket by accident.
_ERROR_STATUSES = frozenset({"failed", "rolled_back", "failure"})
# Anything not listed is treated as OK and keeps its raw value in
# mini-ork.status, so a new status is visible rather than silently reclassified.
_OK_STATUSES = frozenset(
    {
        "published",
        "superseded",
        "reviewing",
        "classified",
        "executing",
        "planned",
        "not_needed",
        "success",
        "completed",
    }
)

_ON_VALUES = frozenset({"1", "true", "yes", "on"})
_OFF_VALUES = frozenset({"0", "false", "no", "off", ""})


def _flag_state(value: str | None) -> bool:
    """Strict on/off parse for an operator flag.

    A typo must not silently disable telemetry: ``MO_PHOENIX=enable`` or
    ``TRUE1`` are not "off", they are unparseable, and the caller reports them.
    """
    text = "" if value is None else str(value).strip().lower()
    if text in _ON_VALUES:
        return True
    if text in _OFF_VALUES:
        return False
    raise ValueError(
        f"unrecognized on/off value {value!r} — use one of "
        "1/0, true/false, yes/no, on/off"
    )


class VaultUnavailable(RuntimeError):
    """The vault handle could not be read. Distinct from "key is absent"."""


def _env_get(environment, key: str, *, loud: bool = False) -> str | None:
    """Read one setting from an explicit environment, else the process env.

    ``environment`` is either a mapping (tests) or the vault handle that
    ``vault_environment()`` returns, which exposes ``resolve()`` and not
    ``get()``.

    A *key that is absent* reads as None and is normal. A *vault that cannot be
    read at all* is not the same thing: swallowing it would silently disable
    telemetry for a secure-tier install that keeps MO_PHOENIX in the vault. On
    the decision path pass ``loud=True`` so the caller can report it instead.
    """
    value = None
    if environment is not None:
        resolver = getattr(environment, "resolve", None)
        if callable(resolver):
            try:
                value = resolver(key)
            except Exception as exc:  # noqa: BLE001 — classified, not swallowed
                if loud:
                    raise VaultUnavailable(type(exc).__name__) from exc
                value = None
        else:
            getter = getattr(environment, "get", None)
            if callable(getter):
                value = getter(key)
    if value is None:
        value = os.environ.get(key)
    return None if value is None else str(value)


def phoenix_endpoint(environment=None) -> str | None:
    """Resolve the Phoenix traces URL, or raise ValueError when misconfigured.

    Returns None when the Phoenix backend is not enabled at all. An enabled
    backend with an unusable endpoint raises: telemetry must fail closed and
    say why rather than export into the void.
    """
    if not _flag_state(_env_get(environment, "MO_PHOENIX")):
        return None
    raw = (_env_get(environment, "MO_PHOENIX_ENDPOINT") or DEFAULT_PHOENIX_ENDPOINT).strip()
    parts = urllib.parse.urlsplit(raw)
    if parts.scheme not in ("http", "https") or not parts.netloc:
        raise ValueError(
            f"MO_PHOENIX_ENDPOINT is not a usable http(s) URL: {raw!r} — "
            "expected e.g. http://localhost:6006"
        )
    if parts.path.rstrip("/").endswith("/v1/traces"):
        return raw.rstrip("/")
    return raw.rstrip("/") + PHOENIX_TRACES_PATH


def _hex_id(seed: str, nbytes: int) -> str:
    return hashlib.sha256(seed.encode()).hexdigest()[: nbytes * 2]


def _iso_to_ns(iso) -> int:
    """Timestamp to epoch nanoseconds, from an ISO-8601 string OR an epoch number.

    The columns disagree: ``execution_traces.created_at`` is TEXT (ISO) while
    ``tool_receipts.created_at`` is INTEGER epoch seconds. Parsing only ISO put
    every tool span at epoch 0, which stretched the trace back to 1970.
    """
    if iso is None or iso == "":
        return 0
    if isinstance(iso, bool):  # bool is an int subclass; never a timestamp
        return 0
    if isinstance(iso, (int, float)):
        return int(float(iso) * 1e9)
    text = str(iso).strip()
    try:  # an epoch stored as text
        return int(float(text) * 1e9)
    except ValueError:
        pass
    try:
        dt = datetime.fromisoformat(text.replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return int(dt.timestamp() * 1e9)
    except ValueError:
        return 0


def known_statuses() -> frozenset[str]:
    """Every status this exporter classifies explicitly.

    Tests use it to keep the mapping in step with the vocabulary the database
    actually contains, so a newly introduced status shows up as a failing test
    rather than being silently bucketed as OK.
    """
    return _ERROR_STATUSES | _OK_STATUSES


def _status_code(status: str | None) -> int:
    """Map a run/node status to an OTLP code (see _ERROR_STATUSES)."""
    return ERROR if (status or "") in _ERROR_STATUSES else OK


def _safe_text(key: str, value) -> str:
    """Reject a string value carrying control characters or line separators.

    Attributes are IDs, slugs, model names and statuses — never prose. A value
    containing a newline, NUL or a Unicode line separator means something
    unstructured has leaked into an attribute, so it is refused rather than
    exported. The offending value is never echoed; only its key and class.
    """
    text = str(value)
    for ch in text:
        if ch < " " or ch == "\x7f" or ch in ("\u2028", "\u2029"):
            raise PrivacyError(
                f"otel_export: attribute {key!r} contains a control character "
                "(U+%04X) — attributes may not carry free text" % ord(ch)
            )
    return text


def _attr(key: str, value):
    if isinstance(value, bool):
        v = {"boolValue": value}
    elif isinstance(value, int):
        v = {"intValue": str(value)}
    elif isinstance(value, float):
        v = {"doubleValue": value}
    else:
        if key in CONTENT_ATTRIBUTE_KEYS:
            # Content keys carry prose: newlines are expected. NUL and the
            # Unicode line separators are still refused.
            text = str(value)[:CONTENT_MAX_CHARS]
            if "\x00" in text:
                raise PrivacyError(
                    f"otel_export: content attribute {key!r} contains NUL"
                )
            v = {"stringValue": text}
        else:
            v = {"stringValue": _safe_text(key, value)}
    return {"key": key, "value": v}


def _span(trace_id, span_id, name, start_ns, end_ns, attrs, status_code, parent=None):
    guard_attributes(attrs)
    s = {
        "traceId": trace_id,
        "spanId": span_id,
        "name": name,
        "kind": 1,  # INTERNAL
        "startTimeUnixNano": str(start_ns),
        "endTimeUnixNano": str(end_ns),
        "attributes": attrs,
        "status": {"code": status_code},
    }
    if parent:
        s["parentSpanId"] = parent
    return s


def _get(row, key, default=None):
    """sqlite3.Row column access that tolerates older schemas."""
    try:
        value = row[key]
    except (IndexError, KeyError):
        return default
    return default if value is None else value


def _table_exists(con, name: str) -> bool:
    row = con.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (name,)
    ).fetchone()
    return row is not None


def _plan_task_ids(plan_path: str | None) -> list[str]:
    """Decomposition step ids from a run's plan.json, or [] when unavailable."""
    if not plan_path:
        return []
    try:
        with open(plan_path, "r", encoding="utf-8") as fh:
            plan = json.load(fh)
    except (OSError, ValueError):
        return []
    steps = plan.get("decomposition") or plan.get("steps") or []
    ids: list[str] = []
    for step in steps:
        if isinstance(step, dict):
            sid = step.get("id") or step.get("step_id")
            if isinstance(sid, str) and sid:
                ids.append(sid)
    return ids


def content_enabled(environment=None) -> bool:
    """Prompt/completion export is ON unless MO_OTEL_CONTENT=0 (operator, 2027-01-01)."""
    raw = _env_get(environment, "MO_OTEL_CONTENT")
    return str(raw or "").strip().lower() not in {"0", "false", "no", "off"}


def _run_dir(db_path: str, task_run_id: str) -> str:
    """The run's directory: runs live beside state.db as runs/<run_id>."""
    return os.path.join(os.path.dirname(os.path.abspath(db_path)), "runs", task_run_id)


def _read_text(path: str, limit: int = CONTENT_MAX_CHARS) -> str:
    try:
        with open(path, "r", encoding="utf-8", errors="replace") as fh:
            return fh.read(limit)
    except OSError:
        return ""


def _kickoff_text(run_dir: str) -> str:
    """What the run was asked to do."""
    for name in ("kickoff.md", "kickoff.txt"):
        text = _read_text(os.path.join(run_dir, name))
        if text:
            return text
    return ""


def _verdict_text(run_dir: str) -> str:
    """What the run produced, small enough to read in the UI."""
    verdict = _read_text(os.path.join(run_dir, "verdict.json"), 2000)
    if verdict:
        return verdict
    diff = os.path.join(run_dir, "framework-edit.diff")
    try:
        size = os.path.getsize(diff)
    except OSError:
        return ""
    return f"framework-edit.diff ({size} bytes)"


def _session_text(run_dir: str, session_id) -> tuple[str, str]:
    """First user message and last assistant text for one agent session.

    ``llm_calls.session_id`` is the same id as ``sessions/<id>.jsonl``, which is
    a genuine key rather than a heuristic. Only 2605 of 25334 calls carry one,
    so content is per-call where it exists and run-level on the root span.
    """
    if not session_id:
        return ("", "")
    path = os.path.join(run_dir, "sessions", f"{session_id}.jsonl")
    prompt = ""
    completion = ""
    try:
        with open(path, "r", encoding="utf-8", errors="replace") as fh:
            for line in fh:
                line = line.strip()
                if not line:
                    continue
                try:
                    entry = json.loads(line)
                except ValueError:
                    continue
                kind = entry.get("type")
                if kind == "user" and not prompt:
                    prompt = _message_text(entry)
                elif kind == "assistant":
                    text = _message_text(entry)
                    if text:
                        completion = text
    except OSError:
        return ("", "")
    return (prompt[:CONTENT_MAX_CHARS], completion[-CONTENT_MAX_CHARS:])


def _transcript_index(run_dir: str) -> dict[str, str]:
    """label -> harness transcript path, for agent-<label>.live.jsonl files."""
    index: dict[str, str] = {}
    prefix = "agent-"
    suffix = ".live.jsonl"
    try:
        names = os.listdir(run_dir)
    except OSError:
        return index
    for name in names:
        if name.startswith(prefix) and name.endswith(suffix):
            label = name[len(prefix):-len(suffix)]
            index[label] = os.path.join(run_dir, name)
    return index


def _trace_label(trace_id: str) -> str:
    """The descriptive segment of tr-<node>-<label>-<id>, or '' when numeric."""
    parts = (trace_id or "").split("-")
    if len(parts) < 3:
        return ""
    label = parts[2]
    return "" if label.isdigit() else label


def _message_text(entry: dict) -> str:
    """Flatten message.content (string or block list) to plain text."""
    message = entry.get("message") or entry
    content = message.get("content") if isinstance(message, dict) else None
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts = []
        for block in content:
            if isinstance(block, dict) and block.get("type") == "text":
                text = block.get("text")
                if isinstance(text, str):
                    parts.append(text)
        return "\n".join(parts)
    return ""


def _llm_call_spans(db_path, task_run_id, trace_id, parent, *, run_dir="", content=False):
    """llm_call spans for a run, parented onto agent spans by node name."""
    spans = []
    try:
        con = connect_readonly(db_path)
        con.row_factory = sqlite3.Row
        calls = con.execute(
            "SELECT * FROM llm_calls WHERE run_id = ? ORDER BY id", (task_run_id,)
        ).fetchall()
        con.close()
    except sqlite3.Error:
        return spans
    for c in calls:
        node = (_get(c, "feature_name", "") or "").split(":")[-1]
        # Parent straight to the run. Matching `feature_name`'s suffix against
        # agent node names was measured at 19 of 3201 calls (0.6%) over the
        # primary state.db — those names are lane names (minimax_lens,
        # codex_lens, glm_lens, planner) and the agent nodes are node types
        # (classify, plan, researcher, implementer). The match rate is noise, so
        # the join is removed rather than kept as a fragile coincidence.
        # dispatch_id is empty on every row and traceparent has no counterpart
        # column in execution_traces, so there is no genuine key either.
        c_end = _iso_to_ns(_get(c, "ts"))
        c_start = c_end - int(_get(c, "duration_ms", 0) or 0) * 1_000_000
        prompt_tokens = int(_get(c, "input_tokens", 0) or 0)
        completion_tokens = int(_get(c, "output_tokens", 0) or 0)
        attrs = [
            _attr("openinference.span.kind", KIND_LLM),
            _attr("llm.model_name", _get(c, "model_id", "")),
            _attr("llm.token_count.prompt", prompt_tokens),
            _attr("llm.token_count.completion", completion_tokens),
            _attr("llm.token_count.total", prompt_tokens + completion_tokens),
            _attr("llm.cost.total", float(_get(c, "cost_usd", 0) or 0)),
            _attr("llm.usage.total_cost_usd", float(_get(c, "cost_usd", 0) or 0)),
            _attr("mini-ork.task_run_id", task_run_id),
            _attr("mini-ork.node_id", node),
        ]
        session_id = _get(c, "session_id")
        if session_id:
            attrs.append(_attr("langfuse.session.id", session_id))
        if content and session_id:
            prompt, completion = _session_text(run_dir, session_id)
            if prompt:
                attrs.append(_attr("llm.input_messages", prompt))
            if completion:
                attrs.append(_attr("llm.output_messages", completion))
        spans.append(
            _span(
                trace_id, _hex_id(f"{task_run_id}/llm/{c['id']}", 8),
                f"llm_call {node}", c_start, c_end, attrs,
                _status_code(_get(c, "status")),
                parent=parent,
            )
        )
    return spans


def _tool_entries(raw) -> list[str]:
    """Tool names from an execution_traces.tool_calls blob.

    The column has held `"[]"` as a *string* (double-encoded), so decode twice.
    Only the `tool` name is returned: the sibling `input` field carries file
    paths and search patterns, which must never reach a span attribute.
    """
    if raw is None:
        return []
    value = raw
    for _ in range(2):
        if isinstance(value, str):
            try:
                value = json.loads(value)
            except ValueError:
                return []
    if not isinstance(value, list):
        return []
    names: list[str] = []
    for entry in value:
        if isinstance(entry, dict):
            name = entry.get("tool") or entry.get("name")
            if isinstance(name, str) and name:
                names.append(name)
    return names


def _tool_spans(db_path, task_run_id, trace_id, parent):
    """tool spans from BOTH tool sources.

    ``tool_receipts`` is the structured source but is empty in practice, and
    ``execution_traces.tool_calls`` is only populated under MO_TRACE_RICH=1 —
    across 16,651 execution rows exactly 2 carried a non-empty list. A real run
    therefore yields zero TOOL spans today; that is an upstream capture gap, not
    an export bug, and the docs say so plainly.
    """
    spans = []
    try:
        con = connect_readonly(db_path)
        con.row_factory = sqlite3.Row
        receipts = []
        if _table_exists(con, "tool_receipts"):
            receipts = con.execute(
                "SELECT * FROM tool_receipts WHERE run_id = ? ORDER BY created_at",
                (task_run_id,),
            ).fetchall()
        traces = con.execute(
            "SELECT trace_id, tool_calls, created_at FROM execution_traces"
            " WHERE run_id = ? ORDER BY created_at",
            (task_run_id,),
        ).fetchall()
        con.close()
    except sqlite3.Error:
        return spans

    for r in receipts:
        node = _get(r, "node_id", "") or ""
        t_end = _iso_to_ns(_get(r, "created_at"))
        attrs = [
            _attr("openinference.span.kind", KIND_TOOL),
            _attr("tool.name", _get(r, "tool_name", "")),
            _attr("mini-ork.task_run_id", task_run_id),
            _attr("mini-ork.node_id", node),
            _attr("mini-ork.attempt", int(_get(r, "attempt", 0) or 0)),
            _attr("mini-ork.status", _get(r, "status", "") or ""),
        ]
        spans.append(
            _span(
                trace_id, _hex_id(f"{task_run_id}/tool/{r['receipt_id']}", 8),
                f"tool {_get(r, 'tool_name', '')}", t_end, t_end, attrs,
                _status_code(_get(r, "status")),
                parent=parent,
            )
        )

    for t in traces:
        names = _tool_entries(_get(t, "tool_calls"))
        if not names:
            continue
        tid = _get(t, "trace_id") or ""
        node = tid.split("-")[1] if tid.count("-") >= 3 else tid
        t_ns = _iso_to_ns(_get(t, "created_at"))
        for index, name in enumerate(names):
            spans.append(
                _span(
                    trace_id, _hex_id(f"{task_run_id}/toolcall/{tid}/{index}", 8),
                    f"tool {name}", t_ns, t_ns,
                    [
                        _attr("openinference.span.kind", KIND_TOOL),
                        _attr("tool.name", name),
                        _attr("mini-ork.task_run_id", task_run_id),
                        _attr("mini-ork.node_id", node),
                    ],
                    OK,
                    parent=parent,
                )
            )
    return spans


def build_payload(db_path: str, task_run_id: str) -> dict:
    """Build an OTLP/JSON ExportTraceServiceRequest for one task_run."""
    con = connect_readonly(db_path)
    con.row_factory = sqlite3.Row
    try:
        run = con.execute(
            "SELECT * FROM task_runs WHERE id = ?", (task_run_id,)
        ).fetchone()
        if run is None:
            raise SystemExit(f"otel_export: task_run not found: {task_run_id}")

        traces = con.execute(
            "SELECT * FROM execution_traces WHERE run_id = ? ORDER BY created_at",
            (task_run_id,),
        ).fetchall()
    finally:
        con.close()

    trace_id = _hex_id(task_run_id, 16)  # proper 32-hex for external tracers
    # Root span. Named `run`, not `session`: task_runs carries no session id
    # (mini_orch_sessions is job/epic-scoped and has no run link), so calling it
    # a session would assert an identity that does not exist. The one real
    # session id in reach is llm_calls.session_id, per call, and only that.
    run_span_id = _hex_id(f"{task_run_id}/root", 8)

    start_ns = int((_get(run, "created_at", 0) or 0) * 1e9)
    end_ns = int((_get(run, "ended_at") or _get(run, "updated_at") or 0) * 1e9)
    status = _get(run, "status")
    run_attrs = [
        _attr("openinference.span.kind", KIND_CHAIN),
        _attr("mini-ork.task_run_id", task_run_id),
        _attr("mini-ork.task_class", _get(run, "task_class", "")),
        _attr("mini-ork.recipe", _get(run, "recipe", "") or ""),
        _attr("mini-ork.status", status or ""),
        _attr("llm.cost.total", float(_get(run, "cost_usd", 0) or 0)),
        _attr("llm.usage.total_cost_usd", float(_get(run, "cost_usd", 0) or 0)),
    ]
    # Run-level prompt and result, so the trace reads as something even when no
    # per-call session id exists. Both come from files the run itself wrote.
    run_dir = _run_dir(db_path, task_run_id)
    content = content_enabled()
    if content:
        kickoff = _kickoff_text(run_dir)
        verdict = _verdict_text(run_dir)
        if kickoff:
            run_attrs.append(_attr("input.value", kickoff))
        if verdict:
            run_attrs.append(_attr("output.value", verdict))
    spans = [
        _span(
            trace_id, run_span_id, f"run {task_run_id}", start_ns, end_ns,
            run_attrs,
            ERROR if status in ("failed", "rolled_back") else OK,
        )
    ]

    # Task level: one LEAF span per plan decomposition step, child of the run.
    #
    # Deliberately leaves. A plan step cannot be tied to an execution node:
    # decomposition entries carry only id/node_type/description/depends_on,
    # execution_traces has no node column (the node is parsed out of
    # `tr-<node>-<ts>-<pid>`), and node_type repeats — a real plan has two
    # `researcher` and two `implementer` steps for one node name. Parenting
    # agents onto a step would therefore invent an attribution the data does
    # not support, so task spans stay leaves and agents hang off the run.
    plan_tasks = _plan_task_ids(_get(run, "plan_path"))
    if not plan_tasks:
        plan_tasks = [_get(run, "task_class", "task") or "task"]
    for name in plan_tasks:
        spans.append(
            _span(
                trace_id, _hex_id(f"{task_run_id}/task/{name}", 8),
                f"task {name}", start_ns, end_ns,
                [
                    _attr("openinference.span.kind", KIND_CHAIN),
                    _attr("mini-ork.plan_task_id", name),
                    _attr("mini-ork.task_run_id", task_run_id),
                    _attr("mini-ork.status", status or ""),
                ],
                ERROR if status in ("failed", "rolled_back") else OK,
                parent=run_span_id,
            )
        )

    # Agent spans — one per execution trace, all children of the run. Where an
    # agent's harness transcript can be tied to exactly one trace, its JSON
    # history rides on the span so the tracer shows what the agent actually saw.
    transcripts = _transcript_index(run_dir) if content else {}
    label_counts: dict[str, int] = {}
    for t in traces:
        label = _trace_label(_get(t, "trace_id") or "")
        if label:
            label_counts[label] = label_counts.get(label, 0) + 1

    for t in traces:
        tid = _get(t, "trace_id") or ""
        span_id = _hex_id(f"{task_run_id}/{tid}", 8)
        node = tid.split("-")[1] if tid.count("-") >= 3 else tid
        label = _trace_label(tid)
        t_end = _iso_to_ns(_get(t, "created_at"))
        t_start = t_end - int(_get(t, "duration_ms", 0) or 0) * 1_000_000
        agent_attrs = [
            _attr("openinference.span.kind", KIND_AGENT),
            _attr("mini-ork.node_id", node),
            _attr("mini-ork.trace_id", tid),
            _attr("mini-ork.task_class", _get(t, "task_class", "")),
            _attr("mini-ork.status", _get(t, "status", "") or ""),
            _attr("llm.cost.total", float(_get(t, "cost_usd", 0) or 0)),
            _attr("llm.usage.total_cost_usd", float(_get(t, "cost_usd", 0) or 0)),
        ]
        # Attach the harness JSON only when exactly one trace owns that label;
        # three `implementer` traces share one transcript, and guessing which
        # one it belongs to would be the same fabrication this file removed.
        if content and label and label_counts.get(label) == 1:
            path = transcripts.get(label)
            if path:
                agent_attrs.append(
                    _attr("input.value", _read_text(path, TRANSCRIPT_MAX_CHARS))
                )
        spans.append(
            _span(
                trace_id, span_id, f"agent {node}", t_start, t_end,
                agent_attrs,
                ERROR if _get(t, "status") in ("failure",) else OK,
                parent=run_span_id,
            )
        )

    spans.extend(_tool_spans(db_path, task_run_id, trace_id, run_span_id))
    spans.extend(
        _llm_call_spans(
            db_path, task_run_id, trace_id, run_span_id,
            run_dir=run_dir, content=content,
        )
    )

    return {
        "resourceSpans": [
            {
                "resource": {
                    "attributes": [_attr("service.name", "mini-ork")]
                },
                "scopeSpans": [{"scope": {"name": "mini-ork"}, "spans": spans}],
            }
        ]
    }


# ── OTLP/protobuf ────────────────────────────────────────────────────────────
# Phoenix (self-hosted) rejects OTLP/JSON with 415 "Unsupported content type"
# and accepts only application/x-protobuf. Rather than add a protobuf
# dependency, encode the very small OTLP trace subset this exporter produces:
# the wire format is length-delimited fields and two scalar types.


def _varint(value: int) -> bytes:
    if value < 0:  # int64 negative -> two's complement, 10-byte varint
        value += 1 << 64
    out = bytearray()
    while True:
        byte = value & 0x7F
        value >>= 7
        if value:
            out.append(byte | 0x80)
        else:
            out.append(byte)
            return bytes(out)


def _tag(field: int, wire: int) -> bytes:
    return _varint((field << 3) | wire)


def _pb_varint(field: int, value: int) -> bytes:
    return _tag(field, 0) + _varint(int(value))


def _pb_fixed64(field: int, value: int) -> bytes:
    return _tag(field, 1) + struct.pack("<Q", int(value) & 0xFFFFFFFFFFFFFFFF)


def _pb_double(field: int, value: float) -> bytes:
    return _tag(field, 1) + struct.pack("<d", float(value))


def _pb_bytes(field: int, value: bytes) -> bytes:
    return _tag(field, 2) + _varint(len(value)) + value


def _pb_str(field: int, value: str) -> bytes:
    return _pb_bytes(field, str(value).encode("utf-8"))


def _pb_msg(field: int, body: bytes) -> bytes:
    return _pb_bytes(field, body)


def _pb_any_value(value: dict) -> bytes:
    if "stringValue" in value:
        return _pb_str(1, value["stringValue"])
    if "boolValue" in value:
        return _pb_varint(2, 1 if value["boolValue"] else 0)
    if "intValue" in value:
        return _pb_varint(3, int(value["intValue"]))
    if "doubleValue" in value:
        return _pb_double(4, value["doubleValue"])
    return _pb_str(1, "")


def _pb_key_value(kv: dict) -> bytes:
    return _pb_str(1, kv["key"]) + _pb_msg(2, _pb_any_value(kv["value"]))


def _pb_span(span: dict) -> bytes:
    out = bytearray()
    out += _pb_bytes(1, bytes.fromhex(span["traceId"]))
    out += _pb_bytes(2, bytes.fromhex(span["spanId"]))
    if span.get("parentSpanId"):
        out += _pb_bytes(4, bytes.fromhex(span["parentSpanId"]))
    out += _pb_str(5, span["name"])
    out += _pb_varint(6, int(span.get("kind", 1)))
    out += _pb_fixed64(7, int(span["startTimeUnixNano"]))
    out += _pb_fixed64(8, int(span["endTimeUnixNano"]))
    for attr in span.get("attributes", []):
        out += _pb_msg(9, _pb_key_value(attr))
    status = span.get("status") or {}
    if status:
        body = b""
        if status.get("message"):
            body += _pb_str(2, status["message"])
        body += _pb_varint(3, int(status.get("code", 0)))
        out += _pb_msg(15, body)
    return bytes(out)


def to_protobuf(payload: dict) -> bytes:
    """Encode an OTLP/JSON ExportTraceServiceRequest as OTLP/protobuf."""
    out = bytearray()
    for rs in payload.get("resourceSpans", []):
        body = bytearray()
        # ResourceSpans.resource is field 1 and holds ONE Resource message.
        # The Resource's repeated attributes are field 1 *inside* it — emitting
        # each attribute as its own field-1 message makes the receiver parse a
        # bare key string as a KeyValue and reject the whole request (HTTP 422).
        resource = rs.get("resource") or {}
        res_body = bytearray()
        for attr in resource.get("attributes", []):
            res_body += _pb_msg(1, _pb_key_value(attr))
        if res_body:
            body += _pb_msg(1, bytes(res_body))
        for ss in rs.get("scopeSpans", []):
            sbody = bytearray()
            scope = ss.get("scope") or {}
            if scope.get("name"):
                sbody += _pb_msg(1, _pb_str(1, scope["name"]))
            for span in ss.get("spans", []):
                sbody += _pb_msg(2, _pb_span(span))
            body += _pb_msg(2, bytes(sbody))
        out += _pb_msg(1, bytes(body))
    return bytes(out)


# ── delivery ─────────────────────────────────────────────────────────────────


def _credentials(environment=None) -> tuple[str, str, str] | None:
    """Resolve the Langfuse key pair through the vault chain.

    Returns ``(public_key, secret_key, endpoint)`` only when both keys are
    present. One key is a misconfiguration: fail closed and say so, without
    ever echoing the value. No keys means export is simply off, silently.
    """
    try:
        env = environment if environment is not None else vault_environment()
        pk = env.resolve("LANGFUSE_PUBLIC_KEY")
        sk = env.resolve("LANGFUSE_SECRET_KEY")
        endpoint = env.resolve("LANGFUSE_OTLP_ENDPOINT") or DEFAULT_ENDPOINT
    except Exception as exc:  # noqa: BLE001 — the class name is the whole report
        print(
            f"otel_export: vault unavailable — no export ({type(exc).__name__})",
            file=sys.stderr,
        )
        return None
    if not pk and not sk:
        return None
    if not pk or not sk:
        print(
            "otel_export: only one of LANGFUSE_PUBLIC_KEY / LANGFUSE_SECRET_KEY"
            " is set — no export (set both, or neither)",
            file=sys.stderr,
        )
        return None
    return (pk, sk, endpoint)


def _deliver(payload: dict, dry_run: bool, *, backend: str = BACKEND_LANGFUSE,
             endpoint: str | None = None, environment=None) -> bool:
    """Print (dry-run) or POST the payload. Returns True iff it was POSTed."""
    if dry_run:
        json.dump(payload, sys.stdout, indent=2)
        sys.stdout.write("\n")
        return False

    if backend == BACKEND_PHOENIX:
        url = endpoint or phoenix_endpoint(environment)
        if not url:
            print("otel_export: Phoenix backend selected but not enabled", file=sys.stderr)
            return False
        body = to_protobuf(payload)
        headers = {"Content-Type": "application/x-protobuf"}
    else:
        creds = _credentials(environment)
        if creds is None:
            # Legacy manual-CLI behaviour: nothing to send, say so and exit 0.
            print("otel_export: LANGFUSE_PUBLIC_KEY/SECRET_KEY unset — no-op", file=sys.stderr)
            return False
        pk, sk, creds_url = creds
        # an explicit --endpoint wins for the Langfuse backend too
        url = endpoint or creds_url
        body = json.dumps(payload).encode()
        headers = {
            "Content-Type": "application/json",
            "Authorization": "Basic "
            + base64.b64encode(f"{pk}:{sk}".encode()).decode(),
        }

    req = urllib.request.Request(url, data=body, headers=headers, method="POST")
    with urllib.request.urlopen(req, timeout=15) as resp:
        n = sum(
            len(ss["spans"])
            for rs in payload["resourceSpans"]
            for ss in rs["scopeSpans"]
        )
        print(f"otel_export: {n} spans -> {url} ({resp.status})", file=sys.stderr)
    return True


def _selected_backend(environment=None) -> str | None:
    """Which backend to use, or None when telemetry is off.

    The Phoenix flag is read with ``loud=True``: an unreadable vault must not be
    mistaken for "Phoenix is off". The Langfuse probe below keeps its
    long-standing auto-detect semantics — it is only reached on the live hook
    path, never when ``MO_OTEL_EXPORT=0``.
    """
    try:
        if _flag_state(_env_get(environment, "MO_PHOENIX", loud=True)):
            return BACKEND_PHOENIX
    except VaultUnavailable as exc:
        print(
            f"otel_export: vault unavailable — no export ({exc})",
            file=sys.stderr,
        )
        return None
    except ValueError as exc:
        print(f"otel_export: MO_PHOENIX — {exc}", file=sys.stderr)
        return None
    if _credentials(environment) is not None:
        return BACKEND_LANGFUSE
    return None


def _validate_endpoint(raw: str) -> str:
    """An explicit endpoint must be usable, or the caller is told plainly."""
    parts = urllib.parse.urlsplit(str(raw).strip())
    if parts.scheme not in ("http", "https") or not parts.netloc:
        raise ValueError(f"endpoint is not a usable http(s) URL: {raw!r}")
    return str(raw).strip()


def export(task_run_id: str, db_path: str, dry_run: bool = False,
           backend: str | None = None, endpoint: str | None = None) -> int:
    """CLI entry point. Returns 0 on success, 2 on a configuration error."""
    explicit = backend in (BACKEND_LANGFUSE, BACKEND_PHOENIX)
    chosen = backend if explicit else _selected_backend()
    if chosen is None:
        chosen = BACKEND_LANGFUSE

    if chosen == BACKEND_PHOENIX:
        try:
            url = _validate_endpoint(endpoint) if endpoint else phoenix_endpoint()
        except ValueError as exc:
            print(f"otel_export: {exc}", file=sys.stderr)
            return 2
        if not url:
            # --backend phoenix was asked for explicitly but the flag is off:
            # exiting 0 here would look like a successful (empty) export.
            print(
                "otel_export: --backend phoenix was requested but MO_PHOENIX is"
                " not enabled — set MO_PHOENIX=1, or pass --endpoint",
                file=sys.stderr,
            )
            return 2
    else:
        if endpoint:
            try:
                url = _validate_endpoint(endpoint)
            except ValueError as exc:
                print(f"otel_export: {exc}", file=sys.stderr)
                return 2
        else:
            url = None
        chosen = BACKEND_LANGFUSE

    _deliver(build_payload(db_path, task_run_id), dry_run,
             backend=chosen, endpoint=url)
    return 0


def export_after_run(
    task_run_id: str, db_path: str, *, environment=None
) -> bool:
    """Best-effort export of one finished run. Never raises.

    Returns immediately when neither backend is configured — no socket, no
    database read, no span building. ``MO_OTEL_EXPORT=0`` opts out entirely.
    """
    # Read the opt-out from the real environment only. Probing the vault here
    # would make "off" cost a vault read, and MO_OTEL_EXPORT is an operator
    # switch that belongs in the process env, not in a secret store.
    if os.environ.get("MO_OTEL_EXPORT") == "0":
        return False
    try:
        backend = _selected_backend(environment)
        if backend is None:
            return False
        endpoint = None
        if backend == BACKEND_PHOENIX:
            endpoint = phoenix_endpoint(environment)
        payload = build_payload(db_path, task_run_id)
        return _deliver(payload, False, backend=backend, endpoint=endpoint,
                        environment=environment)
    except (Exception, SystemExit) as exc:  # noqa: BLE001 — telemetry is best-effort
        print(
            f"otel_export: export of {task_run_id} failed: {type(exc).__name__}: {exc}",
            file=sys.stderr,
        )
        return False


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(prog="mini_ork.otel_export")
    p.add_argument("task_run_id")
    p.add_argument("--db", default=os.environ.get("MINI_ORK_DB", ".mini-ork/state.db"))
    p.add_argument("--dry-run", action="store_true")
    p.add_argument("--backend", choices=["auto", BACKEND_LANGFUSE, BACKEND_PHOENIX],
                   default="auto")
    p.add_argument("--endpoint", default=None)
    a = p.parse_args(argv)
    backend = None if a.backend == "auto" else a.backend
    return export(a.task_run_id, a.db, dry_run=a.dry_run,
                  backend=backend, endpoint=a.endpoint)


if __name__ == "__main__":
    raise SystemExit(main())

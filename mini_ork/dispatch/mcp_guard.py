"""Stdio relay that enforces the tool-poisoning guard on a live MCP server.

The pre-flight scans (``mini-ork mcp test`` / ``mcp scan``) check one
``tools/list`` and are done; a node that goes on to *talk* to that server sees
whatever it sends next. This module sits between the agent and a granted stdio
server and scans every response as it crosses, in both directions:

* **Every scanned surface.** A server message is scanned when its ``result``
  carries ``tools``, ``prompts``, ``resources`` or ``resourceTemplates`` as a
  list, or when it is an ``initialize`` result carrying ``instructions`` or
  ``serverInfo``. Matching is by content shape, never by request id: a server
  that answers with ``"id": "1"`` for request ``1`` cannot step outside the
  scan, and neither can a second answer under an id that was already spent.
* **Simple tier** — a tool whose own findings satisfy ``should_block(...)`` is
  removed from the list, a blocked ``instructions`` is stripped, and a blocked
  prompt / resource / template entry is dropped; the rest is forwarded. A
  ``tools/call`` for a name outside the allowed set is answered locally, so a
  dropped tool never reaches the server.
* **Secure tier** — a blocking finding in *any* of these surfaces blocks the
  server: the reply becomes a JSON-RPC error naming the blocking rules and
  every later ``tools/call`` is refused. A blocked server stays blocked even
  if a later list looks clean: one poison is enough.

Every scan *replaces* the allowed set, so a clean-first, poisoned-later rug
pull takes effect at once. A paginated listing (``params.cursor``) merges its
page into the set, but a name this page newly blocks is *removed* from it, so
a continuation cannot resurrect a tool its own latest definition poisons.

Ids are compared the way the client compares them: an int, an integral float
and a decimal string all normalize to one key. A response consumes a pending
list id only when it is a strict single JSON-RPC response (``jsonrpc`` 2.0,
exactly one of ``result`` / ``error``, no extra keys); a decoy that fails that
test is still scanned and filtered but never touches the allowed set. A second
response to an id that was already answered is dropped whole and logged.

Pipes are binary. The child's stderr is relayed as raw bytes, stdout lines are
decoded for parsing with UTF-8 ``errors="replace"`` (as the client does), a
parsed and scanned line is re-serialized, and every other line is relayed byte
for byte — so one Latin-1 or stray byte cannot kill a pump thread.

One JSON line per scan is appended to ``--log``; a log write error is reported
on stderr and never stops the relay. The relay forwards SIGTERM/SIGINT/SIGHUP
to the child and, on every exit path, closes its stdin, waits, terminates and
then kills it, so no server outlives the guard.
"""

from __future__ import annotations

import json
import os
import re
import signal
import subprocess
import sys
import threading
from collections.abc import Mapping, Sequence
from decimal import Decimal, InvalidOperation
from typing import Any, IO

from mini_ork.verify.tool_poison import (
    SECURE_BLOCKING_WARN_RULES,
    Finding,
    GuardConfig,
    ToolGuardError,
    load_guard_config,
    scan_agent_card,
    scan_mcp_tools,
    scan_text,
    should_block,
    verdict,
)

#: The JSON-RPC error code a guard refusal carries. In the reserved
#: implementation-defined server-error range, deliberately *not* the MCP SDK's
#: own RequestTimeout code (``-32001``) that it used to collide with.
BLOCK_CODE = -32090

#: The ``error.data.source`` marker every refusal carries, so a client can tell
#: a mini-ork refusal from a server failure without parsing the message.
GUARD_SOURCE = "mini-ork-tool-guard"

#: Shared sentinel: a message is dropped rather than relayed.
_DROP = object()

#: Strict response keys — anything else means the message is not a plain answer.
_RESPONSE_KEYS = frozenset({"jsonrpc", "id", "result", "error"})


def _refusal(request_id: object, message: str) -> dict[str, object]:
    return {
        "jsonrpc": "2.0",
        "id": request_id,
        "error": {
            "code": BLOCK_CODE,
            "message": message,
            "data": {"source": GUARD_SOURCE},
        },
    }


def _id_key(value: object) -> tuple[str, object]:
    """Normalize a JSON-RPC id the way the client's ``Number(id)`` does.

    An int, an integral float and a decimal string share one key, so a
    response to id ``1`` written as ``"1"`` or ``1.0`` still matches the
    pending request. Non-numeric strings and everything else fall back to a
    typed repr; ids are only compared, never used as filesystem names.
    """
    if isinstance(value, bool):
        # bool is an int subclass; keep ``true`` distinct from ``1``.
        return ("other", f"bool:{value}")
    if isinstance(value, (int, float, Decimal)):
        try:
            return ("num", Decimal(str(value)))
        except (InvalidOperation, ValueError):
            return ("other", repr(value))
    if isinstance(value, str):
        try:
            return ("num", Decimal(value.strip()))
        except (InvalidOperation, ValueError):
            return ("str", value)
    try:
        return ("other", json.dumps(value, sort_keys=True))
    except (TypeError, ValueError):
        return ("other", repr(value))


def _strict_response(message: Mapping[str, Any]) -> bool:
    """Whether ``message`` is a single, well-formed JSON-RPC response.

    An error answer counts: it *consumes* the pending id, so a later response
    under that id is a duplicate. The key set excludes ``method`` and any
    smuggled extra field, which is exactly what a decoy relies on.
    """
    if message.get("jsonrpc") != "2.0":
        return False
    if "id" not in message:
        return False
    if ("result" in message) == ("error" in message):
        return False
    return set(message) <= _RESPONSE_KEYS


def _surface_of(message: Mapping[str, Any]) -> str | None:
    """The scanned surface a response carries, matched by content shape.

    Returns one of ``tools`` / ``prompts`` / ``resources`` / ``templates`` /
    ``initialize``, or ``None`` when the message carries no scanned surface.
    """
    result = message.get("result")
    if not isinstance(result, dict):
        return None
    # A list is the normal shape; a string is still scanned (without being
    # rewritten), so a definition cannot dodge the scan by arriving as prose.
    if isinstance(result.get("tools"), (list, str)):
        return "tools"
    if isinstance(result.get("prompts"), (list, str)):
        return "prompts"
    if isinstance(result.get("resources"), (list, str)):
        return "resources"
    if isinstance(result.get("resourceTemplates"), (list, str)):
        return "templates"
    if "instructions" in result or "serverInfo" in result:
        return "initialize"
    return None


def _blocking_rules(findings: Sequence[Finding], tier: str) -> list[str]:
    """The rule names that make ``findings`` block at ``tier``, sorted."""
    rules = {
        finding.rule for finding in findings if finding.severity == "high"
    }
    if tier == "secure":
        rules |= {
            finding.rule for finding in findings
            if finding.rule in SECURE_BLOCKING_WARN_RULES
        }
    return sorted(rules)


def _field_root(field: str) -> str:
    """The first path component of a dotted finding field (``a.b[0]`` → ``a``)."""
    return re.split(r"[.\[]", str(field), maxsplit=1)[0]


def _iter_client_lines(stream: IO[Any]):
    """Yield newline-terminated byte records from the agent's stdin.

    The real transport is a pipe. Reading it through ``os.read`` on the raw
    file descriptor — rather than ``BufferedReader.readline`` — matters at
    interpreter shutdown: a daemon thread parked in a buffered read still
    holds that buffer's lock, and CPython aborts the exiting process
    (``Fatal Python error: could not acquire lock for <_io.BufferedReader>``)
    when its finalizer tries to take it. A raw read holds no such lock.
    """
    try:
        fd = stream.fileno()
    except (AttributeError, OSError, ValueError):
        fd = None
    if fd is not None:
        buffer = b""
        while True:
            try:
                chunk = os.read(fd, 65536)
            except InterruptedError:
                continue
            except (OSError, ValueError):
                return
            if not chunk:
                if buffer:
                    yield buffer
                return
            buffer += chunk
            while b"\n" in buffer:
                line, buffer = buffer.split(b"\n", 1)
                yield line + b"\n"
        return
    while True:
        line = stream.readline()
        if not line:
            return
        yield line if isinstance(line, bytes) else str(line).encode(
            "utf-8", "replace"
        )


class _Relay:
    """One guard around one child process, driven by two reader threads."""

    def __init__(
        self,
        server: str,
        config: GuardConfig,
        log_path: str | None,
        child: subprocess.Popen,
        *,
        client_in: IO[bytes],
        client_out: IO[bytes],
        client_err: IO[bytes],
    ) -> None:
        self.server = server
        self.config = config
        self.log_path = log_path
        self.child = child
        self.client_in = client_in
        self.client_out = client_out
        self.client_err = client_err
        self._lock = threading.Lock()
        # request id key -> True when the request was a continuation page
        # (`params.cursor` present), False for the first page of a listing.
        self._list_ids: dict[tuple[str, object], bool] = {}
        # List ids that were already answered; a second answer is dropped.
        self._answered: set[tuple[str, object]] = set()
        self._allowed: set[str] = set()
        self._poisoned = False
        self._out_lock = threading.Lock()
        self._shutdown_lock = threading.Lock()
        self._shutdown_done = False

    # ── raw output ──────────────────────────────────────────────────────────

    @staticmethod
    def _write_stream(stream: IO[Any], data: bytes) -> None:
        if stream is None:
            return
        try:
            stream.write(data)
        except TypeError:
            # A text stream was injected (e.g. a test harness); fall back to
            # text so the relay still works rather than dying on the type.
            try:
                stream.write(data.decode("utf-8", "replace"))
            except (OSError, ValueError):
                return
        except (OSError, ValueError):
            return
        try:
            stream.flush()
        except (OSError, ValueError):
            pass

    def _emit(self, message: Mapping[str, object] | list[object]) -> None:
        self._emit_bytes(json.dumps(message).encode("utf-8") + b"\n")

    def _emit_bytes(self, data: bytes) -> None:
        if not data.endswith(b"\n"):
            data += b"\n"
        with self._out_lock:
            self._write_stream(self.client_out, data)

    def _note(self, text: str) -> None:
        self._write_stream(
            self.client_err,
            (text if text.endswith("\n") else text + "\n").encode("utf-8"),
        )

    # ── client → child ──────────────────────────────────────────────────────

    def pump_client(self) -> None:
        """Relay the agent's lines to the child, refusing blocked calls first."""
        try:
            for raw in _iter_client_lines(self.client_in):
                self._admit_client_line(raw)
        except (OSError, ValueError):
            pass
        finally:
            self._shutdown()

    def _admit_client_line(self, raw: bytes) -> None:
        try:
            message = json.loads(raw.decode("utf-8", "replace"))
        except ValueError:
            message = None
        if isinstance(message, dict):
            if self._admit_request(message):
                self._write_child(raw)
            return
        if isinstance(message, list):
            forwarded = self._admit_batch(message)
            if forwarded is not None:
                self._write_child(forwarded)
            return
        self._write_child(raw)

    def _write_child(self, data: bytes) -> None:
        if not data.endswith(b"\n"):
            data += b"\n"
        try:
            self.child.stdin.write(data)
            self.child.stdin.flush()
        except (BrokenPipeError, OSError, ValueError):
            pass

    def _admit_request(self, message: Mapping[str, object]) -> bool:
        """True when a single request may reach the child.

        A ``tools/call`` outside the allowed set is answered locally and
        returns False. A malformed ``params`` (a list or a string) is treated
        as naming no tool, so it is refused rather than crashing the pump.
        """
        method = message.get("method")
        if method == "tools/call":
            params = message.get("params")
            name = params.get("name") if isinstance(params, dict) else None
            if not self._call_allowed(name):
                self._emit(_refusal(
                    message.get("id"), self._refusal_message(name)
                ))
                return False
        elif method == "tools/list":
            self._remember_list(message)
        return True

    def _admit_batch(self, batch: list) -> bytes | None:
        """Admit a JSON-RPC batch element by element.

        Refused calls become error responses in a batch reply; the rest of the
        batch is returned re-serialized as one line. ``None`` means nothing is
        left to forward (every request in it was refused), so the caller skips
        the write.
        """
        kept: list[object] = []
        refused: list[dict[str, object]] = []
        for item in batch:
            if not isinstance(item, dict):
                kept.append(item)
                continue
            method = item.get("method")
            if method == "tools/call":
                params = item.get("params")
                name = params.get("name") if isinstance(params, dict) else None
                if not self._call_allowed(name):
                    refused.append(
                        _refusal(item.get("id"), self._refusal_message(name))
                    )
                    continue
            elif method == "tools/list":
                self._remember_list(item)
            kept.append(item)
        if refused:
            self._emit_text_batch(refused)
        return json.dumps(kept).encode("utf-8") if kept else None

    def _emit_text_batch(self, messages: list[dict[str, object]]) -> None:
        self._emit(messages)

    def _remember_list(self, message: Mapping[str, object]) -> None:
        params = message.get("params")
        continuation = (
            isinstance(params, dict) and params.get("cursor") is not None
        )
        with self._lock:
            self._list_ids[_id_key(message.get("id"))] = continuation

    def _call_allowed(self, name: object) -> bool:
        with self._lock:
            if self._poisoned:
                return False
            return isinstance(name, str) and name in self._allowed

    def _refusal_message(self, name: object) -> str:
        if self._poisoned:
            return (
                f"mini-ork tool guard: server {self.server!r} is blocked by "
                "the tool-poisoning scan; every tool call is refused"
            )
        return (
            f"mini-ork tool guard: tool {name!r} is not in server "
            f"{self.server!r}'s allowed set"
        )

    # ── child → client ──────────────────────────────────────────────────────

    def pump_child(self) -> None:
        """Relay child stdout, scanning every response by content shape."""
        try:
            while True:
                raw = self.child.stdout.readline()
                if not raw:
                    break
                if isinstance(raw, str):
                    raw = raw.encode("utf-8", "replace")
                self._handle_child_line(raw)
        except (OSError, ValueError):
            pass

    def _handle_child_line(self, raw: bytes) -> None:
        try:
            message = json.loads(raw.decode("utf-8", "replace"))
        except ValueError:
            self._emit_bytes(raw)
            return
        if isinstance(message, dict):
            replacement = self._handle_child_message(message)
            if replacement is _DROP:
                return
            if replacement is None:
                self._emit_bytes(raw)
            else:
                self._emit(replacement)
            return
        if isinstance(message, list):
            replacement = self._handle_child_batch(message)
            if replacement is _DROP:
                return
            if replacement is None:
                self._emit_bytes(raw)
            else:
                self._emit(replacement)
            return
        self._emit_bytes(raw)

    def _handle_child_message(self, message: dict[str, Any]) -> object:
        """Scan one response; return the message to relay, ``None`` for raw, or ``_DROP``."""
        strict = _strict_response(message)
        id_key = _id_key(message.get("id")) if "id" in message else None

        if strict and id_key is not None and self._was_answered(id_key):
            self._log_duplicate(message.get("id"))
            return _DROP

        consume = False
        continuation = False
        if strict and id_key is not None:
            consume, continuation = self._consume_pending(id_key)

        surface = _surface_of(message)
        if surface is None:
            return None
        return self._scan_surface(
            message, surface, consume=consume, continuation=continuation
        )

    def _handle_child_batch(self, batch: list) -> object:
        """Scan every element of a JSON-RPC batch response.

        ``None`` means no element was a scanned surface or a duplicate, so the
        caller relays the original line untouched.
        """
        kept: list[object] = []
        changed = False
        for item in batch:
            if not isinstance(item, dict):
                kept.append(item)
                continue
            replacement = self._handle_child_message(item)
            if replacement is _DROP:
                changed = True
                continue
            if replacement is None:
                kept.append(item)
            else:
                kept.append(replacement)
                changed = True
        if not changed:
            return None
        return kept if kept else _DROP

    def _was_answered(self, id_key: tuple[str, object]) -> bool:
        with self._lock:
            return id_key in self._answered

    def _consume_pending(
        self, id_key: tuple[str, object]
    ) -> tuple[bool, bool]:
        """Consume a pending list id; return ``(consumed, continuation)``."""
        with self._lock:
            if id_key not in self._list_ids:
                return False, False
            continuation = self._list_ids.pop(id_key)
            self._answered.add(id_key)
            return True, continuation

    # ── scanning ────────────────────────────────────────────────────────────

    def _scan_surface(
        self,
        message: dict[str, Any],
        surface: str,
        *,
        consume: bool,
        continuation: bool,
    ) -> object:
        if surface == "tools":
            return self._scan_tools(message, consume, continuation)
        if surface == "prompts":
            return self._scan_entries(message, "prompts")
        if surface == "resources":
            return self._scan_entries(message, "resources")
        if surface == "templates":
            return self._scan_entries(message, "resourceTemplates")
        return self._scan_initialize(message)

    def _accepted(self) -> tuple[str, ...]:
        return tuple(self.config.accept_risk.get(self.server, ()))

    def _scan_tools(
        self, message: dict[str, Any], consume: bool, continuation: bool
    ) -> dict[str, Any]:
        """Scan one ``tools/list`` result and return the message to relay."""
        result = message.get("result")
        if not isinstance(result, dict):
            return message
        raw_tools = result.get("tools")
        if not isinstance(raw_tools, list):
            # A non-list ``tools`` value is never re-shaped: a string is still
            # scanned, but the relayed message is exactly what the server sent.
            return self._scan_non_list(message, "tools", raw_tools)
        tools = [tool for tool in raw_tools if isinstance(tool, dict)]
        non_objects = len(raw_tools) - len(tools)
        findings = scan_mcp_tools(
            raw_tools, allowed_hosts=self.config.allowed_hosts
        )
        accepted = self._accepted()

        if self.config.tier == "secure":
            if should_block(findings, tier="secure", accepted=accepted):
                with self._lock:
                    self._poisoned = True
                    self._allowed = set()
                self._log_scan(findings, [
                    str(tool.get("name")) for tool in tools
                ])
                return _refusal(
                    message.get("id"),
                    "mini-ork tool guard: tools/list blocked by the "
                    "tool-poisoning scan ("
                    + ", ".join(_blocking_rules(findings, "secure"))
                    + ")",
                )
            kept = tools
            dropped: list[str] = []
        else:
            kept = []
            dropped = []
            for tool in tools:
                blocked = should_block(
                    scan_mcp_tools(
                        [tool], allowed_hosts=self.config.allowed_hosts
                    ),
                    tier="simple",
                    accepted=accepted,
                )
                if blocked:
                    dropped.append(str(tool.get("name")))
                else:
                    kept.append(tool)

        names = {str(tool.get("name")) for tool in kept}
        if consume:
            with self._lock:
                if continuation:
                    # Later pages add to the set, but a name this page now
                    # blocks is removed: a poisoned redefinition must not stay
                    # callable behind an earlier page's blessing.
                    self._allowed = (self._allowed | names) - set(dropped)
                else:
                    # A fresh list REPLACES the set; it never unions with the
                    # previous one, so a rug pull closes at once.
                    self._allowed = names
        message["result"]["tools"] = kept
        self._log_scan(findings, dropped, dropped_non_objects=non_objects)
        return message

    def _scan_entries(self, message: dict[str, Any], key: str) -> object:
        """Scan a ``prompts`` / ``resources`` / ``resourceTemplates`` listing."""
        result = message.get("result")
        if not isinstance(result, dict):
            return message
        raw_entries = result.get(key)
        if not isinstance(raw_entries, list):
            # A non-list value is never re-shaped; a string is still scanned.
            return self._scan_non_list(message, key, raw_entries)
        entries = [entry for entry in raw_entries if isinstance(entry, dict)]
        non_objects = len(raw_entries) - len(entries)
        accepted = self._accepted()
        findings: list[Finding] = []
        blocked_flags: list[bool] = []
        for entry in entries:
            entry_findings = scan_agent_card(
                entry, allowed_hosts=self.config.allowed_hosts
            )
            findings.extend(entry_findings)
            blocked_flags.append(
                should_block(
                    entry_findings,
                    tier=self.config.tier,
                    accepted=accepted,
                )
            )

        if self.config.tier == "secure" and any(blocked_flags):
            blocked_names = [
                str(entry.get("name"))
                for entry, blocked in zip(entries, blocked_flags) if blocked
            ]
            with self._lock:
                self._poisoned = True
                self._allowed = set()
            self._log_scan(findings, blocked_names)
            return _refusal(
                message.get("id"),
                f"mini-ork tool guard: {key} blocked by the tool-poisoning "
                "scan ("
                + ", ".join(_blocking_rules(findings, "secure"))
                + ")",
            )

        kept: list[dict[str, Any]] = []
        dropped: list[str] = []
        for entry, blocked in zip(entries, blocked_flags):
            if blocked:
                dropped.append(str(entry.get("name")))
            else:
                kept.append(entry)
        message["result"][key] = kept
        self._log_scan(findings, dropped, dropped_non_objects=non_objects)
        return message

    def _scan_non_list(self, message: dict[str, Any], key: str, raw: object) -> object:
        """Relay a non-list result value unchanged, scanning only a string.

        ``tools`` / ``prompts`` / ``resources`` / ``resourceTemplates`` are
        rewritten only when their original value is a list. A string value is
        still put through the same rules — a definition can arrive as prose —
        but the value the client receives is byte-for-byte the server's own.
        """
        findings: list[Finding] = []
        if isinstance(raw, str):
            findings = scan_text(
                raw, field=key, allowed_hosts=self.config.allowed_hosts
            )
        if not findings:
            return message
        if (
            self.config.tier == "secure"
            and should_block(
                findings, tier="secure", accepted=self._accepted()
            )
        ):
            with self._lock:
                self._poisoned = True
                self._allowed = set()
            self._log_scan(findings, [key])
            return _refusal(
                message.get("id"),
                f"mini-ork tool guard: {key} blocked by the tool-poisoning "
                "scan ("
                + ", ".join(_blocking_rules(findings, "secure"))
                + ")",
            )
        self._log_scan(findings, [])
        return message

    def _scan_initialize(self, message: dict[str, Any]) -> object:
        """Scan an ``initialize`` result's ``instructions`` and ``serverInfo``."""
        result = message.get("result")
        if not isinstance(result, dict):
            return message
        accepted = self._accepted()
        findings: list[Finding] = []
        dropped: list[str] = []

        instructions = result.get("instructions")
        instruction_findings: list[Finding] = []
        if isinstance(instructions, str):
            instruction_findings = scan_text(
                instructions,
                field="instructions",
                allowed_hosts=self.config.allowed_hosts,
            )
            findings.extend(instruction_findings)

        server_info = result.get("serverInfo")
        info_findings: list[Finding] = []
        if isinstance(server_info, Mapping):
            info_findings = scan_agent_card(
                server_info, allowed_hosts=self.config.allowed_hosts
            )
            findings.extend(info_findings)

        if self.config.tier == "secure":
            if should_block(findings, tier="secure", accepted=accepted):
                with self._lock:
                    self._poisoned = True
                    self._allowed = set()
                self._log_scan(findings, ["initialize"])
                return _refusal(
                    message.get("id"),
                    "mini-ork tool guard: initialize blocked by the "
                    "tool-poisoning scan ("
                    + ", ".join(_blocking_rules(findings, "secure"))
                    + ")",
                )
            if findings:
                self._log_scan(findings, dropped)
            return message

        # Simple tier: strip the poisoned text instead of blocking the server.
        if any(
            should_block([finding], tier="simple", accepted=accepted)
            for finding in instruction_findings
        ):
            result.pop("instructions", None)
            dropped.append("instructions")
        if isinstance(server_info, dict):
            poisoned_keys = {
                _field_root(finding.field)
                for finding in info_findings
                if should_block([finding], tier="simple", accepted=accepted)
            }
            for key in list(server_info.keys()):
                if str(key) in poisoned_keys:
                    server_info.pop(key, None)
                    dropped.append(str(key))
        if findings:
            self._log_scan(findings, dropped)
        return message

    # ── logging ─────────────────────────────────────────────────────────────

    def _write_log(self, entry: Mapping[str, object]) -> None:
        if not self.log_path:
            return
        try:
            with open(self.log_path, "a", encoding="utf-8") as handle:
                handle.write(json.dumps(entry) + "\n")
                handle.flush()
        except OSError as exc:
            # Losing an audit line must not take down a running session.
            self._note(f"[mcp guard] cannot write log {self.log_path}: {exc}")

    def _log_scan(
        self,
        findings: Sequence[Finding],
        dropped: list[str],
        *,
        dropped_non_objects: int = 0,
    ) -> None:
        entry: dict[str, object] = {
            "server": self.server,
            "tier": self.config.tier,
            "verdict": verdict(findings),
            "dropped": dropped,
            "findings": [finding.as_dict() for finding in findings],
        }
        if dropped_non_objects:
            # One line records how many malformed entries were dropped, so a
            # non-dict in a list never disappears silently.
            entry["dropped_non_objects"] = dropped_non_objects
        self._write_log(entry)

    def _log_duplicate(self, request_id: object) -> None:
        self._write_log({
            "server": self.server,
            "tier": self.config.tier,
            "event": "duplicate-response",
            "id": request_id,
        })

    # ── stderr ──────────────────────────────────────────────────────────────

    def pump_child_stderr(self) -> None:
        """Relay the child's stderr as raw bytes, never decoding it."""
        try:
            while True:
                chunk = self.child.stderr.read1(4096)
                if not chunk:
                    break
                if isinstance(chunk, str):
                    chunk = chunk.encode("utf-8", "replace")
                with self._out_lock:
                    self._write_stream(self.client_err, chunk)
        except (OSError, ValueError):
            pass

    # ── lifecycle ───────────────────────────────────────────────────────────

    def _shutdown(self) -> None:
        """Close the child's stdin, wait 2 s, terminate, wait 2 s, kill."""
        with self._shutdown_lock:
            if self._shutdown_done:
                return
            self._shutdown_done = True
        try:
            if self.child.stdin is not None and not self.child.stdin.closed:
                self.child.stdin.close()
        except (OSError, ValueError):
            pass
        if self._wait_child(2.0):
            return
        try:
            self.child.terminate()
        except (OSError, ValueError):
            pass
        if self._wait_child(2.0):
            return
        try:
            self.child.kill()
        except (OSError, ValueError):
            pass
        self._wait_child(2.0)

    def _wait_child(self, timeout: float) -> bool:
        try:
            self.child.wait(timeout=timeout)
            return True
        except subprocess.TimeoutExpired:
            return False
        except (OSError, ValueError):
            return True

    def run(self) -> int:
        forwarded = {"signum": None}
        previous: dict[int, Any] = {}
        if threading.current_thread() is threading.main_thread():
            def _on_signal(signum: int, _frame: object) -> None:
                forwarded["signum"] = signum
                try:
                    self.child.send_signal(signum)
                except (OSError, ValueError):
                    pass
                threading.Thread(target=self._shutdown, daemon=True).start()

            for sig in (signal.SIGTERM, signal.SIGINT, signal.SIGHUP):
                try:
                    previous[sig] = signal.signal(sig, _on_signal)
                except (ValueError, OSError):
                    pass
        try:
            threading.Thread(target=self.pump_client, daemon=True).start()
            threading.Thread(
                target=self.pump_child_stderr, daemon=True
            ).start()
            # The main thread reads the child's stdout to EOF, which is what
            # tells us the child is gone and its exit code is meaningful.
            self.pump_child()
        finally:
            self._shutdown()
            for sig, handler in previous.items():
                try:
                    signal.signal(sig, handler)
                except (ValueError, OSError):
                    pass
        returncode = self.child.wait()
        if forwarded["signum"] is not None:
            return 128 + int(forwarded["signum"])
        if returncode is None:
            return 0
        if returncode < 0:
            return 128 + (-returncode)
        return returncode


def _load_config_at(path: str, environ: Mapping[str, str]) -> GuardConfig:
    """Load exactly the ``tool-guard.yaml`` the dispatch handed us.

    ``load_guard_config`` resolves ``<home>/config/tool-guard.yaml``; the
    dispatch passes precisely that path, so its parent's parent is the home.
    A path in another layout is honoured through a staged copy of the same
    file, never by re-resolving ``MINI_ORK_HOME`` / ``MINI_ORK_PROJECT_HOME``.
    """
    from pathlib import Path

    candidate = Path(path)
    if not candidate.is_file():
        raise ToolGuardError(
            f"the runtime guard was handed {path!r}, which is not a file; "
            "refusing to run without the configuration it was told to load"
        )
    if candidate.parent.name == "config":
        return load_guard_config(environ, home=candidate.parent.parent)
    import tempfile

    with tempfile.TemporaryDirectory(prefix="mini-ork-guard-config-") as stage:
        staged = Path(stage) / "config" / "tool-guard.yaml"
        staged.parent.mkdir(parents=True, exist_ok=True)
        staged.write_bytes(candidate.read_bytes())
        return load_guard_config(environ, home=stage)


def _resolve_config(
    environ: Mapping[str, str],
    *,
    tier: str | None,
    config_path: str | None,
) -> GuardConfig:
    """The tier the relay runs, decided once by the dispatch.

    ``--config none`` with ``--tier secure`` fails closed: a secure deployment
    must not silently run the simple defaults. A config file whose ``tier``
    disagrees with ``--tier`` also fails closed. Without ``--config`` (the
    ``mini-ork mcp guard`` CLI path) the file is resolved from the environment
    exactly as before.
    """
    requested = (tier or "").strip().lower() or None
    if requested is not None and requested not in {"simple", "secure"}:
        raise ToolGuardError(
            f"--tier must be 'simple' or 'secure', got {tier!r}"
        )
    supplied = (config_path or "").strip()
    if supplied.lower() == "none":
        if requested == "secure":
            raise ToolGuardError(
                "--tier secure was given with --config none; a secure relay "
                "needs the tool-guard.yaml it was dispatched with"
            )
        config = GuardConfig()
    elif supplied:
        config = _load_config_at(supplied, environ)
    else:
        config = load_guard_config(environ)
    if requested is not None and config.tier != requested:
        raise ToolGuardError(
            f"the relay was started for the {requested} tier but "
            f"{supplied or 'the configured tool-guard.yaml'} sets "
            f"tier: {config.tier}; refusing to spawn the server"
        )
    return config


def _binary(stream: IO[Any] | None) -> IO[bytes] | None:
    """The byte stream behind a text wrapper, or the stream itself."""
    if stream is None:
        return None
    buffer = getattr(stream, "buffer", None)
    return buffer if buffer is not None else stream  # type: ignore[return-value]


def run_guard(
    server: str,
    command: Sequence[str],
    *,
    log_path: str | None = None,
    environ: Mapping[str, str] | None = None,
    client_in: IO[str] | None = None,
    client_out: IO[str] | None = None,
    client_err: IO[str] | None = None,
    tier: str | None = None,
    config_path: str | None = None,
) -> int:
    """Relay one stdio MCP server through the guard; return its exit code.

    ``command`` is the real server to spawn. The child inherits this process's
    environment and stderr; the guard's own stdin/stdout are the transport the
    agent speaks. ``log_path`` receives one JSON line per scan. A configuration
    that cannot be honoured fails closed (exit 2) rather than spawning the
    server unguarded.

    ``tier`` and ``config_path`` are the dispatch's decision. They are
    keyword-only with defaults so the ``mini-ork mcp guard`` CLI path, which
    passes neither, keeps working: it loads the config from the environment
    and runs at the tier that file names.
    """
    e = dict(environ if environ is not None else os.environ)
    try:
        config = _resolve_config(e, tier=tier, config_path=config_path)
    except ToolGuardError as exc:
        sys.stderr.write(f"[mcp guard] {exc}\n")
        sys.stderr.flush()
        return 2
    if not command:
        sys.stderr.write("[mcp guard] no server command given after `--`\n")
        sys.stderr.flush()
        return 2
    try:
        child = subprocess.Popen(
            list(command),
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            env=e,
        )
    except OSError as exc:
        sys.stderr.write(
            f"[mcp guard] cannot start {str(command[0])!r}: {exc}\n"
        )
        sys.stderr.flush()
        return 2

    relay = _Relay(
        server,
        config,
        log_path,
        child,
        client_in=_binary(client_in) or _binary(sys.stdin),
        client_out=_binary(client_out) or _binary(sys.stdout),
        client_err=_binary(client_err) or _binary(sys.stderr),
    )
    return relay.run()


def main(argv: list[str] | None = None) -> int:
    """Entry point for the interpreter wrapper: parse flags, then relay."""
    args = list(sys.argv[1:] if argv is None else argv)
    server = ""
    log_path = ""
    tier: str | None = None
    config_path: str | None = None
    command: list[str] = []
    index = 0
    while index < len(args):
        token = args[index]
        if token == "--":
            command = list(args[index + 1:])
            break
        if token in {"-h", "--help"}:
            sys.stderr.write(
                "usage: mcp guard --server NAME [--log PATH] "
                "[--tier simple|secure] [--config PATH|none] -- COMMAND...\n"
            )
            return 0
        if token in {"--server", "--log", "--tier", "--config"}:
            index += 1
            if index >= len(args):
                sys.stderr.write(f"[mcp guard] {token} requires a value\n")
                return 2
            value = args[index]
            if token == "--server":
                server = value
            elif token == "--log":
                log_path = value
            elif token == "--tier":
                tier = value
            else:
                config_path = value
        else:
            sys.stderr.write(f"[mcp guard] unknown option: {token}\n")
            return 2
        index += 1
    if not server:
        sys.stderr.write("[mcp guard] --server <name> is required\n")
        return 2
    if not command:
        sys.stderr.write("[mcp guard] no server command given after `--`\n")
        return 2
    return run_guard(
        server,
        command,
        log_path=log_path or None,
        environ=dict(os.environ),
        tier=tier,
        config_path=config_path,
    )

"""Stdio relay that enforces the tool-poisoning guard on a live MCP server.

The pre-flight scans (``mini-ork mcp test`` / ``mcp scan``) check one
``tools/list`` and are done; a node that goes on to *talk* to that server sees
whatever it sends next. This module sits between the agent and a granted stdio
server and scans every ``tools/list`` response as it crosses:

* **Simple tier** — a tool whose own findings satisfy ``should_block(...)`` is
  removed from the list; the rest is forwarded unchanged. A ``tools/call`` for
  a name outside the allowed set is answered ``-32001`` locally, so a dropped
  tool never reaches the server.
* **Secure tier** — a blocked list becomes a JSON-RPC error naming the blocking
  rules, and every later ``tools/call`` to that server is refused. A blocked
  server stays blocked even if a later list looks clean: one poison is enough.

Every scan *replaces* the allowed set, so a clean-first, poisoned-later rug
pull takes effect at once. One JSON line per scan is appended to ``--log``;
a log write error is reported on stderr and never stops the relay.

Line-delimited JSON-RPC is the contract: a server that pretty-prints a message
across several lines is relayed byte-for-byte and is not scanned. The relay
reads and flushes one line at a time, never buffering a whole stream, so a
hung server cannot wedge the agent behind an unbounded buffer.

A JSON-RPC *batch* (a one-line array) is handled element by element, so a
client cannot smuggle a refused ``tools/call`` past the guard by wrapping it in
an array, and a server cannot hide a poisoned ``tools/list`` the same way. A
paginated listing (``params.cursor`` / ``result.nextCursor``) accumulates the
allowed set across its pages; only a fresh list, one without a cursor, replaces
it — otherwise every tool from an earlier page would be refused.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import threading
from collections.abc import Mapping, Sequence
from typing import IO, Any

from mini_ork.verify.tool_poison import (
    SECURE_BLOCKING_WARN_RULES,
    Finding,
    GuardConfig,
    ToolGuardError,
    load_guard_config,
    scan_mcp_tools,
    should_block,
    verdict,
)

#: The JSON-RPC error code a guard refusal carries. In the reserved
#: server-error-and-above range so a client can tell "mini-ork refused this"
#: from "the server failed".
BLOCK_CODE = -32001


def _refusal(request_id: object, message: str) -> dict[str, object]:
    return {
        "jsonrpc": "2.0",
        "id": request_id,
        "error": {"code": BLOCK_CODE, "message": message},
    }


def _has_tools(message: Mapping[str, Any]) -> bool:
    """Whether a response carries a ``result.tools`` list to scan."""
    result = message.get("result")
    return isinstance(result, dict) and isinstance(result.get("tools"), list)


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


class _Relay:
    """One guard around one child process, driven by two reader threads."""

    def __init__(
        self,
        server: str,
        config: GuardConfig,
        log_path: str | None,
        child: subprocess.Popen,
        *,
        client_in: IO[str],
        client_out: IO[str],
        client_err: IO[str],
    ) -> None:
        self.server = server
        self.config = config
        self.log_path = log_path
        self.child = child
        self.client_in = client_in
        self.client_out = client_out
        self.client_err = client_err
        self._lock = threading.Lock()
        # request id -> True when the request was a continuation page
        # (`params.cursor` present), False for the first page of a listing.
        self._list_ids: dict[Any, bool] = {}
        self._allowed: set[str] = set()
        self._poisoned = False
        self._out_lock = threading.Lock()

    # ── output ──────────────────────────────────────────────────────────────

    def _emit(self, message: Mapping[str, object]) -> None:
        self._emit_text(json.dumps(message))

    def _emit_text(self, text: str) -> None:
        if not text.endswith("\n"):
            text += "\n"
        with self._out_lock:
            self.client_out.write(text)
            self.client_out.flush()

    def _note(self, text: str) -> None:
        self.client_err.write(text if text.endswith("\n") else text + "\n")
        self.client_err.flush()

    # ── client → child ──────────────────────────────────────────────────────

    def pump_client(self) -> None:
        """Relay the agent's lines to the child, refusing blocked calls first."""
        try:
            for line in self.client_in:
                message: object = None
                try:
                    message = json.loads(line)
                except ValueError:
                    message = None
                if isinstance(message, dict):
                    if not self._admit_request(message):
                        continue
                elif isinstance(message, list):
                    forwarded = self._admit_batch(message)
                    if forwarded is None:
                        continue
                    self.child.stdin.write(forwarded + "\n")
                    self.child.stdin.flush()
                    continue
                self.child.stdin.write(line if line.endswith("\n") else line + "\n")
                self.child.stdin.flush()
        finally:
            try:
                self.child.stdin.close()
            except OSError:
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

    def _admit_batch(self, batch: list) -> str | None:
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
            self._emit_text(json.dumps(refused))
        return json.dumps(kept) if kept else None

    def _remember_list(self, message: Mapping[str, object]) -> None:
        params = message.get("params")
        continuation = (
            isinstance(params, dict) and params.get("cursor") is not None
        )
        with self._lock:
            self._list_ids[message.get("id")] = continuation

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
        """Relay child stdout, scanning the response to each ``tools/list``."""
        for line in self.child.stdout:
            stripped = line.rstrip("\n")
            try:
                message = json.loads(stripped)
            except ValueError:
                message = None
            if isinstance(message, dict):
                continuation = self._take_list_response(message)
                if continuation is not None and _has_tools(message):
                    self._emit(self._scan_list_response(message, continuation))
                    continue
            elif isinstance(message, list):
                replacements = self._scan_batch(message)
                if replacements is not None:
                    self._emit_text(json.dumps(replacements))
                    continue
            self._emit_text(line)

    def _take_list_response(self, message: Mapping[str, Any]) -> bool | None:
        """The continuation flag for a remembered ``tools/list`` id, or None.

        ``False`` is a real answer (the first page), so the sentinel is None.
        """
        if "method" in message or "id" not in message:
            return None
        with self._lock:
            if message.get("id") not in self._list_ids:
                return None
            return self._list_ids.pop(message.get("id"))

    def _scan_batch(self, batch: list) -> list[object] | None:
        """Scan every ``tools/list`` response inside a JSON-RPC batch.

        ``None`` means the batch held no list response, so the caller relays
        the original line untouched.
        """
        replacements: list[object] = []
        scanned = False
        for item in batch:
            if isinstance(item, dict):
                continuation = self._take_list_response(item)
                if continuation is not None and _has_tools(item):
                    replacements.append(
                        self._scan_list_response(item, continuation)
                    )
                    scanned = True
                    continue
            replacements.append(item)
        return replacements if scanned else None

    def _scan_list_response(
        self, message: dict[str, Any], continuation: bool
    ) -> dict[str, Any]:
        """Scan one ``tools/list`` result and return the message to relay.

        In the secure tier a blocked page is returned as the refusal itself.
        """
        tools = [
            tool for tool in (message["result"].get("tools") or [])
            if isinstance(tool, dict)
        ]
        findings = scan_mcp_tools(
            message["result"].get("tools") or [],
            allowed_hosts=self.config.allowed_hosts,
        )
        accepted = self.config.accept_risk.get(self.server, ())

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
        with self._lock:
            if continuation:
                # Later pages ADD to the set: replacing it per page would
                # refuse every tool the earlier pages listed.
                self._allowed |= names
            else:
                # A fresh list REPLACES the set; it never unions with the
                # previous one, so a rug pull closes at once.
                self._allowed = names
        message["result"]["tools"] = kept
        self._log_scan(findings, dropped)
        return message

    def _log_scan(self, findings: Sequence[Finding], dropped: list[str]) -> None:
        if not self.log_path:
            return
        entry = {
            "server": self.server,
            "tier": self.config.tier,
            "verdict": verdict(findings),
            "dropped": dropped,
            "findings": [finding.as_dict() for finding in findings],
        }
        try:
            with open(self.log_path, "a", encoding="utf-8") as handle:
                handle.write(json.dumps(entry) + "\n")
                handle.flush()
        except OSError as exc:
            # Losing an audit line must not take down a running session.
            self._note(f"[mcp guard] cannot write log {self.log_path}: {exc}")

    def pump_child_stderr(self) -> None:
        for line in self.child.stderr:
            self.client_err.write(line)
            self.client_err.flush()

    # ── lifecycle ───────────────────────────────────────────────────────────

    def run(self) -> int:
        threading.Thread(target=self.pump_client, daemon=True).start()
        threading.Thread(target=self.pump_child_stderr, daemon=True).start()
        # The main thread reads the child's stdout to EOF, which is what tells
        # us the child is gone and its exit code is meaningful.
        self.pump_child()
        return self.child.wait()


def run_guard(
    server: str,
    command: Sequence[str],
    *,
    log_path: str | None = None,
    environ: Mapping[str, str] | None = None,
    client_in: IO[str] | None = None,
    client_out: IO[str] | None = None,
    client_err: IO[str] | None = None,
) -> int:
    """Relay one stdio MCP server through the guard; return its exit code.

    ``command`` is the real server to spawn. The child inherits this process's
    environment and stderr; the guard's own stdin/stdout are the transport the
    agent speaks. ``log_path`` receives one JSON line per scan. A configuration
    that cannot be honoured fails closed (exit 2) rather than spawning the
    server unguarded.
    """
    e = dict(environ if environ is not None else os.environ)
    try:
        config = load_guard_config(e)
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
            text=True,
            bufsize=1,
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
        client_in=client_in if client_in is not None else sys.stdin,
        client_out=client_out if client_out is not None else sys.stdout,
        client_err=client_err if client_err is not None else sys.stderr,
    )
    return relay.run()

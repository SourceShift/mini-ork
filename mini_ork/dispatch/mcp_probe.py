"""Probe a registered MCP stdio server: handshake, list its tools, optionally call one.

``mini-ork mcp test <name>`` exists so an operator can see what a tool does
*before* granting it to a node. It resolves the registry entry exactly the way
``mcp launch`` does (so ``${NAME}`` placeholders expand through the vault),
spawns the server, speaks the MCP handshake, and reads ``tools/list`` — then,
with ``--tool``, performs one ``tools/call`` and prints the result.

The child is killed on every exit path: success, a garbage handshake, a timeout.
A leaked child would hold a loopback port and outlive the test that spawned it.

Protocol is newline-delimited JSON-RPC 2.0 over the child's stdio; stdout is
protocol only, so anything else there is a handshake failure rather than data.
"""

from __future__ import annotations

import json
import os
import queue
import shutil
import subprocess
import threading
import time
from collections.abc import Mapping
from contextlib import suppress
from typing import Any

_PROTOCOL_VERSION = "2024-11-05"


class McpProbeError(RuntimeError):
    """The probe could not complete; ``exit_code`` is what ``mcp test`` returns."""

    def __init__(self, message: str, *, exit_code: int = 1) -> None:
        super().__init__(message)
        self.exit_code = exit_code


def _command_and_env(argv_or_entry: Any) -> tuple[list[str], dict[str, str]]:
    """Turn ``argv`` or a CLI-shaped registry entry into ``(argv, child_env)``."""
    if isinstance(argv_or_entry, (list, tuple)):
        return [str(part) for part in argv_or_entry], dict(os.environ)
    if isinstance(argv_or_entry, Mapping):
        if str(argv_or_entry.get("type") or "").lower() in {"http", "sse"} or argv_or_entry.get("url"):
            raise McpProbeError("mcp test supports stdio servers", exit_code=2)
        command = str(argv_or_entry.get("command") or "").strip()
        if not command:
            raise McpProbeError("the registry entry declares no stdio command", exit_code=2)
        raw_args = argv_or_entry.get("args")
        args = [str(part) for part in raw_args] if isinstance(raw_args, list) else []
        child_env = dict(os.environ)
        entry_env = argv_or_entry.get("env")
        if isinstance(entry_env, Mapping):
            child_env.update({str(key): str(value) for key, value in entry_env.items()})
        return [command, *args], child_env
    raise McpProbeError("mcp test needs an argv list or a stdio registry entry", exit_code=2)


def _resolve_executable(command: str, child_env: dict[str, str]) -> str:
    executable = shutil.which(command, path=child_env.get("PATH"))
    if executable is None:
        raise McpProbeError(
            f"{command!r} is not on PATH; cannot start the MCP server", exit_code=2
        )
    return executable


class _Child:
    """A spawned stdio server plus threads draining its two output pipes."""

    def __init__(self, argv: list[str], env: dict[str, str]) -> None:
        try:
            self.proc = subprocess.Popen(
                argv,
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                bufsize=1,
                env=env,
            )
        except OSError as exc:
            raise McpProbeError(f"cannot start the MCP server: {exc}", exit_code=2) from exc
        self.lines: queue.Queue[str | None] = queue.Queue()
        self.stderr: list[str] = []
        self._threads = [
            threading.Thread(target=self._pump, args=(self.proc.stdout, self.lines), daemon=True),
            threading.Thread(target=self._pump, args=(self.proc.stderr, self.stderr), daemon=True),
        ]
        for thread in self._threads:
            thread.start()

    @staticmethod
    def _pump(stream: Any, sink: Any) -> None:
        try:
            for line in stream or []:
                if isinstance(sink, list):
                    sink.append(line)
                else:
                    sink.put(line)
        except (OSError, ValueError):
            # The pipe was closed underneath us during teardown. The finally
            # block still signals EOF, so the reader sees a clean end.
            pass
        finally:
            if not isinstance(sink, list):
                sink.put(None)

    def send(self, message: dict[str, Any]) -> None:
        try:
            self.proc.stdin.write(json.dumps(message) + "\n")
            self.proc.stdin.flush()
        except (BrokenPipeError, OSError) as exc:
            raise McpProbeError(
                "the MCP server closed stdin before the handshake completed", exit_code=1
            ) from exc

    def read_message(self, timeout: float) -> dict[str, Any]:
        while True:
            try:
                line = self.lines.get(timeout=timeout)
            except queue.Empty as exc:
                raise McpProbeError(
                    f"no protocol response from the MCP server within {timeout}s", exit_code=1
                ) from exc
            if line is None:
                raise McpProbeError(
                    "the MCP server closed stdout before replying", exit_code=1
                )
            text = line.strip()
            if not text:
                continue
            try:
                message = json.loads(text)
            except ValueError as exc:
                raise McpProbeError(
                    f"the MCP server wrote non-JSON to stdout: {text[:120]!r}", exit_code=1
                ) from exc
            if not isinstance(message, dict):
                raise McpProbeError(
                    f"the MCP server wrote a non-object to stdout: {text[:120]!r}", exit_code=1
                )
            return message

    def request(
        self, message: dict[str, Any], request_id: int, timeout: float
    ) -> dict[str, Any]:
        self.send(message)
        # One deadline for the whole request. Applying ``timeout`` to each line
        # lets a server that keeps emitting notifications (valid JSON, no
        # matching id) keep the probe alive indefinitely.
        deadline = time.monotonic() + timeout
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise McpProbeError(
                    f"no response to request id {request_id} within {timeout}s",
                    exit_code=1,
                )
            reply = self.read_message(remaining)
            if reply.get("id") == request_id:
                return reply

    def stop(self) -> None:
        with suppress(OSError, ValueError):
            if self.proc.stdin is not None:
                self.proc.stdin.close()
        if self.proc.poll() is None:
            self.proc.terminate()
            try:
                self.proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                self.proc.kill()
                with suppress(subprocess.TimeoutExpired):
                    self.proc.wait(timeout=5)
        else:
            with suppress(subprocess.TimeoutExpired):
                self.proc.wait(timeout=5)
        # The pumps below are daemon threads blocked in read() on the same
        # buffered streams this method closes. Closing under a blocked reader
        # races interpreter shutdown: CPython then finalises a BufferedReader
        # whose lock a daemon thread still holds and aborts
        # ("_enter_buffered_busy ... at interpreter shutdown", SIGABRT -6,
        # observed once in CI as the chatty-server flake). The child is dead,
        # so the pipes are at EOF: join the pumps first, then close.
        for thread in self._threads:
            thread.join(timeout=5)
        for stream in (self.proc.stdout, self.proc.stderr):
            if stream is not None:
                with suppress(OSError, ValueError):
                    stream.close()


def _normalise_call(call: Any) -> tuple[str, dict[str, Any]] | None:
    if call is None:
        return None
    if isinstance(call, Mapping):
        name = str(call.get("name") or "").strip()
        if not name:
            raise McpProbeError("call=... needs a tool name", exit_code=2)
        arguments = call.get("arguments") or {}
        if not isinstance(arguments, Mapping):
            raise McpProbeError("call arguments must be an object", exit_code=2)
        return name, dict(arguments)
    raise McpProbeError("call=... must be a mapping with 'name' and 'arguments'", exit_code=2)


def probe_server(
    argv_or_entry: Any,
    *,
    call: Any = None,
    timeout: float = 30,
) -> dict[str, Any]:
    """Handshake with a stdio MCP server, list its tools, optionally call one.

    ``argv_or_entry`` is either an argv list (starting with the executable) or a
    CLI-shaped registry entry (``command``/``args``/``env``). Returns a dict with
    ``serverInfo``, ``tools`` (each listed tool as the full definition the server
    sent — name, description, ``inputSchema`` and anything else — so the
    tool-poisoning scan can walk nested schema strings) and, when ``call`` is
    given, the raw ``tools/call`` result under ``call``.

    Raises ``McpProbeError`` when the server is not stdio, cannot be spawned, or
    fails the handshake; ``exit_code`` carries 2 for configuration errors and
    1 for a failed probe.
    """
    argv, child_env = _command_and_env(argv_or_entry)
    if not argv:
        raise McpProbeError("mcp test needs a command to run", exit_code=2)
    executable = _resolve_executable(argv[0], child_env)
    spawn = [executable, *argv[1:]]
    requested = _normalise_call(call)

    child = _Child(spawn, child_env)
    try:
        reply = child.request(
            {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "initialize",
                "params": {
                    "protocolVersion": _PROTOCOL_VERSION,
                    "capabilities": {},
                    "clientInfo": {"name": "mini-ork-mcp-test", "version": "1"},
                },
            },
            1,
            timeout,
        )
        if "error" in reply:
            raise McpProbeError(f"initialize failed: {reply['error']}", exit_code=1)
        result = reply.get("result") or {}
        server_info = result.get("serverInfo") if isinstance(result, dict) else None

        child.send({"jsonrpc": "2.0", "method": "notifications/initialized"})
        listed = child.request(
            {"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}}, 2, timeout
        )
        if "error" in listed:
            raise McpProbeError(f"tools/list failed: {listed['error']}", exit_code=1)
        listed_result = listed.get("result") or {}
        tools = listed_result.get("tools") if isinstance(listed_result, dict) else None
        if not isinstance(tools, list):
            raise McpProbeError("tools/list returned no tools list", exit_code=1)

        call_result: dict[str, Any] | None = None
        if requested is not None:
            name, arguments = requested
            if name not in {str(tool.get("name")) for tool in tools if isinstance(tool, dict)}:
                raise McpProbeError(f"unknown tool {name!r}", exit_code=1)
            called = child.request(
                {
                    "jsonrpc": "2.0",
                    "id": 3,
                    "method": "tools/call",
                    "params": {"name": name, "arguments": arguments},
                },
                3,
                timeout,
            )
            if "error" in called:
                raise McpProbeError(f"tools/call failed: {called['error']}", exit_code=1)
            call_result = called.get("result") or {}
    finally:
        child.stop()

    return {
        "serverInfo": server_info,
        "tools": [
            # Keep the whole definition so the scan can walk nested schema
            # strings, but coerce the top-level name/description to text: a
            # poisoner that ships them as non-strings (``"description": ["…"]``)
            # must still be scanned, not skipped by the scanner's str checks.
            {**tool,
             "name": str(tool.get("name")),
             "description": str(tool.get("description") or "")}
            for tool in tools
            if isinstance(tool, dict)
        ],
        "call": call_result,
    }

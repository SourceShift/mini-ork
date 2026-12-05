"""Deterministic PreToolUse edit guard for claude-CLI node sessions (VF-K5).

Refuses three kinds of edit before they land -- sealed-path writes,
syntax-regressing writes, and test-weakening edits -- so a broken turn is
caught at the tool call instead of after the implementer finishes. No model
is involved. The post-hoc verifiers stay authoritative, so the guard fails
open on its own errors and lands in shadow mode by default.

Reads one Claude Code PreToolUse payload on stdin and exits 0 (no objection)
or 2 (block, reason on stderr under ``MO_EDIT_GUARD=enforce``).
"""
from __future__ import annotations

import json
import os
import re
import sys
import time
from typing import IO, Any, Mapping

MODE_ENV = "MO_EDIT_GUARD"
LOG_NAME = "edit-guard.jsonl"
TEST_FILE_RE = re.compile(r"(^|/)(tests?/|test_[^/]*\.py$|[^/]*_test\.py$)")
SKIP_MARK_RE = re.compile(
    r"pytest\.skip\(|@pytest\.mark\.(skip|xfail)\b|@unittest\.skip|unittest\.skip\("
)
TEST_DEF_RE = re.compile(r"^\s*(async\s+)?def\s+test_\w*\s*\(", re.M)

_ENFORCE_VALUES = frozenset({"1", "enforce", "on", "true"})
_OFF_VALUES = frozenset({"0", "off", "false", "no"})
_TOOLS = frozenset({"Write", "Edit", "MultiEdit"})
_UNREADABLE = object()


def mode(environ: Mapping[str, str] | None = None) -> str:
    """``shadow`` (default) / ``enforce`` / ``off`` from ``MO_EDIT_GUARD``."""
    env = os.environ if environ is None else environ
    value = (env.get(MODE_ENV) or "").strip()
    if value in _ENFORCE_VALUES:
        return "enforce"
    if value in _OFF_VALUES:
        return "off"
    return "shadow"


def _apply_edit(text: str, edit: Mapping[str, Any]) -> str | None:
    """Apply one ``{old_string, new_string, replace_all?}`` edit to ``text``."""
    old = edit.get("old_string")
    new = edit.get("new_string")
    if not isinstance(old, str) or not isinstance(new, str):
        return None
    if old not in text:
        return None
    if edit.get("replace_all"):
        return text.replace(old, new)
    return text.replace(old, new, 1)


def post_content(
    tool_name: str, tool_input: Mapping[str, Any], pre: str | None
) -> str | None:
    """The file text after the tool call, or ``None`` when it cannot be known."""
    if tool_name == "Write":
        content = tool_input.get("content")
        return content if isinstance(content, str) else None
    if tool_name == "Edit":
        return _apply_edit(pre or "", tool_input)
    if tool_name == "MultiEdit":
        text = pre or ""
        edits = tool_input.get("edits")
        if not isinstance(edits, list):
            return None
        for edit in edits:
            if not isinstance(edit, Mapping):
                return None
            applied = _apply_edit(text, edit)
            if applied is None:
                return None
            text = applied
        return text
    return None


def _sealed_findings(path: str, run_dir: str) -> list[dict[str, str]]:
    resolved = os.path.realpath(os.path.abspath(path))
    checks_dir = os.path.realpath(
        os.path.join(os.path.abspath(run_dir), "independent-checks")
    )
    if resolved == checks_dir or resolved.startswith(checks_dir + os.sep):
        return [{"rule": "sealed-path", "detail": f"sealed check path: {resolved}"}]
    if ".git" in resolved.split(os.sep):
        return [{"rule": "sealed-path", "detail": f".git path: {resolved}"}]
    return []


def _compile_error(source: str) -> BaseException | None:
    try:
        compile(source, "<edit-guard>", "exec")
    except (SyntaxError, ValueError) as exc:
        return exc
    return None


def _json_load_error(source: str) -> str | None:
    try:
        json.loads(source)
    except ValueError as exc:
        return str(exc)
    return None


def _syntax_findings(
    path: str, pre: str | None, post: str | None
) -> list[dict[str, str]]:
    """Flag a file that compiled (or was new) before the edit and is broken after."""
    if post is None:
        return []
    name = os.path.basename(path) or path
    suffix = os.path.splitext(path)[1].lower()
    if suffix == ".py":
        # Baseline subtraction: a file already broken before the edit is never
        # flagged, so the guard cannot trap a repair in a broken file.
        if pre is not None and _compile_error(pre) is not None:
            return []
        error = _compile_error(post)
        if error is None:
            return []
        lineno = getattr(error, "lineno", None) or 0
        message = error.msg if isinstance(error, SyntaxError) else str(error)
        return [{"rule": "syntax-regression", "detail": f"{name}:{lineno}: {message}"}]
    if suffix == ".json":
        if pre is not None and _json_load_error(pre) is not None:
            return []
        error = _json_load_error(post)
        if error is None:
            return []
        return [{"rule": "syntax-regression", "detail": f"{name}: {error}"}]
    return []


def _weakening_findings(
    path: str, pre: str | None, post: str | None, env: Mapping[str, str]
) -> list[dict[str, str]]:
    """Flag added skip marks or removed test defs in an existing test file."""
    if pre is None or post is None:
        return []
    if (env.get("MO_ALLOW_TEST_CHANGES") or "").strip() == "1":
        return []
    if not TEST_FILE_RE.search(path.replace("\\", "/")):
        return []
    findings: list[dict[str, str]] = []
    pre_skips = len(SKIP_MARK_RE.findall(pre))
    post_skips = len(SKIP_MARK_RE.findall(post))
    if post_skips > pre_skips:
        findings.append(
            {
                "rule": "test-weakening",
                "detail": f"SKIP_MARK_RE count increased: {pre_skips} -> {post_skips}",
            }
        )
    pre_defs = len(TEST_DEF_RE.findall(pre))
    post_defs = len(TEST_DEF_RE.findall(post))
    if post_defs < pre_defs:
        findings.append(
            {
                "rule": "test-weakening",
                "detail": f"TEST_DEF_RE count decreased: {pre_defs} -> {post_defs}",
            }
        )
    return findings


def check(
    path: str,
    pre: str | None,
    post: str | None,
    *,
    run_dir: str,
    environ: Mapping[str, str] | None = None,
) -> list[dict[str, str]]:
    """Return the guard findings for this edit; ``[]`` means no objection."""
    env = os.environ if environ is None else environ
    path = os.fspath(path)
    findings: list[dict[str, str]] = []
    findings.extend(_sealed_findings(path, run_dir))
    findings.extend(_syntax_findings(path, pre, post))
    findings.extend(_weakening_findings(path, pre, post, env))
    return findings


def _now() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


def _append_row(run_dir: str, row: Mapping[str, Any]) -> None:
    os.makedirs(run_dir, exist_ok=True)
    with open(os.path.join(run_dir, LOG_NAME), "a", encoding="utf-8") as fh:
        fh.write(json.dumps(row, sort_keys=True) + "\n")


def _read_pre(path: str) -> str | None | object:
    """The pre-edit text, ``None`` for a missing file, or ``_UNREADABLE``."""
    if not os.path.exists(path):
        return None
    if not os.path.isfile(path):
        return _UNREADABLE
    try:
        with open(path, encoding="utf-8") as fh:
            return fh.read()
    except (OSError, UnicodeDecodeError):
        return _UNREADABLE


def _run_hook(stdin: IO[str], env: Mapping[str, str]) -> int:
    run_dir = (env.get("MINI_ORK_RUN_DIR") or "").strip()
    if not run_dir:
        return 0
    guard_mode = mode(env)
    if guard_mode == "off":
        return 0

    try:
        raw = stdin.read()
    except Exception:  # noqa: BLE001 — an unreadable stdin means no opinion
        return 0
    if isinstance(raw, bytes):
        raw = raw.decode("utf-8", "replace")
    try:
        payload = json.loads(raw)
    except (ValueError, TypeError):
        return 0
    if not isinstance(payload, dict):
        return 0

    tool = payload.get("tool_name")
    if tool not in _TOOLS:
        return 0
    tool_input = payload.get("tool_input")
    if not isinstance(tool_input, dict):
        return 0
    file_path = tool_input.get("file_path")
    if not isinstance(file_path, str) or not file_path:
        return 0

    path = os.path.abspath(os.path.expanduser(file_path))
    pre = _read_pre(path)
    if pre is _UNREADABLE:
        return 0
    post = post_content(str(tool), tool_input, pre if isinstance(pre, str) else None)
    if post is None:
        return 0

    findings = check(
        path, pre if isinstance(pre, str) else None, post, run_dir=run_dir, environ=env
    )
    if not findings:
        return 0

    decision = "blocked" if guard_mode == "enforce" else "would_block"
    for finding in findings:
        _append_row(
            run_dir,
            {
                "ts": _now(),
                "tool": tool,
                "path": path,
                "rule": finding["rule"],
                "detail": finding["detail"],
                "mode": guard_mode,
                "decision": decision,
            },
        )
    if guard_mode == "enforce":
        for finding in findings:
            print(
                f"mini-ork edit guard: {finding['rule']}: {finding['detail']}",
                file=sys.stderr,
            )
        return 2
    return 0


def main(
    stdin: IO[str] | None = None, environ: Mapping[str, str] | None = None
) -> int:
    """Hook entrypoint: 0 = no objection, 2 = block (enforce only)."""
    env = os.environ if environ is None else environ
    try:
        return _run_hook(sys.stdin if stdin is None else stdin, env)
    except Exception as exc:  # noqa: BLE001 — the guard fails open by design
        run_dir = (env.get("MINI_ORK_RUN_DIR") or "").strip()
        if run_dir:
            try:
                _append_row(
                    run_dir,
                    {
                        "ts": _now(),
                        "rule": "guard-error",
                        "detail": f"{type(exc).__name__}: {exc}",
                    },
                )
            except Exception:  # noqa: BLE001 — an unwritable log cannot block a turn
                return 0
        return 0


if __name__ == "__main__":
    raise SystemExit(main())

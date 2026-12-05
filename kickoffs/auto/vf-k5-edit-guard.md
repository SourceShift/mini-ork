# VF-K5: an edit-time guard for node sessions (deterministic PreToolUse hook)

## Goal

mini-ork's guards against broken or test-weakening edits run AFTER the
implementer finishes (the code-fix test verifier's test-weakening guard, the
typecheck and fallbacks verifiers). Each violation therefore costs a whole
implementer round (retry edges allow 2) before anyone says no. SWE-agent rejects
an edit that adds new fatal syntax errors at the moment it is made (15.0% →
18.0% resolved on SWE-bench Lite); tdd-guard blocks edits from a Claude Code
PreToolUse hook.

Every claude-CLI node session already loads `config/agent-claude-settings.json`
(see `claude_isolation_args` in `mini_ork/dispatch/providers.py`), which already
registers a PreToolUse hook for `Bash`. This change adds a deterministic
PreToolUse hook for `Edit|Write|MultiEdit` that refuses three kinds of edit
before they land. No model decides anything. It is a spend-saver, not a verdict
source: the post-hoc guards stay authoritative, so the hook fails OPEN on its
own errors and lands in **shadow** by default.

Source: `docs/research/2026-12-05-verification-oss-comparison.md`, R9.

All paths are relative to the repository root. Execute the workflow exactly; do
not research and do not add lens or drafter nodes.

## Hook protocol (Claude Code)

The hook receives one JSON object on stdin with `tool_name` and `tool_input`.
`Write` carries `{file_path, content}`; `Edit` carries `{file_path, old_string,
new_string, replace_all?}`; `MultiEdit` carries `{file_path, edits: [{old_string,
new_string, replace_all?}, …]}`. Exit `0` = no objection. Exit `2` = block; the
text written to stderr is shown to the model as the reason.

## Mechanism (exact spec)

### 1. `mini_ork/verify/edit_guard.py` (new)

Standard library only. Start with `from __future__ import annotations`. Runnable
as `python3 -m mini_ork.verify.edit_guard` (reads stdin, exits 0 or 2).

```python
MODE_ENV = "MO_EDIT_GUARD"            # shadow (default) | 1/enforce | 0/off
LOG_NAME = "edit-guard.jsonl"         # under $MINI_ORK_RUN_DIR
TEST_FILE_RE = re.compile(r"(^|/)(tests?/|test_[^/]*\.py$|[^/]*_test\.py$)")
SKIP_MARK_RE = re.compile(
    r"pytest\.skip\(|@pytest\.mark\.(skip|xfail)\b|@unittest\.skip|unittest\.skip\("
)
TEST_DEF_RE = re.compile(r"^\s*(async\s+)?def\s+test_\w*\s*\(", re.M)
```

- `mode(environ=None)`: unset/blank → `shadow`; `1`/`enforce`/`on`/`true` →
  `enforce`; `0`/`off`/`false`/`no` → `off`; anything else → `shadow`.
- `post_content(tool_name, tool_input, pre: str | None) -> str | None` — the
  file text after the edit. `Write` → `content`. `Edit` → apply to `pre or ""`
  (first occurrence, or all with `replace_all`). `MultiEdit` → apply each edit in
  order. If an `old_string` is not found, return `None` (the tool itself will
  fail; the guard has no opinion).
- `check(path, pre, post, *, run_dir, environ=None) -> list[dict]` — findings,
  each `{"rule": …, "detail": …}`:
  1. `sealed-path` — the resolved absolute `path` lies under
     `<run_dir>/independent-checks/`, or contains a `.git` path segment.
  2. `syntax-regression` — `.py`: `compile(pre)` succeeds (or `pre is None`, a
     new file) and `compile(post)` raises `SyntaxError` → detail
     `"<file>:<lineno>: <msg>"`. `.json`: `json.loads(pre)` succeeds (or new
     file) and `json.loads(post)` fails. A file that was already broken before
     the edit is never flagged (baseline subtraction).
  3. `test-weakening` — only for an EXISTING file (`pre is not None`) matching
     `TEST_FILE_RE`, and only when `MO_ALLOW_TEST_CHANGES` is not `1`: the count
     of `SKIP_MARK_RE` matches increases, or the count of `TEST_DEF_RE` matches
     decreases. Detail names which count moved.
- `main(stdin=sys.stdin, environ=None) -> int`:
  - no `MINI_ORK_RUN_DIR`, mode `off`, unparsable stdin, a `tool_name` other
    than `Write`/`Edit`/`MultiEdit`, or a missing `file_path` → return 0 and
    write nothing.
  - Resolve `file_path` (relative paths against the hook's cwd), read `pre`
    (missing file → `None`; unreadable → no opinion, return 0), compute `post`,
    run `check`.
  - Every finding appends one JSON line to `<run_dir>/edit-guard.jsonl`:
    `{"ts", "tool", "path", "rule", "detail", "mode", "decision"}` where
    `decision` is `"blocked"` under enforce and `"would_block"` under shadow.
  - enforce with findings → print `"mini-ork edit guard: <rule>: <detail>"`
    (one line per finding) to stderr and return 2. Otherwise return 0.
  - ANY unexpected exception → append `{"rule": "guard-error", "detail":
    "<ExcType>: <msg>"}` to the log when possible and return 0 (fail open).

### 2. `config/agent-claude-settings.json` — register the hook

Add a second entry to `hooks.PreToolUse` (keep the existing `Bash` entry exactly
as it is, first):

- `"matcher": "Edit|Write|MultiEdit"`, one `type: command` hook whose command
  runs the module only inside a mini-ork run and is a silent no-op elsewhere.
  Before writing it, determine from `mini_ork/dispatch/providers.py` (the env
  given to the claude child process) which of `MINI_ORK_ENGINE_ROOT` /
  `MINI_ORK_ROOT` actually reaches the node session, and use that to put the
  engine on `PYTHONPATH`. The command must exit 0 and consume stdin when
  `MINI_ORK_RUN_DIR` or the engine root is unset, mirroring the existing Bash
  hook's `cat >/dev/null` fallback, e.g.
  `if [ -n "${MINI_ORK_RUN_DIR:-}" ] && [ -n "${ROOT}" ]; then PYTHONPATH=… exec python3 -m mini_ork.verify.edit_guard; fi; cat >/dev/null`.
- `"timeout": 10`.

### 3. Tests

- `tests/unit/test_verify_edit_guard_py.py` (new): `post_content` for all three
  tools including `replace_all` and a missing `old_string`; each rule's positive
  and negative cases (new `.py` file with a syntax error IS flagged; an
  already-broken file is NOT; JSON; skip-mark increase; test-def decrease;
  `MO_ALLOW_TEST_CHANGES=1` disables `test-weakening`; `.git/` and
  `independent-checks/` paths); `main` exit codes and log rows for enforce,
  shadow and off; no `MINI_ORK_RUN_DIR` → 0 and no log; a forced internal
  exception → 0 and a `guard-error` row.
- `tests/unit/test_agent_session_isolation.py`: ADD one test asserting the
  settings file has a PreToolUse entry whose matcher covers `Edit`, `Write` and
  `MultiEdit` and whose command mentions `mini_ork.verify.edit_guard`. Do not
  change existing tests.

### 4. `tests/integration/test_edit_guard_smoke.py` (new) — the smoke test

End to end through the REAL command string, no claude CLI, no model: load
`config/agent-claude-settings.json`, take the new hook's `command`, and run it
with `subprocess.run(["bash", "-c", command], input=<json>, env=…)` where the
env sets `MINI_ORK_RUN_DIR=<tmp>/run`, the engine-root variable to the repo
root, and `MO_EDIT_GUARD=enforce`:

- a `Write` of `def f(:` over an existing valid `<tmp>/work/m.py` → exit 2,
  stderr contains `syntax-regression`, one `blocked` row in the log;
- a valid `Edit` on the same file → exit 0, no new row;
- an `Edit` adding `@pytest.mark.skip` to `<tmp>/work/tests/test_m.py` → exit 2,
  `test-weakening`;
- the same broken `Write` with `MO_EDIT_GUARD` unset → exit 0 and a
  `would_block` row;
- the same broken `Write` with `MINI_ORK_RUN_DIR` unset → exit 0, no log file.

## Files in scope (touch ONLY these)

- `mini_ork/verify/edit_guard.py` (new)
- `config/agent-claude-settings.json`
- `tests/unit/test_verify_edit_guard_py.py` (new)
- `tests/unit/test_agent_session_isolation.py`
- `tests/integration/test_edit_guard_smoke.py` (new)

Do NOT touch `mini_ork/dispatch/providers.py` (read it only),
`hooks/scope-enforce.sh`, `recipes/code-fix/verifiers/test.py`, any recipe, or any
doc.

## Verification commands

- `python3 -m pytest -q -p no:cacheprovider tests/unit/test_verify_edit_guard_py.py tests/unit/test_agent_session_isolation.py`
- `python3 -m pytest -q -p no:cacheprovider tests/integration/test_edit_guard_smoke.py`
- `python3 -m ruff check --select F,E9 mini_ork/verify/edit_guard.py tests/unit/test_verify_edit_guard_py.py tests/unit/test_agent_session_isolation.py tests/integration/test_edit_guard_smoke.py`
- `python3 -c "import json; json.load(open('config/agent-claude-settings.json'))"`

## Done when

1. Inside a mini-ork run, an edit that turns a compiling `.py`/`.json` file into
   a broken one, touches a sealed check or `.git/`, or adds skip marks / removes
   test functions in an existing test file is recorded, and blocked (exit 2 with
   a reason) under `MO_EDIT_GUARD=enforce`.
2. Shadow is the default: it records `would_block` and never blocks.
3. Outside a run, with the guard off, or on any internal error, the hook is a
   silent exit 0.
4. The smoke passes through the real command string from the settings file.
5. All four verification commands exit 0 and no existing test changed.

## Rules

Edit files directly; do not emit unified diffs. When the spec and your
preference disagree, the spec wins.

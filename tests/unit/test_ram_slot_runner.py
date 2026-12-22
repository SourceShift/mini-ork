"""Hermetic tests for ``mini_ork.verify.pm.run_with_ram_slot``.

ram-sentinel reports a DENIED or KILLED jest run on the suite's captured
output, never on the exit code (a ``pnpm test`` wrapper rewrites jest's 75/143
to 1). These tests drive the helper with ``python -c`` children that print the
markers depending on an attempt counter in a temp file, and a fake ``sleep``/
``clock`` so nothing waits on the wall clock.
"""
from __future__ import annotations

import inspect
import json
import os
import shlex
import sys
import textwrap
import time

import pytest

from mini_ork.verify.pm import run_with_ram_slot

PY = sys.executable

DENIED = """
print("[ram-slot] DENIED: jest in researcher (server/jest.config.js, full suite)")
print("RAM_SLOT_RETRY_AFTER={retry_after}")
print("RAM_SLOT_TICKET=T-9")
sys.exit(1)
"""

KILLED = """
print("[ram-slot] KILLED: jest in researcher used 12.6 GB (limit 12 GB) ...")
print("RAM_SLOT_KILLED=overrun")
print("RAM_SLOT_SUGGESTED_ARGS=--maxWorkers=2 --workerIdleMemoryLimit=1G --logHeapUsage")
sys.exit(1)
"""

PRELUDE = """
import os, sys
counter = sys.argv[1]
n = int(open(counter).read()) if os.path.exists(counter) else 0
n += 1
open(counter, "w").write(str(n))
"""


def _child(tmp_path, body):
    path = tmp_path / "child.py"
    path.write_text(PRELUDE + body)
    return str(path)


def _cmd(child, counter):
    return f"{shlex.quote(PY)} {shlex.quote(child)} {shlex.quote(counter)}"


def _indented(block):
    return textwrap.indent(block.strip("\n"), "    ") + "\n"


def _fake_sleep_clock():
    calls = []
    now = [1000.0]

    def sleep(n):
        calls.append(n)
        now[0] += n

    def clock():
        return now[0]

    return calls, sleep, clock


@pytest.fixture(autouse=True)
def _clean_slot_env(monkeypatch):
    monkeypatch.delenv("MO_RAM_SLOT_WAIT_BUDGET_S", raising=False)
    monkeypatch.delenv("RAM_SLOT_EXTRA_ARGS", raising=False)


def test_signature_is_keyword_only_and_injectable():
    sig = inspect.signature(run_with_ram_slot)
    names = list(sig.parameters)
    assert names[:2] == ["cmd", "log"]
    assert set(names[2:]) == {"cwd", "env", "shell", "budget_s", "sleep", "clock"}
    for name in names[2:]:
        assert sig.parameters[name].kind is inspect.Parameter.KEYWORD_ONLY
    assert sig.parameters["shell"].default is True
    assert sig.parameters["sleep"].default is time.sleep
    assert sig.parameters["clock"].default is time.monotonic


def test_no_markers_single_attempt_compatibility(tmp_path):
    counter = str(tmp_path / "attempts")
    child = _child(tmp_path, '\nprint("suite ok")\nsys.exit(0)\n')
    log = str(tmp_path / "suite.log")
    calls, sleep, clock = _fake_sleep_clock()

    rc, slot = run_with_ram_slot(_cmd(child, counter), log, sleep=sleep, clock=clock)

    assert rc == 0
    assert slot == {}
    assert open(counter).read() == "1"
    assert not os.path.exists(log + ".ram-slot.jsonl")
    assert calls == []


def test_denied_waits_and_retries(tmp_path):
    counter = str(tmp_path / "attempts")
    body = (
        f"\nif n <= 2:\n{_indented(DENIED.format(retry_after=5))}"
        'print("suite ok")\nsys.exit(0)\n'
    )
    child = _child(tmp_path, body)
    log = str(tmp_path / "suite.log")
    calls, sleep, clock = _fake_sleep_clock()

    rc, slot = run_with_ram_slot(_cmd(child, counter), log, sleep=sleep, clock=clock)

    assert rc == 0
    assert slot["waits"] == 2
    assert slot["killed"] == 0
    assert slot["slot_kind"] == ""
    assert slot["waited_s"] == pytest.approx(10.0)
    assert calls == [5, 5]
    assert slot["events_path"] == log + ".ram-slot.jsonl"
    events = [json.loads(x) for x in open(slot["events_path"]).read().splitlines()]
    assert len(events) == 2
    for event in events:
        assert event["event"] == "denied"
        assert event["retry_after_s"] == 5
        assert event["ticket"] == "T-9"
        assert event["rc"] == 1
        assert "ts" in event


def test_killed_rerun_once_with_extra_args_and_env_copy(tmp_path):
    counter = str(tmp_path / "attempts")
    body = (
        f"\nif n == 1:\n{_indented(KILLED)}"
        'print("EXTRA:" + os.environ.get("RAM_SLOT_EXTRA_ARGS", "<unset>"))\n'
        "sys.exit(0)\n"
    )
    child = _child(tmp_path, body)
    log = str(tmp_path / "suite.log")
    env = {"MINI_ORK_SPEC_MARK": "1"}
    calls, sleep, clock = _fake_sleep_clock()

    rc, slot = run_with_ram_slot(
        _cmd(child, counter), log, env=env, sleep=sleep, clock=clock
    )

    assert rc == 0
    assert slot["killed"] == 1
    assert slot["slot_kind"] == ""
    assert slot["waits"] == 0
    suggested = "--maxWorkers=2 --workerIdleMemoryLimit=1G --logHeapUsage"
    assert slot["extra_args"] == suggested
    assert f"EXTRA:{suggested}" in open(log, errors="replace").read()
    assert env == {"MINI_ORK_SPEC_MARK": "1"}
    events = [json.loads(x) for x in open(slot["events_path"]).read().splitlines()]
    assert [e["event"] for e in events] == ["killed"]
    assert open(counter).read() == "2"


def test_killed_twice_is_infra(tmp_path):
    counter = str(tmp_path / "attempts")
    child = _child(tmp_path, f"\n{KILLED}\n")
    log = str(tmp_path / "suite.log")
    calls, sleep, clock = _fake_sleep_clock()

    rc, slot = run_with_ram_slot(_cmd(child, counter), log, sleep=sleep, clock=clock)

    assert rc == 1
    assert slot["killed"] == 2
    assert slot["slot_kind"] == "infra"
    assert calls == []
    assert open(counter).read() == "2"


def test_denied_over_budget_is_infra_without_oversleep(tmp_path):
    counter = str(tmp_path / "attempts")
    body = (
        f"\nif n == 1:\n{_indented(DENIED.format(retry_after=45))}"
        'print("suite ok")\nsys.exit(0)\n'
    )
    child = _child(tmp_path, body)
    log = str(tmp_path / "suite.log")
    calls, sleep, clock = _fake_sleep_clock()

    rc, slot = run_with_ram_slot(
        _cmd(child, counter), log, budget_s=10, sleep=sleep, clock=clock
    )

    assert slot["slot_kind"] == "infra"
    assert open(counter).read() == "1"
    assert all(n <= 10 for n in calls)
    assert slot["waited_s"] == pytest.approx(sum(calls))


def test_wrapper_rewriting_exit_code_still_detected(tmp_path):
    counter = str(tmp_path / "attempts")
    body = (
        f"\nif n <= 2:\n{_indented(DENIED.format(retry_after=5))}"
        'print("suite ok")\nsys.exit(0)\n'
    )
    child = _child(tmp_path, body)
    log = str(tmp_path / "suite.log")
    inner = f"{_cmd(child, counter)}; exit 1"
    cmd = f"sh -c {shlex.quote(inner)}"
    calls, sleep, clock = _fake_sleep_clock()

    rc, slot = run_with_ram_slot(cmd, log, sleep=sleep, clock=clock)

    assert rc == 1
    assert slot["waits"] == 2
    assert slot["slot_kind"] == ""


@pytest.mark.parametrize("bad", ["banana", "-5", "0"])
def test_malformed_budget_falls_back_to_600(tmp_path, monkeypatch, bad):
    monkeypatch.setenv("MO_RAM_SLOT_WAIT_BUDGET_S", bad)
    counter_a = str(tmp_path / "attempts_a")
    body_a = (
        f"\nif n == 1:\n{_indented(DENIED.format(retry_after=600))}"
        'print("suite ok")\nsys.exit(0)\n'
    )
    child_a = _child(tmp_path, body_a)
    log_a = str(tmp_path / "a.log")
    calls, sleep, clock = _fake_sleep_clock()

    rc, slot = run_with_ram_slot(
        _cmd(child_a, counter_a), log_a, sleep=sleep, clock=clock
    )

    # 600 <= fallback budget: the wait happens and the retry succeeds.
    assert rc == 0
    assert slot["waits"] == 1
    assert slot["slot_kind"] == ""
    assert calls == [600]

    counter_b = str(tmp_path / "attempts_b")
    body_b = (
        f"\nif n == 1:\n{_indented(DENIED.format(retry_after=601))}"
        'print("suite ok")\nsys.exit(0)\n'
    )
    child_b = _child(tmp_path, body_b)
    log_b = str(tmp_path / "b.log")
    calls_b, sleep_b, clock_b = _fake_sleep_clock()

    rc_b, slot_b = run_with_ram_slot(
        _cmd(child_b, counter_b), log_b, sleep=sleep_b, clock=clock_b
    )

    # 601 > 600.0 fallback: stop as infra without a second attempt.
    assert slot_b["slot_kind"] == "infra"
    assert calls_b == []


def test_hard_cap_50_attempts(tmp_path):
    counter = str(tmp_path / "attempts")
    child = _child(tmp_path, f"\n{DENIED.format(retry_after=1)}\n")
    log = str(tmp_path / "suite.log")
    calls, sleep, clock = _fake_sleep_clock()

    rc, slot = run_with_ram_slot(_cmd(child, counter), log, sleep=sleep, clock=clock)

    assert open(counter).read() == "50"
    assert isinstance(rc, int)
    assert rc == 1


def test_spawn_oserror_returns_rc_minus_1_never_raises(tmp_path):
    log = str(tmp_path / "suite.log")
    calls, sleep, clock = _fake_sleep_clock()

    rc, slot = run_with_ram_slot(
        ["/nonexistent/program/that/cannot/spawn"],
        log,
        shell=False,
        sleep=sleep,
        clock=clock,
    )

    assert rc == -1
    assert slot == {}
    assert calls == []


def test_markers_must_be_line_anchored(tmp_path):
    counter = str(tmp_path / "attempts")
    body = (
        '\nprint("noise before RAM_SLOT_RETRY_AFTER=45 and '
        'RAM_SLOT_KILLED=overrun mid-line RAM_SLOT_TICKET=T-9 tail")\nsys.exit(1)\n'
    )
    child = _child(tmp_path, body)
    log = str(tmp_path / "suite.log")
    calls, sleep, clock = _fake_sleep_clock()

    rc, slot = run_with_ram_slot(_cmd(child, counter), log, sleep=sleep, clock=clock)

    assert rc == 1
    assert slot == {}
    assert open(counter).read() == "1"
    assert not os.path.exists(log + ".ram-slot.jsonl")

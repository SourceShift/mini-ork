"""Re-entry serves A2A continuation: `mini-ork resume --reenter` + detached spawn.

Three seams are exercised here, all hermetic — nothing spawns a real process,
no run directory is mutated outside a tmp path, and no model is called:

* ``mini_ork.cli.resume`` — the ``--reenter`` flag, its profile gate and its
  conflict rules (Done When 1-3);
* ``mini_ork.web.control.spawn_detached`` and ``launch_run`` — the extracted
  detached-spawn helper and the unchanged ``launch_run`` contract (Done When 4);
* ``mini_ork.web.routes.a2a._resume`` — the new default that spawns
  ``resume <run_id> --reenter`` instead of ``board_cmd._act_retry`` (Done When
  5-6).

``subprocess.Popen`` is monkeypatched with a recorder, so argv/env/cwd and
``start_new_session`` are asserted without a fork.
"""

from __future__ import annotations

import json
import re
import subprocess
import sys
from pathlib import Path

import pytest

import mini_ork.cli.resume as resume_mod
import mini_ork.web.control as control_mod

_FAKE_PID = 515151


class _PopenRecorder:
    """Stands in for ``subprocess.Popen``, capturing every call."""

    def __init__(self, error: Exception | None = None) -> None:
        self.calls: list[dict] = []
        self._error = error

    def __call__(self, args, **kwargs):
        self.calls.append({"args": list(args), "kwargs": kwargs})
        if self._error is not None:
            raise self._error
        return type("Proc", (), {"pid": _FAKE_PID})()


@pytest.fixture
def recorded_popen(monkeypatch):
    rec = _PopenRecorder()
    monkeypatch.setattr(subprocess, "Popen", rec)
    return rec


def _engine_root(monkeypatch) -> Path:
    monkeypatch.delenv("MINI_ORK_ROOT", raising=False)
    return control_mod._mini_ork_root()


# ── Done When 1-2: the --reenter flag ────────────────────────────────────────


def _make_run(tmp_path, profile):
    home = tmp_path / "home"
    run_id = "run-1781000000-12345"
    run_dir = home / "runs" / run_id
    run_dir.mkdir(parents=True)
    if profile is not None:
        (run_dir / "run_profile.json").write_text(
            json.dumps(profile), encoding="utf-8"
        )
    return home, run_id


class _ReenterSpy:
    def __init__(self, rcs=()):
        self.calls = []
        self._rcs = list(rcs)

    def __call__(self, *args, **kwargs):
        self.calls.append((args, kwargs))
        return self._rcs.pop(0) if self._rcs else 0


def test_reenter_calls_lifecycle_once_and_returns_its_rc(tmp_path, monkeypatch):
    home, run_id = _make_run(
        tmp_path,
        {
            "profile_status": "ready",
            "answers": {"What scope?": "everything"},
            "recipe": "code-fix",
            "kickoff_path": "/tmp/kickoff.md",
        },
    )
    monkeypatch.setenv("MINI_ORK_HOME", str(home))
    spy = _ReenterSpy([0, 3])
    monkeypatch.setattr(resume_mod, "_reenter_lifecycle", spy)

    assert resume_mod.main([run_id, "--reenter"]) == 0
    assert resume_mod.main([run_id, "--reenter"]) == 3
    assert len(spy.calls) == 2  # exactly once per invocation
    args, _kwargs = spy.calls[0]
    assert args[0] == run_id


@pytest.mark.parametrize(
    "profile",
    [
        {"profile_status": "needs_answers", "answers": {"q": "a"}},
        {"profile_status": "ready", "answers": {}},
        {"profile_status": "ready"},
        None,
    ],
    ids=["needs-answers", "empty-answers", "absent-answers", "no-profile-file"],
)
def test_reenter_rejects_unanswered_profile(tmp_path, monkeypatch, capsys, profile):
    home, run_id = _make_run(tmp_path, profile)
    monkeypatch.setenv("MINI_ORK_HOME", str(home))
    spy = _ReenterSpy([0])
    monkeypatch.setattr(resume_mod, "_reenter_lifecycle", spy)

    assert resume_mod.main([run_id, "--reenter"]) == 1
    captured = capsys.readouterr()
    assert f"cannot reenter {run_id}: profile is not answered" in (
        captured.out + captured.err
    )
    assert spy.calls == []


def test_reenter_with_answer_exits_2(tmp_path, monkeypatch):
    home, run_id = _make_run(
        tmp_path, {"profile_status": "ready", "answers": {"q": "a"}}
    )
    monkeypatch.setenv("MINI_ORK_HOME", str(home))
    spy = _ReenterSpy([0])
    monkeypatch.setattr(resume_mod, "_reenter_lifecycle", spy)

    assert resume_mod.main([run_id, "--reenter", "--answer", "ask-1=text"]) == 2
    assert spy.calls == []


def test_reenter_with_no_restart_exits_2(tmp_path, monkeypatch):
    home, run_id = _make_run(
        tmp_path, {"profile_status": "ready", "answers": {"q": "a"}}
    )
    monkeypatch.setenv("MINI_ORK_HOME", str(home))
    spy = _ReenterSpy([0])
    monkeypatch.setattr(resume_mod, "_reenter_lifecycle", spy)

    assert resume_mod.main([run_id, "--reenter", "--no-restart"]) == 2
    assert spy.calls == []


def test_usage_text_gains_the_reenter_flag(capsys):
    assert resume_mod.main(["--help"]) == 0
    out = capsys.readouterr().out
    assert "--reenter" in out
    assert "--answer" in out
    assert "--no-restart" in out


def test_no_restart_alone_keeps_today_behaviour(tmp_path, monkeypatch):
    home, run_id = _make_run(
        tmp_path, {"profile_status": "ready", "answers": {"q": "a"}}
    )
    monkeypatch.setenv("MINI_ORK_HOME", str(home))
    spy = _ReenterSpy([0])
    monkeypatch.setattr(resume_mod, "_reenter_lifecycle", spy)

    # No sentinel, no budget marker: the "already running?" warning path, rc 0.
    assert resume_mod.main([run_id, "--no-restart"]) == 0
    assert spy.calls == []


# ── Done When 4: spawn_detached + unchanged launch_run ───────────────────────


def test_spawn_detached_pins_env_and_detaches(
    tmp_path, monkeypatch, recorded_popen
):
    home = tmp_path / "srv-home"
    home.mkdir()
    log_path = home / "logs" / "child.log"
    log_path.parent.mkdir()
    root = _engine_root(monkeypatch)
    monkeypatch.setenv("MINI_ORK_VENV_ACTIVE", "1")
    argv = [sys.executable, "-c", "pass"]

    result = control_mod.spawn_detached(argv, home, log_path)

    assert result.get("ok") is True
    assert result.get("pid") == _FAKE_PID
    assert len(recorded_popen.calls) == 1
    call = recorded_popen.calls[0]
    assert call["args"] == argv
    env = call["kwargs"]["env"]
    assert env["MINI_ORK_HOME"] == str(home)
    assert env["MINI_ORK_DB"] == str(home / "state.db")
    assert env["MINI_ORK_PROJECT_HOME"] == str(home)
    assert env["MINI_ORK_ROOT"] == str(root)
    assert "MINI_ORK_VENV_ACTIVE" not in env
    assert call["kwargs"]["cwd"] == str(root)
    assert call["kwargs"]["start_new_session"] is True
    assert call["kwargs"]["stdin"] is subprocess.DEVNULL
    assert getattr(call["kwargs"].get("stdout"), "name", None) == str(log_path)


def test_spawn_detached_returns_error_when_popen_fails(tmp_path, monkeypatch):
    home = tmp_path / "srv-home"
    home.mkdir()
    log_path = home / "logs" / "child.log"
    log_path.parent.mkdir()
    monkeypatch.setattr(
        subprocess, "Popen", _PopenRecorder(error=OSError("spawn refused"))
    )

    result = control_mod.spawn_detached(
        [sys.executable, "-c", "pass"], home, log_path
    )

    assert result.get("ok") is False
    assert result.get("error")


def test_launch_run_spawns_same_argv_and_env_as_before(
    tmp_path, monkeypatch, recorded_popen
):
    root = _engine_root(monkeypatch)
    home = tmp_path / "srv-home"
    monkeypatch.setenv("MINI_ORK_VENV_ACTIVE", "1")

    result = control_mod.launch_run(
        home, "code-fix", "# Kickoff\n\nbody", run_id="run-9"
    )

    assert set(result) == {
        "ok",
        "run_id",
        "recipe",
        "pid",
        "blocked_premium",
        "kickoff_path",
        "log_path",
    }
    assert result["ok"] is True
    assert result["run_id"] == "run-9"
    assert result["recipe"] == "code-fix"
    assert result["pid"] == _FAKE_PID
    assert result["blocked_premium"] == []
    kickoff_path = Path(result["kickoff_path"])
    assert kickoff_path.read_text(encoding="utf-8") == "# Kickoff\n\nbody"

    assert len(recorded_popen.calls) == 1
    call = recorded_popen.calls[0]
    assert call["args"] == [
        sys.executable,
        str(root / "bin" / "mini-ork"),
        "run",
        "code-fix",
        str(kickoff_path),
    ]
    env = call["kwargs"]["env"]
    assert env["MINI_ORK_RUN_ID"] == "run-9"
    assert env["MINI_ORK_HOME"] == str(home)
    assert env["MINI_ORK_DB"] == str(home / "state.db")
    assert env["MINI_ORK_PROJECT_HOME"] == str(home)
    assert env["MINI_ORK_ROOT"] == str(root)
    assert "MINI_ORK_VENV_ACTIVE" not in env
    assert call["kwargs"]["cwd"] == str(root)
    assert call["kwargs"]["start_new_session"] is True
    assert call["kwargs"]["stdin"] is subprocess.DEVNULL
    assert getattr(call["kwargs"].get("stdout"), "name", None) == result["log_path"]


def test_launch_run_routes_the_spawn_through_spawn_detached(tmp_path, monkeypatch):
    home = tmp_path / "srv-home"
    calls: list[dict] = []

    def fake_spawn(argv, home_arg, log_path, extra_env=None):
        calls.append(
            {
                "argv": list(argv),
                "home": home_arg,
                "log_path": log_path,
                "extra_env": extra_env,
            }
        )
        return {"ok": True, "pid": 777}

    monkeypatch.setattr(control_mod, "spawn_detached", fake_spawn)

    result = control_mod.launch_run(home, "code-fix", "# k", run_id="run-10")

    assert calls, "launch_run did not route the spawn through spawn_detached"
    assert result["ok"] is True
    assert result["pid"] == 777
    assert result["run_id"] == "run-10"
    assert result["recipe"] == "code-fix"

    calls.clear()
    bad = control_mod.launch_run(home, "not/allowed", "# k", run_id="run-11")
    assert bad.get("ok") is False
    assert bad.get("error")
    assert calls == []


# ── Done When 5-6: the A2A _resume default ───────────────────────────────────


def test_resume_default_spawns_reenter_detached(tmp_path, monkeypatch, recorded_popen):
    from mini_ork.cli import board_cmd
    from mini_ork.web.routes import a2a as a2a_mod

    root = _engine_root(monkeypatch)
    home = tmp_path / "a2a-home"
    # A run reached A2A through launch_run, so runs-inbox/ already exists.
    (home / "runs-inbox").mkdir(parents=True)
    run_id = "run-1781000000-abc"

    def _boom(*args, **kwargs):
        pytest.fail("the A2A _resume default called board_cmd._act_retry")

    monkeypatch.setattr(board_cmd, "_act_retry", _boom)

    result = a2a_mod._resume(home, run_id)

    assert result.get("ok") is True
    assert result.get("pid") == _FAKE_PID
    assert len(recorded_popen.calls) == 1
    call = recorded_popen.calls[0]
    assert call["args"] == [
        sys.executable,
        str(root / "bin" / "mini-ork"),
        "resume",
        run_id,
        "--reenter",
    ]
    env = call["kwargs"]["env"]
    assert env["MINI_ORK_HOME"] == str(home)
    assert env["MINI_ORK_DB"] == str(home / "state.db")
    log_name = getattr(call["kwargs"].get("stdout"), "name", "")
    assert re.fullmatch(
        re.escape(str(home))
        + r"/runs-inbox/"
        + re.escape(run_id)
        + r"\.continue-\d+\.log",
        log_name,
    ), f"log path {log_name!r} is not <home>/runs-inbox/<run_id>.continue-<ts>.log"
    assert call["kwargs"]["start_new_session"] is True


def test_resume_default_spawn_failure_reports_error(tmp_path, monkeypatch):
    from mini_ork.web.routes import a2a as a2a_mod

    home = tmp_path / "a2a-home"
    (home / "runs-inbox").mkdir(parents=True)
    monkeypatch.setattr(
        subprocess, "Popen", _PopenRecorder(error=OSError("cannot fork"))
    )

    result = a2a_mod._resume(home, "run-1781000000-abc")

    assert result.get("ok") is False
    assert result.get("error")


def test_a2a_route_module_no_longer_references_act_retry():
    from mini_ork.web.routes import a2a as a2a_mod

    source = Path(a2a_mod.__file__).read_text(encoding="utf-8")
    assert "_act_retry" not in source

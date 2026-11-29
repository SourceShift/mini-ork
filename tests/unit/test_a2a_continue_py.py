"""Continuation of an A2A task that is waiting for input.

``SendMessage`` carrying ``message.taskId`` answers the pending profile
questions, saves them through the board's own ``save_answers`` path, resumes the
run through the ``_resume`` seam, records a text-free event on the task entry
and returns the task WORKING.

Every test is hermetic: a throwaway home holds a real task-store entry and
``run_profile.json`` on disk, while the request seams (``_save_answers``,
``_resume``, ``_run_row``, ``_launch``) are monkeypatched — so no run is
launched, no model is called and no credentials are needed.
"""

from __future__ import annotations

import json
import logging
from datetime import datetime
from pathlib import Path

import pytest

from mini_ork import apikeys
from mini_ork.a2a import config as config_mod
from mini_ork.a2a import protocol, store
from mini_ork.web.routes import a2a as a2a_mod

KEY_ID = "key-continue"
SKILL = "code-fix"


class _Env:
    """One hermetic home wired for a continuation probe."""

    def __init__(
        self,
        monkeypatch,
        tmp_path,
        *,
        run_id: str = "run-c-1",
        questions: tuple[str, ...] = ("What language?",),
        profile_status: str = "needs_answers",
        entry_key_id: str | None = KEY_ID,
        cancel_requested: bool = False,
        row_status: str = "failed",
        resume_result: dict | None = None,
    ) -> None:
        self.home = tmp_path / "home"
        self.home.mkdir()
        self.run_id = run_id
        self.questions = list(questions)

        run_dir = self.home / "runs" / run_id
        run_dir.mkdir(parents=True, exist_ok=True)
        (run_dir / "run_profile.json").write_text(
            json.dumps(
                {
                    "profile_status": profile_status,
                    "human_questions": self.questions,
                    "confidence": 0.1,
                },
                indent=2,
            ),
            encoding="utf-8",
        )
        if entry_key_id is not None:
            store.put_entry(
                self.home,
                run_id,
                {
                    "key_id": entry_key_id,
                    "context_id": f"ctx-{run_id}",
                    "skill": SKILL,
                    "created_at": protocol.now_iso(),
                    "cancel_requested": cancel_requested,
                },
            )

        self.saves: list[tuple] = []
        self.resumes: list[tuple] = []
        self.launches: list[tuple] = []

        def fake_save_answers(home, run_id, answers_by_text):
            self.saves.append((home, run_id, dict(answers_by_text)))
            return {"ok": True}

        def fake_resume(home, run_id):
            self.resumes.append((home, run_id))
            return dict(resume_result) if resume_result is not None else {"ok": True}

        def fake_launch(home, recipe, kickoff):
            self.launches.append((home, recipe, kickoff))
            return {"ok": True, "run_id": "fresh-run"}

        monkeypatch.setattr(a2a_mod, "_save_answers", fake_save_answers)
        monkeypatch.setattr(a2a_mod, "_resume", fake_resume)
        monkeypatch.setattr(a2a_mod, "_launch", fake_launch)

        status = row_status

        def fake_run_row(home, run_id):
            return {
                "id": run_id,
                "status": status,
                "verdict": None,
                "cost_usd": 0.0,
                "duration_ms": 0,
                "artifact_hash": None,
            }

        monkeypatch.setattr(a2a_mod, "_run_row", fake_run_row)

    def check(self) -> apikeys.KeyCheck:
        return apikeys.KeyCheck(
            ok=True, key_id=KEY_ID, label="continue", scopes=("*",), reason="ok"
        )

    def cfg(self) -> config_mod.A2AConfig:
        return config_mod.A2AConfig(
            enabled=True,
            tier="simple",
            skills=(SKILL,),
            public_url=None,
            max_kickoff_bytes=65536,
        )

    def send_params(self, params: dict, version: str = "1.0") -> dict:
        return a2a_mod._handle_send(self.home, self.cfg(), self.check(), params, version)

    def send(self, message: dict, version: str = "1.0") -> dict:
        return self.send_params({"message": message}, version)


def _expect_error(env: _Env, params: dict, version: str = "1.0"):
    with pytest.raises(protocol.ProtocolError) as excinfo:
        env.send_params(params, version)
    return excinfo.value


def _pending_from_data(data):
    if isinstance(data, dict):
        data = data.get("questions")
    if not isinstance(data, list):
        return None
    pairs = [
        (item.get("id"), item.get("text")) for item in data if isinstance(item, dict)
    ]
    return pairs or None


def _answer_events(node) -> list[dict]:
    events: list[dict] = []
    if isinstance(node, dict):
        if "at" in node and "questions" in node:
            events.append(node)
        for value in node.values():
            events.extend(_answer_events(value))
    elif isinstance(node, list):
        for value in node:
            events.extend(_answer_events(value))
    return events


# ── Done When 1: one question, plain text ────────────────────────────────────


def test_one_question_plain_text_resumes(tmp_path, monkeypatch, caplog):
    env = _Env(monkeypatch, tmp_path)
    answer = "py311, and stay terse"
    with caplog.at_level(logging.DEBUG, logger=a2a_mod.__name__):
        result = env.send({"taskId": env.run_id, "parts": [{"text": answer}]})

    assert len(env.saves) == 1
    home_arg, run_arg, saved = env.saves[0]
    assert Path(home_arg) == env.home
    assert run_arg == env.run_id
    # Saved keyed by question TEXT, never by qN.
    assert saved == {"What language?": answer}
    assert len(env.resumes) == 1
    assert Path(env.resumes[0][0]) == env.home
    assert env.resumes[0][1] == env.run_id
    assert env.launches == []

    task = result["task"]
    assert task["id"] == env.run_id
    assert task["status"]["state"] == protocol.TASK_STATE_WORKING
    assert task["contextId"] == f"ctx-{env.run_id}"
    # The answer text is never logged.
    assert answer not in caplog.text


# ── Done When 2: two questions, map by id ────────────────────────────────────


def test_two_questions_map_by_id(tmp_path, monkeypatch):
    env = _Env(
        monkeypatch, tmp_path, questions=("What language?", "Where is the repo?")
    )
    result = env.send(
        {
            "taskId": env.run_id,
            "parts": [{"text": "ignored when a map is given"}],
            "metadata": {"answers": {"q1": "alpha", "q2": "beta"}},
        }
    )

    assert len(env.saves) == 1
    saved = env.saves[0][2]
    assert saved == {"What language?": "alpha", "Where is the repo?": "beta"}
    assert "q1" not in saved and "q2" not in saved
    assert len(env.resumes) == 1
    assert result["task"]["status"]["state"] == protocol.TASK_STATE_WORKING


def test_two_questions_map_by_text(tmp_path, monkeypatch):
    env = _Env(
        monkeypatch, tmp_path, questions=("What language?", "Where is the repo?")
    )
    env.send(
        {
            "taskId": env.run_id,
            "parts": [],
            "metadata": {"answers": {"What language?": "alpha",
                                     "Where is the repo?": "beta"}},
        }
    )
    assert env.saves[0][2] == {
        "What language?": "alpha",
        "Where is the repo?": "beta",
    }


def test_answers_map_at_params_level(tmp_path, monkeypatch):
    env = _Env(monkeypatch, tmp_path)
    env.send_params(
        {
            "message": {"taskId": env.run_id, "parts": [{"text": "x"}]},
            "metadata": {"answers": {"q1": "alpha"}},
        }
    )
    assert env.saves[0][2] == {"What language?": "alpha"}


# ── Done When 2/3: several without map, unknown key, blank ───────────────────


def test_several_questions_without_map_refuses(tmp_path, monkeypatch):
    env = _Env(
        monkeypatch, tmp_path, questions=("What language?", "Where is the repo?")
    )
    err = _expect_error(
        env, {"message": {"taskId": env.run_id, "parts": [{"text": "just pick one"}]}}
    )
    assert err.code == protocol.INVALID_PARAMS
    assert "several questions are pending" in err.message
    pairs = _pending_from_data(getattr(err, "data", None))
    assert pairs is not None
    assert {pid for pid, _ in pairs} == {"q1", "q2"}
    assert {text for _, text in pairs} == {"What language?", "Where is the repo?"}
    assert env.saves == []
    assert env.resumes == []


def test_unknown_answer_key_refused(tmp_path, monkeypatch):
    env = _Env(monkeypatch, tmp_path)
    err = _expect_error(
        env,
        {
            "message": {"taskId": env.run_id, "parts": [{"text": "x"}]},
            "metadata": {"answers": {"What is your quest?": "the grail"}},
        },
    )
    assert err.code == protocol.INVALID_PARAMS
    pairs = _pending_from_data(getattr(err, "data", None))
    assert pairs is not None
    assert ("q1", "What language?") in pairs
    assert env.saves == []
    assert env.resumes == []


@pytest.mark.parametrize(
    "message",
    [
        {"parts": [{"text": "   "}]},
        {"parts": [{"text": "filled"}], "metadata": {"answers": {"What language?": ""}}},
        {"parts": [{"text": "filled"}], "metadata": {"answers": {"q1": "   "}}},
    ],
    ids=["blank-joined-text", "blank-map-value", "blank-map-value-by-id"],
)
def test_blank_answer_refused(tmp_path, monkeypatch, message):
    env = _Env(monkeypatch, tmp_path)
    err = _expect_error(env, {"message": {"taskId": env.run_id, **message}})
    assert err.code == protocol.INVALID_PARAMS
    assert env.saves == []
    assert env.resumes == []


# ── Done When 4: any non-input state is -32004 naming the state ──────────────


@pytest.mark.parametrize(
    "row_status,profile_status,cancel_requested,expected_state",
    [
        ("executing", "needs_answers", False, protocol.TASK_STATE_WORKING),
        ("published", "needs_answers", False, protocol.TASK_STATE_COMPLETED),
        ("failed", "ready", False, protocol.TASK_STATE_FAILED),
        ("failed", "ready", True, protocol.TASK_STATE_CANCELED),
    ],
    ids=["working", "completed", "failed", "canceled"],
)
def test_not_input_required_state_rejected(
    tmp_path, monkeypatch, row_status, profile_status, cancel_requested,
    expected_state,
):
    env = _Env(
        monkeypatch,
        tmp_path,
        profile_status=profile_status,
        cancel_requested=cancel_requested,
        row_status=row_status,
    )
    err = _expect_error(
        env, {"message": {"taskId": env.run_id, "parts": [{"text": "an answer"}]}}
    )
    assert err.code == protocol.UNSUPPORTED_OPERATION
    assert "not waiting for input" in err.message
    assert expected_state in err.message
    assert env.run_id in err.message
    assert env.saves == []
    assert env.resumes == []


# ── Done When 5: foreign / missing task ──────────────────────────────────────


@pytest.mark.parametrize("mode", ["foreign", "missing"])
def test_foreign_or_missing_task_rejected(tmp_path, monkeypatch, mode):
    if mode == "foreign":
        env = _Env(monkeypatch, tmp_path, entry_key_id="key-someone-else")
    else:
        env = _Env(monkeypatch, tmp_path, entry_key_id=None, run_id="never-launched")
    err = _expect_error(
        env, {"message": {"taskId": env.run_id, "parts": [{"text": "an answer"}]}}
    )
    assert err.code == protocol.TASK_NOT_FOUND
    assert env.saves == []
    assert env.resumes == []


# ── Done When 6: resume failure keeps the saved answers ──────────────────────


def test_resume_not_ok_returns_internal_error(tmp_path, monkeypatch):
    env = _Env(
        monkeypatch,
        tmp_path,
        resume_result={"ok": False, "error": "queue is full", "hint": None},
    )
    err = _expect_error(
        env, {"message": {"taskId": env.run_id, "parts": [{"text": "py311"}]}}
    )
    assert err.code == protocol.INTERNAL_ERROR
    assert "queue is full" in err.message
    assert len(env.saves) == 1
    assert len(env.resumes) == 1


# ── Done When 7: the store records ids, never the text ───────────────────────


def test_answer_event_recorded_without_text(tmp_path, monkeypatch):
    env = _Env(monkeypatch, tmp_path)
    answer = "py311, and stay terse"
    env.send({"taskId": env.run_id, "parts": [{"text": answer}]})

    entry = store.get_entry(env.home, env.run_id)
    assert entry is not None
    events = _answer_events(entry)
    assert len(events) == 1
    assert set(events[0]) == {"at", "questions"}
    assert events[0]["questions"] == ["q1"]
    datetime.fromisoformat(events[0]["at"])

    raw = store.store_path(env.home).read_text(encoding="utf-8")
    assert answer not in raw


# ── Done When 8: v0.3 alias shape ────────────────────────────────────────────


def test_v03_continuation_shape(tmp_path, monkeypatch):
    env = _Env(monkeypatch, tmp_path)
    task = env.send(
        {"taskId": env.run_id, "parts": [{"text": "an answer"}]}, version="0.3"
    )
    assert isinstance(task, dict)
    assert task.get("kind") == "task"
    assert task["id"] == env.run_id
    assert task["status"]["state"] == "working"


# ── Contract 8: no taskId is unchanged; contextId ignored on a continuation ──


@pytest.mark.parametrize("task_id", [None, ""], ids=["no-task-id", "empty-task-id"])
def test_send_without_task_id_unchanged(tmp_path, monkeypatch, task_id):
    env = _Env(monkeypatch, tmp_path)
    message = {"parts": [{"text": "a brand new kickoff"}]}
    if task_id is not None:
        message["taskId"] = task_id

    result = env.send(message)

    assert len(env.launches) == 1
    assert env.saves == []
    assert env.resumes == []
    assert result["task"]["id"] == "fresh-run"
    assert result["task"]["status"]["state"] == protocol.TASK_STATE_SUBMITTED


def test_context_id_ignored_on_continuation(tmp_path, monkeypatch):
    env = _Env(monkeypatch, tmp_path)
    result = env.send(
        {
            "taskId": env.run_id,
            "contextId": "caller-ctx-9",
            "parts": [{"text": "an answer"}],
        }
    )
    assert result["task"]["contextId"] == f"ctx-{env.run_id}"
    entry = store.get_entry(env.home, env.run_id)
    assert entry is not None
    assert entry["context_id"] == f"ctx-{env.run_id}"


# ── store.append_answer_event: cancellation is not resurrected ──────────────


def test_store_append_answer_event_preserves_entry(tmp_path):
    home = tmp_path / "home"
    home.mkdir()
    for task_id, cancel in (("canceled-task", True), ("live-task", False)):
        store.put_entry(
            home,
            task_id,
            {
                "key_id": KEY_ID,
                "context_id": f"ctx-{task_id}",
                "skill": SKILL,
                "created_at": protocol.now_iso(),
                "cancel_requested": cancel,
            },
        )

    event = {"at": protocol.now_iso(), "questions": ["q1", "q2"]}
    store.append_answer_event(home, "canceled-task", event)
    store.append_answer_event(home, "live-task", dict(event))

    canceled = store.get_entry(home, "canceled-task")
    assert canceled is not None
    assert canceled["cancel_requested"] is True  # never flipped: no resurrection
    live = store.get_entry(home, "live-task")
    assert live is not None
    assert live["cancel_requested"] is False

    for entry in (canceled, live):
        events = _answer_events(entry)
        assert len(events) == 1
        assert set(events[0]) == {"at", "questions"}
        assert events[0]["questions"] == ["q1", "q2"]

    assert set(store.read_store(home)) == {"canceled-task", "live-task"}
    assert (store.store_path(home).stat().st_mode & 0o777) == 0o600


def test_append_answer_event_unknown_task_is_false(tmp_path):
    home = tmp_path / "home"
    home.mkdir()
    assert store.append_answer_event(home, "nope", {"at": "x", "questions": []}) is False


def test_append_answer_event_drops_extra_fields(tmp_path):
    home = tmp_path / "home"
    home.mkdir()
    store.put_entry(
        home,
        "t1",
        {
            "key_id": KEY_ID,
            "context_id": "ctx",
            "skill": SKILL,
            "created_at": protocol.now_iso(),
            "cancel_requested": False,
        },
    )
    # Even if a caller smuggled answer text in, the event keeps only at/questions.
    store.append_answer_event(
        home, "t1", {"at": "2026-01-01T00:00:00+00:00", "questions": ["q1"],
                     "answer": "secret"}
    )
    entry = store.get_entry(home, "t1")
    assert entry is not None
    events = _answer_events(entry)
    assert events[0] == {
        "at": "2026-01-01T00:00:00+00:00",
        "questions": ["q1"],
    }
    raw = store.store_path(home).read_text(encoding="utf-8")
    assert "secret" not in raw

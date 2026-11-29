"""Hardening tests for the outbound A2A client and the ``type: a2a`` node.

One test per Done-When item of the a2a-client-hardening kickoff: a direct
Message reply finishes the node without polling, a Task reply without an id
fails it before any poll, the schema requires the ``a2a`` block on a2a nodes,
declared outputs are published through the artifact ledger, and ``{kickoff}``
resolves against ``MO_TARGET_CWD`` rather than the engine root.

The transport is the client's own seam (``client._http_request``) and the
node's clock is its ``_monotonic`` / ``_sleep`` seam, so no test opens a socket
or waits on the wall clock.
"""
from __future__ import annotations

import json
import sqlite3
from pathlib import Path
from types import SimpleNamespace

import pytest
import yaml
from jsonschema.validators import validator_for

import mini_ork
from mini_ork.a2a import client
from mini_ork.cli.execute_handlers import NodeDispatch
from mini_ork.orchestration import a2a_node
from mini_ork.workflow.artifacts import ArtifactLedger
from mini_ork.workflow.compiler import compile_workflow

BASE = "https://agent.example"
ENDPOINT = BASE + "/rpc"
SCHEMA_PATH = Path(mini_ork.__file__).resolve().parents[1] / "schemas" / "workflow.schema.json"

TASK = {"id": "t-1", "status": {"state": "TASK_STATE_COMPLETED"}}
AGENT_MESSAGE = {"role": "ROLE_AGENT", "parts": [{"text": "42"}], "messageId": "m-1"}
V03_MESSAGE = {"kind": "message", "role": "agent", "parts": [{"text": "hi"}], "messageId": "m-2"}
SHAPE_MESSAGE = {"role": "agent", "parts": [{"text": "hi"}]}


# ── fakes ───────────────────────────────────────────────────────────────────


class FakeAgent:
    """Serve the Agent Card, then one scripted SendMessage result.

    Counts JSON-RPC method names so a test can assert ``GetTask`` never ran.
    """

    def __init__(self, send_result, get_result=None):
        self.send_result = send_result
        self.get_result = get_result if get_result is not None else dict(TASK)
        self.calls: list[str] = []
        self.sent_text = ""

    def __call__(self, url, *, data=None, headers=None, timeout=None):
        if data is None:  # the Agent Card fetch
            card = {
                "name": "fake-agent",
                "url": ENDPOINT,
                "supportedInterfaces": [{"url": ENDPOINT}],
            }
            return 200, json.dumps(card).encode("utf-8")
        payload = json.loads(data.decode("utf-8"))
        method = str(payload.get("method") or "")
        self.calls.append(method)
        if method == "SendMessage":
            parts = (payload.get("params") or {}).get("message", {}).get("parts") or []
            self.sent_text = "\n".join(
                str(part.get("text")) for part in parts if isinstance(part, dict)
            )
            result = self.send_result
        else:
            result = self.get_result
        return 200, json.dumps(
            {"jsonrpc": "2.0", "id": payload.get("id"), "result": result}
        ).encode("utf-8")

    def count(self, method: str) -> int:
        return self.calls.count(method)


class FakeClock:
    def __init__(self):
        self.now = 1000.0

    def monotonic(self):
        return self.now

    def sleep(self, seconds):
        self.now += max(float(seconds), 0.0) + 0.001


@pytest.fixture()
def fast_clock(monkeypatch):
    clock = FakeClock()
    monkeypatch.setattr(a2a_node, "_monotonic", clock.monotonic)
    monkeypatch.setattr(a2a_node, "_sleep", clock.sleep)
    return clock


def _rpc_fetch(result):
    """A transport seam answering one JSON-RPC call with ``result``."""

    def fetch(url, *, data=None, headers=None, timeout=None):
        return 200, json.dumps(
            {"jsonrpc": "2.0", "id": "1", "result": result}
        ).encode("utf-8")

    return fetch


def _send(result):
    return client.send(
        ENDPOINT, "question", skill=None, token=None, timeout_s=5.0,
        fetch=_rpc_fetch(result),
    )


# ── workflow + ctx builders ─────────────────────────────────────────────────


def _write_workflow(run_dir: Path, a2a_block: dict, *, outputs=None) -> str:
    node = {"name": "ask", "type": "a2a", "dispatch_mode": "serial", "a2a": a2a_block}
    if outputs is not None:
        node["outputs"] = outputs
    document = {
        "version": "1",
        "task_class": "framework_edit",
        "nodes": [node],
        "edges": [],
    }
    path = run_dir / "workflow.yaml"
    path.write_text(yaml.safe_dump(document, sort_keys=False), encoding="utf-8")
    return str(path)


def _run_node(tmp_path, monkeypatch, send_result, *, a2a_fields=None):
    run_dir = tmp_path / "run"
    run_dir.mkdir()
    fields = {"agent_url": BASE, "message": "what is the answer?"}
    if a2a_fields:
        fields.update(a2a_fields)
    workflow = _write_workflow(run_dir, fields)
    transport = FakeAgent(send_result)
    monkeypatch.setattr(client, "_http_request", transport)
    ctx = SimpleNamespace(
        workflow=workflow, node_id="ask",
        run_dir_eff=str(run_dir), run_dir=str(run_dir),
        db="", run_id="run-x", kickoff="", root=str(run_dir),
    )
    rc, reason = a2a_node.handle(ctx)
    return transport, run_dir, rc, reason


# ── Done When 1: a direct Message reply completes without polling ───────────


def test_message_reply_v1_completes_without_polling(tmp_path, monkeypatch, fast_clock):
    transport, run_dir, rc, reason = _run_node(
        tmp_path, monkeypatch,
        {"message": {"role": "ROLE_AGENT", "parts": [{"text": "42"}]}},
    )
    assert (rc, reason) == (0, "done")
    assert transport.count("GetTask") == 0
    record = json.loads((run_dir / "a2a-ask.json").read_text(encoding="utf-8"))
    assert record["reply"] == "message"
    assert record["task_id"] is None  # JSON null, not ""
    assert record["final_state"] == "completed"
    assert record["polls"] == 0
    assert "42" in (run_dir / "a2a-ask.md").read_text(encoding="utf-8")


def test_message_reply_v03_completes_without_polling(tmp_path, monkeypatch, fast_clock):
    transport, run_dir, rc, reason = _run_node(
        tmp_path, monkeypatch,
        {"kind": "message", "role": "agent",
         "parts": [{"text": "answer: "}, {"text": "v03"}], "messageId": "m-1"},
    )
    assert (rc, reason) == (0, "done")
    assert transport.count("GetTask") == 0
    record = json.loads((run_dir / "a2a-ask.json").read_text(encoding="utf-8"))
    assert record["reply"] == "message"
    assert record["task_id"] is None
    assert record["final_state"] == "completed"
    assert record["polls"] == 0
    markdown = (run_dir / "a2a-ask.md").read_text(encoding="utf-8")
    assert "answer:" in markdown and "v03" in markdown


# ── Done When 2: a Task reply without an id fails without polling ───────────


def test_task_without_id_fails_without_polling(tmp_path, monkeypatch, fast_clock):
    transport, run_dir, rc, reason = _run_node(
        tmp_path, monkeypatch,
        {"status": {"state": "TASK_STATE_COMPLETED"},
         "artifacts": [{"parts": [{"text": "no id here"}]}]},
    )
    assert rc == 1
    assert transport.count("GetTask") == 0
    assert "without an id" in reason
    assert json.loads((run_dir / "a2a-ask.json").read_text(encoding="utf-8"))[
        "final_state"] == "error"


# ── client: send normalizes both reply kinds, both protocol spellings ───────


@pytest.mark.parametrize(
    "result",
    [{"task": dict(TASK)}, dict(TASK)],
    ids=["v1-wrapped", "bare"],
)
def test_send_normalises_task_replies(result):
    assert _send(result) == {"kind": "task", "task": TASK}


@pytest.mark.parametrize(
    ("result", "expected"),
    [
        ({"message": dict(AGENT_MESSAGE)}, AGENT_MESSAGE),
        (dict(V03_MESSAGE), V03_MESSAGE),
        (dict(SHAPE_MESSAGE), SHAPE_MESSAGE),
    ],
    ids=["v1-wrapped", "v03-kind", "parts-and-role"],
)
def test_send_normalises_message_replies(result, expected):
    assert _send(result) == {"kind": "message", "message": expected}


@pytest.mark.parametrize(
    "result",
    [
        {"status": {"state": "TASK_STATE_COMPLETED"}},
        {"id": "", "status": {"state": "TASK_STATE_COMPLETED"}},
        {"task": {"status": {"state": "completed"}}},
    ],
    ids=["missing-id", "empty-id", "wrapped-missing-id"],
)
def test_send_task_without_nonempty_id_raises(result):
    with pytest.raises(client.A2AClientError, match="agent returned a task without an id"):
        _send(result)


def test_send_unrecognized_reply_raises():
    with pytest.raises(client.A2AClientError):
        _send({"foo": "bar"})


# ── Done When 3: the schema requires the a2a block ──────────────────────────


def _schema_errors(nodes: list) -> list:
    schema = json.loads(SCHEMA_PATH.read_text(encoding="utf-8"))
    document = {"version": "1", "task_class": "framework_edit",
                "nodes": nodes, "edges": []}
    validator = validator_for(schema)(schema)
    return list(validator.iter_errors(document))


def test_a2a_node_without_a2a_block_fails_validation():
    errors = _schema_errors([{"name": "ask", "type": "a2a", "dispatch_mode": "serial"}])
    assert errors
    assert any("a2a" in error.message for error in errors)


def test_a2a_node_with_a2a_block_validates():
    node = {"name": "ask", "type": "a2a", "dispatch_mode": "serial",
            "a2a": {"agent_url": BASE, "message": "q"}}
    assert _schema_errors([node]) == []


@pytest.mark.parametrize(
    "node",
    [
        {"name": "plan", "type": "planner", "dispatch_mode": "serial"},
        {"name": "child", "type": "subgraph", "dispatch_mode": "serial",
         "recipe": "code-fix"},
    ],
    ids=["planner", "subgraph"],
)
def test_other_node_types_without_a2a_block_still_validate(node):
    assert _schema_errors([node]) == []


# ── Done When 4: declared outputs are published through the ledger ──────────


def test_first_declared_output_receives_the_markdown(tmp_path, monkeypatch, fast_clock):
    run_dir = tmp_path / "run"
    run_dir.mkdir()
    workflow_path = _write_workflow(
        run_dir,
        {"agent_url": BASE, "message": "what is the answer?"},
        outputs=[{"name": "answer", "path": "answer.md"}],
    )
    compiled = compile_workflow(workflow_path)
    ledger = ArtifactLedger(str(run_dir), "run-x")

    transport = FakeAgent({
        "id": "t-9",
        "status": {"state": "TASK_STATE_COMPLETED"},
        "artifacts": [{"parts": [{"text": "the answer is 42"}]}],
    })
    monkeypatch.setattr(client, "_http_request", transport)

    ctx = NodeDispatch(
        node_id="ask", node_type="a2a", node_desc="", prompt_ref="",
        verifier_ref="", model_lane="", node_requires_capabilities="",
        root=str(tmp_path), run_dir=str(run_dir), plan_path="",
        task_class="framework_edit", db="", run_id="run-x", recipe="",
        workflow=str(workflow_path), lane="", run_dir_eff=str(run_dir),
        recipe_dir="", prompt_file="", plan_content="", learned="",
        dispatch_fn=lambda *args, **kwargs: "",
        trace=lambda *args, **kwargs: None,
        charge=lambda: None,
        artifact_ledger=ledger, compiled_workflow=compiled,
    )
    rc, reason = a2a_node.handle(ctx)

    assert (rc, reason) == (0, "done")
    markdown = (run_dir / "a2a-ask.md").read_text(encoding="utf-8")
    assert "the answer is 42" in markdown
    published = ledger.output_path(compiled, "ask", "answer")
    assert published.is_file()
    assert published.read_text(encoding="utf-8") == markdown
    manifest = json.loads(
        (run_dir / "workspace" / "manifests" / "ask.outputs.json")
        .read_text(encoding="utf-8"))
    assert [item["name"] for item in manifest["produced"]] == ["answer"]
    assert manifest["produced"][0]["rel_path"] == "answer.md"


# ── Done When 5: {kickoff} resolves against MO_TARGET_CWD ───────────────────


def test_kickoff_resolves_against_target_cwd(tmp_path, monkeypatch, fast_clock):
    engine_root = tmp_path / "engine"
    target_root = tmp_path / "target"
    run_dir = tmp_path / "run"
    for directory in (engine_root / "kickoffs", target_root / "kickoffs", run_dir):
        directory.mkdir(parents=True)
    (target_root / "kickoffs" / "k.md").write_text("TARGET-KICKOFF-TEXT", encoding="utf-8")
    (engine_root / "kickoffs" / "k.md").write_text("ENGINE-ROOT-DECOY", encoding="utf-8")

    db_path = tmp_path / "runs.db"
    connection = sqlite3.connect(db_path)
    try:
        connection.execute(
            "CREATE TABLE task_runs (id TEXT PRIMARY KEY, kickoff_path TEXT NOT NULL)")
        connection.execute(
            "INSERT INTO task_runs (id, kickoff_path) VALUES ('run-x', 'kickoffs/k.md')")
        connection.commit()
    finally:
        connection.close()

    monkeypatch.setenv("MO_TARGET_CWD", str(target_root))
    transport = FakeAgent({"message": {"role": "ROLE_AGENT", "parts": [{"text": "ok"}]}})
    monkeypatch.setattr(client, "_http_request", transport)

    workflow_path = _write_workflow(
        run_dir, {"agent_url": BASE, "message": "summarise: {kickoff}"})
    ctx = SimpleNamespace(
        workflow=workflow_path, node_id="ask",
        run_dir_eff=str(run_dir), run_dir=str(run_dir),
        db=str(db_path), run_id="run-x", kickoff="", root=str(engine_root),
    )
    rc, reason = a2a_node.handle(ctx)

    assert (rc, reason) == (0, "done")
    assert "TARGET-KICKOFF-TEXT" in transport.sent_text
    assert "ENGINE-ROOT-DECOY" not in transport.sent_text


def test_schema_validates_a_declared_output_node():
    node = {"name": "ask", "type": "a2a", "dispatch_mode": "serial",
            "a2a": {"agent_url": BASE, "message": "q"},
            "outputs": [{"name": "answer", "path": "answer.md"}]}
    assert _schema_errors([node]) == []


def test_schema_is_valid_json_schema():
    schema = json.loads(SCHEMA_PATH.read_text(encoding="utf-8"))
    validator_for(schema).check_schema(schema)

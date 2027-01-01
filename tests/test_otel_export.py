"""Tests for mini_ork.otel_export — span tree, OpenInference attrs, privacy,
Phoenix backend selection, and the OTLP/protobuf encoder."""

import json
import re
import sqlite3
import subprocess
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from mini_ork.otel_export import (
    ALLOWED_ATTRIBUTE_KEYS,
    DEFAULT_PHOENIX_ENDPOINT,
    PrivacyError,
    _attr,
    _iso_to_ns,
    _status_code,
    build_payload,
    export,
    export_after_run,
    guard_attributes,
    known_statuses,
    phoenix_endpoint,
    to_protobuf,
)

RUN_ID = "run-1700000000-12345"

# Values that must never reach a span attribute, planted in columns this
# exporter could plausibly read by accident.
SECRET_PROMPT = "PROMPT-MUST-NOT-LEAK tell me a secret"
SECRET_PATH = "/Users/admin/private/customer-list.csv"
# A fixture, not a credential: this value exists so the redaction test can plant
# something key-shaped in a column the exporter reads and prove it does not reach
# a span. gitleaks matches the `sk-live-` shape, so it is silenced here and only
# here rather than by a repo-wide allowlist that would also hide a real key.
SECRET_KEY = "sk-live-abcdef0123456789"  # gitleaks:allow
SECRET_TOOL_OUTPUT = '{"stdout": "PROMPT-MUST-NOT-LEAK"}'


@pytest.fixture()
def db(tmp_path):
    path = tmp_path / "state.db"
    con = sqlite3.connect(path)
    con.executescript(
        """
        CREATE TABLE task_runs (
          id TEXT PRIMARY KEY, task_class TEXT, recipe TEXT, status TEXT,
          cost_usd REAL, created_at INTEGER, updated_at INTEGER, ended_at INTEGER,
          plan_path TEXT, kickoff_copy TEXT
        );
        CREATE TABLE execution_traces (
          trace_id TEXT PRIMARY KEY, run_id TEXT, task_class TEXT,
          cost_usd REAL, duration_ms INTEGER, status TEXT, created_at TEXT,
          files_read TEXT, files_written TEXT, tool_calls TEXT
        );
        CREATE TABLE llm_calls (
          id INTEGER PRIMARY KEY, run_id TEXT, feature_name TEXT, model_id TEXT,
          input_tokens INTEGER, output_tokens INTEGER, cost_usd REAL,
          duration_ms INTEGER, status TEXT, session_id TEXT, ts TEXT,
          metadata_json TEXT
        );
        CREATE TABLE tool_receipts (
          receipt_id TEXT PRIMARY KEY, run_id TEXT, node_id TEXT, attempt INTEGER,
          tool_name TEXT, input_hash TEXT, idempotent INTEGER, output_json TEXT,
          status TEXT, created_at TEXT
        );
        """
    )
    con.execute(
        "INSERT INTO task_runs VALUES (?,?,?,?,?,?,?,?,?,?)",
        (RUN_ID, "obs_smoke", "obs-smoke", "published", 0.42,
         1700000000, 1700000100, 1700000100, None, SECRET_PROMPT),
    )
    con.executemany(
        "INSERT INTO execution_traces VALUES (?,?,?,?,?,?,?,?,?,?)",
        [
            ("tr-researcher-1700000010-1", RUN_ID, "obs_smoke", 0.30, 25000,
             "success", "2023-11-14T22:13:55.000Z", SECRET_PATH, SECRET_PATH, "[]"),
            ("tr-reviewer-1700000040-1", RUN_ID, "obs_smoke", 0.12, 9000,
             "failure", "2023-11-14T22:14:25.000Z", "", "", "[]"),
        ],
    )
    con.executemany(
        "INSERT INTO llm_calls VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
        [
            # feature_name carries LANE names in real data (minimax_lens,
            # codex_lens, glm_lens, planner), not node names. The fixture uses
            # the real vocabulary so it cannot manufacture a join that
            # production does not have.
            (1, RUN_ID, "mini-ork:codex_lens", "claude-opus-4-7", 1200, 340, 0.30,
             24000, "success", "sess-aaa", "2023-11-14T22:13:54.000Z", SECRET_KEY),
            (2, RUN_ID, "mini-ork:glm_lens", "glm-4.7", 800, 120, 0.12,
             8000, "failed", None, "2023-11-14T22:14:24.000Z", None),
        ],
    )
    con.executemany(
        "INSERT INTO tool_receipts VALUES (?,?,?,?,?,?,?,?,?,?)",
        [
            ("rcpt-1", RUN_ID, "researcher", 1, "read_file", "abc123", 1,
             SECRET_TOOL_OUTPUT, "success", "2023-11-14T22:13:55.000Z"),
            ("rcpt-2", RUN_ID, "researcher", 2, "run_tests", "def456", 0,
             "", "failed", "2023-11-14T22:13:56.000Z"),
        ],
    )
    con.commit()
    con.close()
    return str(path)


@pytest.fixture(autouse=True)
def _clean_env(monkeypatch):
    for name in ("MO_PHOENIX", "MO_PHOENIX_ENDPOINT", "MO_OTEL_EXPORT"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.delenv("LANGFUSE_PUBLIC_KEY", raising=False)
    monkeypatch.delenv("LANGFUSE_SECRET_KEY", raising=False)


def _spans(payload):
    return payload["resourceSpans"][0]["scopeSpans"][0]["spans"]


def _attrs(span):
    return {a["key"]: a["value"] for a in span["attributes"]}


# ── span tree ────────────────────────────────────────────────────────────────


def test_span_tree_shape(db):
    spans = _spans(build_payload(db, RUN_ID))
    # session + 1 task + 2 agents + 2 tools + 2 llm_calls
    assert len(spans) == 8

    root = spans[0]
    assert root["name"] == f"run {RUN_ID}"
    assert "parentSpanId" not in root
    assert re.fullmatch(r"[0-9a-f]{32}", root["traceId"])
    assert re.fullmatch(r"[0-9a-f]{16}", root["spanId"])
    assert _attrs(root)["openinference.span.kind"]["stringValue"] == "CHAIN"

    tasks = [s for s in spans if s["name"].startswith("task ")]
    assert len(tasks) == 1
    assert tasks[0]["parentSpanId"] == root["spanId"]

    agents = {s["name"]: s for s in spans if s["name"].startswith("agent ")}
    assert set(agents) == {"agent researcher", "agent reviewer"}
    for a in agents.values():
        # agents hang off the run: no plan step can be attributed to an
        # execution node, so defaulting them into a task would be an invention
        assert a["parentSpanId"] == root["spanId"]
        assert a["traceId"] == root["traceId"]
        assert _attrs(a)["openinference.span.kind"]["stringValue"] == "AGENT"
    assert agents["agent reviewer"]["status"]["code"] == 2  # failure -> ERROR

    llm = {s["name"]: s for s in spans if s["name"].startswith("llm_call ")}
    # lane names never match node names, so both fall back to the run
    assert llm["llm_call codex_lens"]["parentSpanId"] == root["spanId"]
    assert llm["llm_call glm_lens"]["parentSpanId"] == root["spanId"]
    assert _attrs(llm["llm_call codex_lens"])["openinference.span.kind"]["stringValue"] == "LLM"


def test_tool_spans(db):
    spans = _spans(build_payload(db, RUN_ID))
    tools = {s["name"]: s for s in spans if s["name"].startswith("tool ")}
    assert set(tools) == {"tool read_file", "tool run_tests"}
    tt = tools["tool read_file"]
    attrs = _attrs(tt)
    assert attrs["tool.name"]["stringValue"] == "read_file"
    assert attrs["openinference.span.kind"]["stringValue"] == "TOOL"
    assert attrs["mini-ork.attempt"]["intValue"] == "1"
    assert tt["parentSpanId"] == spans[0]["spanId"]  # run root, not a guessed agent
    assert tools["tool run_tests"]["status"]["code"] == 2


def test_tool_calls_column_is_a_second_source(db):
    """execution_traces.tool_calls holds [{"tool": ..., "input": {...}}]. Only
    the tool name may be exported — `input` carries paths and search patterns."""
    con = sqlite3.connect(db)
    con.execute(
        "UPDATE execution_traces SET tool_calls = ? WHERE trace_id = ?",
        (
            json.dumps([
                {"tool": "Read", "input": {"file_path": SECRET_PATH}},
                {"tool": "Grep", "input": {"pattern": SECRET_PROMPT}},
            ]),
            "tr-reviewer-1700000040-1",
        ),
    )
    con.commit()
    con.close()

    payload = build_payload(db, RUN_ID)
    spans = _spans(payload)
    names = {s["name"] for s in spans if s["name"].startswith("tool ")}
    assert {"tool Read", "tool Grep"} <= names
    # the fixture also has two tool_receipts rows, so both sources are present
    assert {"tool read_file", "tool run_tests"} <= names

    blob = json.dumps(payload)
    assert SECRET_PATH not in blob
    assert SECRET_PROMPT not in blob

    # a tool_calls span parents to the run
    read = next(s for s in spans if s["name"] == "tool Read")
    assert read["parentSpanId"] == spans[0]["spanId"]


def test_double_encoded_empty_tool_calls_yields_none(db):
    """The column has held '"[]"' as a string; that must not become a span."""
    con = sqlite3.connect(db)
    con.execute(
        "UPDATE execution_traces SET tool_calls = ? WHERE trace_id = ?",
        ('"[]"', "tr-reviewer-1700000040-1"),
    )
    con.commit()
    con.close()
    names = {s["name"] for s in _spans(build_payload(db, RUN_ID))}
    assert not any(n in {"tool []", "tool None"} for n in names)


def test_task_spans_come_from_plan(db, tmp_path):
    plan = tmp_path / "plan.json"
    plan.write_text(json.dumps({"decomposition": [
        {"id": "step-a", "node_type": "researcher"},
        {"id": "step-b", "node_type": "researcher"},
    ]}))
    con = sqlite3.connect(db)
    con.execute("UPDATE task_runs SET plan_path = ? WHERE id = ?", (str(plan), RUN_ID))
    con.commit()
    con.close()

    spans = _spans(build_payload(db, RUN_ID))
    tasks = sorted(s["name"] for s in spans if s["name"].startswith("task "))
    assert tasks == ["task step-a", "task step-b"]
    root = spans[0]
    for t in (s for s in spans if s["name"].startswith("task ")):
        assert t["parentSpanId"] == root["spanId"]


def test_no_span_is_parented_to_an_arbitrary_plan_task(db, tmp_path):
    """Regression: agents/llm/tool spans used to be parented to
    task_span_ids[plan_tasks[0]], which made one task look like the owner of
    every execution while the other tasks owned nothing. With no true
    step<->node attribution, nothing may hang off a task span."""
    plan = tmp_path / "plan.json"
    plan.write_text(json.dumps({"decomposition": [
        {"id": "first-step", "node_type": "researcher"},
        {"id": "second-step", "node_type": "implementer"},
    ]}))
    con = sqlite3.connect(db)
    con.execute("UPDATE task_runs SET plan_path = ? WHERE id = ?", (str(plan), RUN_ID))
    con.commit()
    con.close()

    spans = _spans(build_payload(db, RUN_ID))
    root = spans[0]
    task_ids = {s["spanId"] for s in spans if s["name"].startswith("task ")}

    agent_ids = {s["spanId"] for s in spans if s["name"].startswith("agent ")}

    # Nothing may hang off a task span: that attribution does not exist.
    for s in spans:
        assert s.get("parentSpanId") not in task_ids, s["name"]

    # Agents hang off the run; llm/tool nest under their agent or the run.
    for s in spans:
        if s["name"].startswith("agent "):
            assert s["parentSpanId"] == root["spanId"], s["name"]
        elif s["name"].startswith(("llm_call ", "tool ")):
            assert s["parentSpanId"] in agent_ids | {root["spanId"]}, s["name"]

    # and the task spans are leaves
    owned = {s.get("parentSpanId") for s in spans}
    for span_id in task_ids:
        assert span_id not in owned, "a task span owns a child"


def test_agent_and_llm_parents_are_the_run_span(db):
    spans = _spans(build_payload(db, RUN_ID))
    root = spans[0]
    for s in spans:
        if s["name"].startswith("agent "):
            assert s["parentSpanId"] == root["spanId"]

    # llm_calls.name carries lane names that do not intersect agent node names
    # (measured 19/3201 in the primary db), so every llm span parents to the
    # run. A fixture that matched would be manufacturing the join.
    for s in spans:
        if s["name"].startswith("llm_call "):
            assert s["parentSpanId"] == root["spanId"], s["name"]


def test_llm_spans_fall_back_to_root_when_no_agent_matches(db):
    """Explicit fallback test: lane vocabulary never silently joins an agent."""
    spans = _spans(build_payload(db, RUN_ID))
    root = spans[0]
    llm = [s for s in spans if s["name"].startswith("llm_call ")]
    assert len(llm) == 2
    assert all(s["parentSpanId"] == root["spanId"] for s in llm)


def test_llm_call_attributes(db):
    spans = _spans(build_payload(db, RUN_ID))
    call = next(s for s in spans if s["name"] == "llm_call codex_lens")
    attrs = _attrs(call)
    assert attrs["llm.model_name"]["stringValue"] == "claude-opus-4-7"
    assert attrs["llm.token_count.prompt"]["intValue"] == "1200"
    assert attrs["llm.token_count.completion"]["intValue"] == "340"
    assert attrs["llm.token_count.total"]["intValue"] == "1540"
    # OpenInference key, plus the older one kept for existing dashboards
    assert attrs["llm.cost.total"]["doubleValue"] == 0.30
    assert attrs["llm.usage.total_cost_usd"]["doubleValue"] == 0.30
    assert attrs["langfuse.session.id"]["stringValue"] == "sess-aaa"
    # timestamps: end - duration == start
    assert int(call["endTimeUnixNano"]) - int(call["startTimeUnixNano"]) == 24000 * 1_000_000


def test_deterministic_ids(db):
    a = _spans(build_payload(db, RUN_ID))
    b = _spans(build_payload(db, RUN_ID))
    assert [(s["traceId"], s["spanId"]) for s in a] == [(s["traceId"], s["spanId"]) for s in b]


def test_unknown_run_exits(db):
    with pytest.raises(SystemExit):
        build_payload(db, "run-does-not-exist")


# ── privacy ──────────────────────────────────────────────────────────────────


def test_no_secrets_or_paths_in_any_span(db):
    """The fixture DB plants a prompt, a $HOME path, an API key and tool output
    in columns the exporter reads. None may appear anywhere in the payload."""
    blob = json.dumps(build_payload(db, RUN_ID))
    for secret in (SECRET_PROMPT, SECRET_PATH, SECRET_KEY, "PROMPT-MUST-NOT-LEAK"):
        assert secret not in blob, f"leaked into span payload: {secret!r}"
    assert "/Users/" not in blob
    assert "sk-live" not in blob


def test_every_emitted_key_is_allowlisted(db):
    for span in _spans(build_payload(db, RUN_ID)):
        for attr in span["attributes"]:
            assert attr["key"] in ALLOWED_ATTRIBUTE_KEYS, attr["key"]


def _run_dir_with_content(db):
    """Create runs/<run_id>/ beside the fixture db with a kickoff and a session."""
    run_dir = Path(db).parent / "runs" / RUN_ID
    (run_dir / "sessions").mkdir(parents=True, exist_ok=True)
    (run_dir / "kickoff.md").write_text("KICKOFF: fix the publisher attribution bug")
    (run_dir / "verdict.json").write_text('{"pass": false, "tests_pass": false}')
    session = run_dir / "sessions" / "sess-aaa.jsonl"
    session.write_text(
        json.dumps({"type": "user", "message": {"content": "PROMPT: why did it fail?"}}) + "\n"
        + json.dumps({"type": "assistant", "message": {"content": [
            {"type": "text", "text": "COMPLETION: the transcript replayed mid-way."}]}}) + "\n"
    )
    return run_dir


def test_content_is_exported_when_available(db):
    _run_dir_with_content(db)
    spans = _spans(build_payload(db, RUN_ID))
    root = spans[0]
    rattrs = _attrs(root)
    assert "KICKOFF: fix the publisher" in rattrs["input.value"]["stringValue"]
    assert "pass" in rattrs["output.value"]["stringValue"]

    call = next(s for s in spans if s["name"] == "llm_call codex_lens")
    cattrs = _attrs(call)
    assert "PROMPT: why did it fail?" in cattrs["llm.input_messages"]["stringValue"]
    assert "COMPLETION: the transcript replayed" in cattrs["llm.output_messages"]["stringValue"]


def test_harness_transcript_attaches_to_the_one_agent_that_owns_it(db):
    """tr-<node>-<label>-<id> joins agent-<label>.live.jsonl, but only when
    exactly one trace carries that label."""
    run_dir = Path(db).parent / "runs" / RUN_ID
    run_dir.mkdir(parents=True, exist_ok=True)
    (run_dir / "agent-code_impact_lens.live.jsonl").write_text(
        '{"seq":1,"line":"{\\"type\\":\\"user\\",\\"message\\":{\\"content\\":\\"HARNESS JSON HERE\\"}}"}\n'
    )
    con = sqlite3.connect(db)
    con.execute("UPDATE execution_traces SET trace_id = ? WHERE trace_id = ?",
                ("tr-researcher-code_impact_lens-1700000010-1", "tr-researcher-1700000010-1"))
    con.commit()
    con.close()

    spans = _spans(build_payload(db, RUN_ID))
    agent = next(s for s in spans if s["name"] == "agent researcher"
                 and "input.value" in _attrs(s))
    assert "HARNESS JSON HERE" in _attrs(agent)["input.value"]["stringValue"]


def test_ambiguous_label_is_not_attached(db):
    """Three implementer traces share one transcript; attaching it to each, or
    to a guessed one, would invent ownership."""
    run_dir = Path(db).parent / "runs" / RUN_ID
    run_dir.mkdir(parents=True, exist_ok=True)
    (run_dir / "agent-implementer.live.jsonl").write_text('{"SHOULD_NOT_APPEAR":1}\n')
    con = sqlite3.connect(db)
    con.execute("UPDATE execution_traces SET trace_id = ? WHERE trace_id = ?",
                ("tr-implementer-implementer-1-1", "tr-researcher-1700000010-1"))
    con.execute("UPDATE execution_traces SET trace_id = ? WHERE trace_id = ?",
                ("tr-implementer-implementer-2-2", "tr-reviewer-1700000040-1"))
    con.commit()
    con.close()
    blob = json.dumps(_spans(build_payload(db, RUN_ID)))
    assert "SHOULD_NOT_APPEAR" not in blob


def test_content_can_be_withheld(db, monkeypatch):
    _run_dir_with_content(db)
    monkeypatch.setenv("MO_OTEL_CONTENT", "0")
    spans = _spans(build_payload(db, RUN_ID))
    blob = json.dumps(spans)
    assert "KICKOFF:" not in blob
    assert "PROMPT: why did it fail?" not in blob
    assert "COMPLETION:" not in blob


def test_content_keys_allow_newlines_but_still_reject_nul():
    attr = _attr("input.value", "line one\nline two")
    assert "\n" in attr["value"]["stringValue"]
    with pytest.raises(PrivacyError):
        _attr("input.value", "bad\x00value")


def test_non_content_keys_still_reject_newlines():
    """The relaxation is scoped to content keys only."""
    with pytest.raises(PrivacyError):
        _attr("mini-ork.status", "ok\nmore")


def test_guard_rejects_unknown_key():
    with pytest.raises(PrivacyError):
        guard_attributes([{"key": "llm.prompt", "value": {"stringValue": "hi"}}])


def test_control_characters_are_rejected_not_exported():
    """No value may carry free text: a newline/NUL/line-separator in an
    attribute means unstructured data leaked in, so it is refused."""
    for bad in ("ok\nmore", "ok\rmore", "ok\x00more", "ok\u2028more"):
        with pytest.raises(PrivacyError):
            _attr("mini-ork.status", bad)


def test_ordinary_values_still_pass():
    assert _attr("llm.model_name", "claude-opus-5-6")["value"]["stringValue"] == "claude-opus-5-6"
    assert _attr("tool.name", "read_file")["value"]["stringValue"] == "read_file"


def test_status_vocabulary_maps_against_the_measured_set():
    """The mapping must cover the statuses the database actually contains."""
    measured = {
        "published", "failed", "superseded", "reviewing",
        "classified", "executing", "planned", "not_needed",
    }
    assert measured <= known_statuses()
    for status in measured - {"failed"}:
        assert _status_code(status) == 1  # OK
    assert _status_code("failed") == 2
    assert _status_code("rolled_back") == 2
    # an unknown status is not silently reclassified as an error
    assert _status_code("something_new") == 1


# ── Phoenix backend selection ────────────────────────────────────────────────


def test_phoenix_off_by_default():
    assert phoenix_endpoint({}) is None


def test_phoenix_default_endpoint(monkeypatch):
    env = {"MO_PHOENIX": "1"}
    assert phoenix_endpoint(env) == DEFAULT_PHOENIX_ENDPOINT + "/v1/traces"


def test_phoenix_custom_endpoint_normalised(monkeypatch):
    assert phoenix_endpoint(
        {"MO_PHOENIX": "1", "MO_PHOENIX_ENDPOINT": "http://phoenix.internal:6006"}
    ) == "http://phoenix.internal:6006/v1/traces"
    # an endpoint that already names the traces path is not doubled
    assert phoenix_endpoint(
        {"MO_PHOENIX": "1", "MO_PHOENIX_ENDPOINT": "http://localhost:6006/v1/traces"}
    ) == "http://localhost:6006/v1/traces"


def test_phoenix_bad_endpoint_fails_closed():
    with pytest.raises(ValueError):
        phoenix_endpoint({"MO_PHOENIX": "1", "MO_PHOENIX_ENDPOINT": "localhost:6006"})
    with pytest.raises(ValueError):
        phoenix_endpoint({"MO_PHOENIX": "1", "MO_PHOENIX_ENDPOINT": "ftp://x/y"})


@pytest.mark.parametrize("typo", ["enable", "1x", "TRUE1", "yess", "on!"])
def test_typoed_flag_is_loud_not_silently_off(typo, db, monkeypatch, capsys):
    """MO_PHOENIX=enable used to read as 'off' and quietly disable telemetry."""
    monkeypatch.setenv("MO_PHOENIX", typo)
    assert export(RUN_ID, db, dry_run=False) == 0
    err = capsys.readouterr().err
    assert "MO_PHOENIX" in err and "unrecognized" in err


def test_typoed_flag_raises_from_the_resolver():
    with pytest.raises(ValueError):
        phoenix_endpoint({"MO_PHOENIX": "enable"})


@pytest.mark.parametrize("off", ["0", "false", "no", "off", ""])
def test_explicit_off_values_are_quiet(off):
    assert phoenix_endpoint({"MO_PHOENIX": off}) is None


def test_export_reports_bad_phoenix_endpoint(db, monkeypatch, capsys):
    monkeypatch.setenv("MO_PHOENIX", "1")
    monkeypatch.setenv("MO_PHOENIX_ENDPOINT", "not-a-url")
    assert export(RUN_ID, db, dry_run=False) == 2
    assert "MO_PHOENIX_ENDPOINT" in capsys.readouterr().err


def test_explicit_phoenix_backend_without_flag_is_an_error(db, capsys):
    """Asking for phoenix while MO_PHOENIX is off must not exit 0 silently."""
    assert export(RUN_ID, db, dry_run=False, backend="phoenix") == 2
    err = capsys.readouterr().err
    assert "MO_PHOENIX" in err


def test_explicit_bad_endpoint_is_rejected(db, capsys):
    assert export(RUN_ID, db, dry_run=False, backend="phoenix",
                  endpoint="localhost:6006") == 2
    assert "not a usable http(s) URL" in capsys.readouterr().err


@pytest.mark.parametrize("raw,expected", [
    (1700000000, 1700000000 * 10**9),          # integer epoch (tool_receipts)
    ("1700000000", 1700000000 * 10**9),        # epoch as text
    ("2023-11-14T22:13:20.000Z", 1700000000 * 10**9),  # ISO (execution_traces)
    (None, 0),
    ("", 0),
])
def test_timestamps_accept_both_column_shapes(raw, expected):
    """execution_traces.created_at is TEXT/ISO but tool_receipts.created_at is
    INTEGER epoch seconds; parsing only ISO put every tool span at 1970."""
    assert _iso_to_ns(raw) == expected


# ── zero overhead + existing behaviour ───────────────────────────────────────


class _BoobyTrappedVault:
    """A vault handle that explodes if anything touches it."""

    def __init__(self):
        self.calls = 0

    def resolve(self, key):
        self.calls += 1
        raise RuntimeError("vault backend is down")


def test_opt_out_does_no_vault_work(monkeypatch, tmp_path):
    """MO_OTEL_EXPORT=0 must return before any vault call, DB read or socket."""
    monkeypatch.setenv("MO_OTEL_EXPORT", "0")
    trap = _BoobyTrappedVault()
    missing = str(tmp_path / "does-not-exist.db")
    assert export_after_run(RUN_ID, missing, environment=trap) is False
    assert trap.calls == 0


def test_vault_outage_is_loud_not_silent(monkeypatch, tmp_path, capsys):
    """An unreadable vault must not read as 'Phoenix is off'. The old code
    swallowed the exception and fell back to os.environ, silently disabling
    telemetry for a secure-tier install whose MO_PHOENIX lives in the vault."""
    trap = _BoobyTrappedVault()
    missing = str(tmp_path / "does-not-exist.db")
    assert export_after_run(RUN_ID, missing, environment=trap) is False
    err = capsys.readouterr().err
    assert "vault unavailable" in err
    assert trap.calls >= 1


def test_vault_outage_does_not_raise(monkeypatch, tmp_path):
    """Loud, but the hook is best-effort: it must still return, not throw."""
    trap = _BoobyTrappedVault()
    missing = str(tmp_path / "does-not-exist.db")
    assert export_after_run(RUN_ID, missing, environment=trap) is False


def test_export_after_run_is_noop_and_touches_no_db(monkeypatch, tmp_path):
    """With neither backend configured the hook must return immediately, before
    any database access — a nonexistent path proves it never opened one."""
    monkeypatch.setenv("MO_OTEL_EXPORT", "0")
    missing = str(tmp_path / "does-not-exist.db")
    assert export_after_run(RUN_ID, missing) is False


def test_export_after_run_off_without_flags(monkeypatch, tmp_path):
    missing = str(tmp_path / "does-not-exist.db")
    # no MO_PHOENIX and no Langfuse creds -> off, and still no DB read
    assert export_after_run(RUN_ID, missing) is False


def test_live_mode_is_noop_without_creds(db, capsys):
    assert export(RUN_ID, db, dry_run=False) == 0
    assert "no-op" in capsys.readouterr().err


def test_cli_dry_run_emits_valid_otlp_json(db):
    out = subprocess.run(
        [sys.executable, "-m", "mini_ork.otel_export", RUN_ID, "--db", db, "--dry-run"],
        capture_output=True, text=True,
        cwd=str(Path(__file__).resolve().parent.parent),
    )
    assert out.returncode == 0
    payload = json.loads(out.stdout)
    assert payload["resourceSpans"][0]["resource"]["attributes"][0]["key"] == "service.name"
    assert len(_spans(payload)) == 8


# ── OTLP/protobuf encoder ────────────────────────────────────────────────────


def test_protobuf_encodes_the_same_spans(db):
    payload = build_payload(db, RUN_ID)
    raw = to_protobuf(payload)
    assert isinstance(raw, bytes) and len(raw) > 0
    # ExportTraceServiceRequest.resource_spans is field 1, wire type 2
    assert raw[0] == 0x0A
    # every span name appears verbatim in the length-delimited payload
    for span in _spans(payload):
        assert span["name"].encode() in raw
    # ids are real bytes, not hex text
    assert b"11111111" not in raw[:64]


def test_protobuf_negative_int_and_doubles_do_not_raise(db):
    payload = {
        "resourceSpans": [{
            "resource": {"attributes": []},
            "scopeSpans": [{"scope": {"name": "t"}, "spans": [{
                "traceId": "0" * 32, "spanId": "1" * 16, "name": "s", "kind": 1,
                "startTimeUnixNano": "0", "endTimeUnixNano": "1",
                "attributes": [
                    {"key": "llm.token_count.prompt",
                     "value": {"intValue": "-5"}},
                    {"key": "llm.usage.total_cost_usd",
                     "value": {"doubleValue": 0.5}},
                    {"key": "mini-ork.status",
                     "value": {"stringValue": "ok"}},
                ],
                "status": {"code": 1},
            }]}],
        }]
    }
    raw = to_protobuf(payload)
    assert raw[0] == 0x0A

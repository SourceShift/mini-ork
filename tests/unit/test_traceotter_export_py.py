"""Unit tests: ``mini-ork.episodes/v1`` export + ``traceotter export``.

A small, self-contained home (``state.db`` plus run dirs) proves the Done-When
assertions: imitation labelling and the session-first transcript, contradicted
evidence going negative, redaction and refuse-on-residual, the basename target,
manifest sha256, and the CLI's summary line / exit 2 on a missing DB.
"""
from __future__ import annotations

import hashlib
import json
import re
import sqlite3
import stat
from pathlib import Path

import pytest

from mini_ork.cli import traceotter
from mini_ork.export import episodes

# Split so the source itself never holds a credential-shaped literal.
GITHUB_TOKEN = "ghp_" + "ABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789"
AWS_KEY = "AKIA" + "IOSFODNN7EXAMPLE"
SECRET_TEXT = "key %s token %s path /Users/dana/code/project.py" % (
    AWS_KEY, GITHUB_TOKEN,
)
PROMPT = "EPISODE PROMPT: build the exporter"
THINKING_TEXT = "PRIVATE REASONING: never export this"
SIDECAR = "LIVE SIDECAR: not the session"
TARGET_PATH = "/Volumes/docker-ssd/ps/mini-ork-worktrees/ti-m1a-episode-export"
TARGET_NAME = "ti-m1a-episode-export"

RUN_A = 1_796_000_000
RUN_B = 1_797_000_000
RUN_C = 1_798_000_000

SCHEMA_SQL = """
CREATE TABLE task_runs (
  id TEXT PRIMARY KEY, task_class TEXT NOT NULL, recipe TEXT,
  status TEXT NOT NULL DEFAULT 'classified', verdict TEXT,
  cost_usd REAL NOT NULL DEFAULT 0, duration_ms INTEGER NOT NULL DEFAULT 0,
  created_at INTEGER NOT NULL DEFAULT 0, updated_at INTEGER NOT NULL DEFAULT 0,
  ended_at INTEGER
);
CREATE TABLE verifier_results (
  result_id TEXT PRIMARY KEY, run_id TEXT NOT NULL,
  verifier_name TEXT NOT NULL, verdict TEXT NOT NULL, confidence REAL,
  is_false_positive INTEGER NOT NULL DEFAULT 0, created_at INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE execution_traces (
  trace_id TEXT PRIMARY KEY, run_id TEXT, agent_version_id TEXT NOT NULL DEFAULT '',
  verifier_output TEXT NOT NULL DEFAULT '{}', status TEXT NOT NULL DEFAULT 'success',
  reward_g REAL, reward_source TEXT NOT NULL DEFAULT 'verifier@v1',
  process_reward REAL
);
CREATE TABLE llm_calls (
  id INTEGER PRIMARY KEY AUTOINCREMENT, run_id TEXT,
  input_tokens INTEGER NOT NULL DEFAULT 0, output_tokens INTEGER NOT NULL DEFAULT 0,
  cost_usd REAL NOT NULL DEFAULT 0
);
"""


def _write_json(path: Path, payload) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload), encoding="utf-8")


def _write_lines(path: Path, rows) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8") as fh:
        for row in rows:
            fh.write(json.dumps(row) + "\n")


def _row(role: str, text: str) -> dict:
    return {"type": role, "message": {"type": role, "role": role, "content": text}}


def _row_blocks(role: str, blocks) -> dict:
    return {"type": role, "message": {"type": role, "role": role, "content": blocks}}


def _build_db(db: Path) -> None:
    con = sqlite3.connect(str(db))
    try:
        con.executescript(SCHEMA_SQL)
        for run_id, task_class, recipe, status, verdict, created in (
            ("run-a", "framework_edit", "framework-edit", "published", "APPROVE", RUN_A),
            ("run-b", "code_fix", "code-fix", "failed", "REQUEST_CHANGES", RUN_B),
            ("run-c", "framework_edit", "framework-edit", "published", "APPROVE", RUN_C),
        ):
            con.execute(
                "INSERT INTO task_runs (id, task_class, recipe, status, verdict,"
                " cost_usd, created_at, updated_at, ended_at) VALUES (?,?,?,?,?,?,?,?,?)",
                (run_id, task_class, recipe, status, verdict, 9.99, created, created,
                 created + 60),
            )
        for row in (
            ("vr-a-1", "run-a", "verifiers/unit.py", "pass", 0.9, RUN_A + 1),
            ("vr-b-1", "run-b", "verifiers/unit.py", "fail", 0.2, RUN_B + 1),
        ):
            con.execute(
                "INSERT INTO verifier_results (result_id, run_id, verifier_name,"
                " verdict, confidence, created_at) VALUES (?,?,?,?,?,?)", row,
            )
        for trace_id, run_id, lane, node_id, node_type, status, reward in (
            ("t-a-1", "run-a", "lane-impl", "implementer", "implementer", "success", 1.0),
            ("t-a-2", "run-a", "lane-ver", "verifier", "verifier", "success", 0.5),
            ("t-b-1", "run-b", "lane-impl", "implementer", "implementer", "failure", 0.0),
            ("t-c-1", "run-c", "lane-impl", "implementer", "implementer", "success", 1.0),
        ):
            con.execute(
                "INSERT INTO execution_traces (trace_id, run_id, agent_version_id,"
                " verifier_output, status, reward_g, process_reward)"
                " VALUES (?,?,?,?,?,?,?)",
                (trace_id, run_id, lane,
                 json.dumps({"node_id": node_id, "node_type": node_type}),
                 status, reward, 0.75),
            )
        for run_id, cost, tin, tout in (
            ("run-a", 0.25, 100, 10), ("run-a", 0.125, 50, 5),
        ):
            con.execute(
                "INSERT INTO llm_calls (run_id, input_tokens, output_tokens, cost_usd)"
                " VALUES (?,?,?,?)", (run_id, tin, tout, cost),
            )
        con.commit()
    finally:
        con.close()


def _profile(run_dir: Path, task_class: str) -> None:
    _write_json(run_dir / "run_profile.json", {
        "recipe": task_class,
        "task_class": task_class,
        "user_goal": "Ship the exporter",
        "success_criteria": ["it exports"],
        "roots": {"target": TARGET_PATH},
    })


def _build_runs(runs: Path) -> None:
    run_a = runs / "run-a"
    _profile(run_a, "framework-edit")
    _write_json(run_a / "verdict.json",
                {"verdict": "pass", "levels": {"evidence": True}, "levels_ok": True})
    (run_a / "framework-edit.diff").write_text("--- a/x\n+++ b/x\n", encoding="utf-8")
    (run_a / ".sessions").mkdir(parents=True, exist_ok=True)
    (run_a / ".sessions" / "implementer.session").write_text("sess-a", encoding="utf-8")
    _write_lines(run_a / "sessions" / "sess-a.jsonl", [
        _row("user", PROMPT),
        _row_blocks("assistant", [
            {"type": "thinking", "thinking": THINKING_TEXT},
            {"type": "text", "text": "ANSWER"},
        ]),
        # A thinking-only turn has no blocks left once thinking is dropped.
        _row_blocks("assistant", [{"type": "thinking", "thinking": "ONLY THINKING"}]),
    ])
    _write_lines(run_a / "agent-implementer.live.jsonl", [_row("user", SIDECAR)])
    _write_lines(run_a / "agent-verifier.live.jsonl", [_row("assistant", "REVIEW")])

    run_b = runs / "run-b"
    _profile(run_b, "code-fix")
    _write_json(run_b / "verdict.json",
                {"verdict": "fail", "levels": {"evidence": False}, "levels_ok": False})
    (run_b / "review-diff.patch").write_text(
        "--- a/y\n+++ b/y\n" + "".join("+%s\n" % ("x" * 76) for _ in range(3000)),
        encoding="utf-8")
    _write_lines(run_b / "agent-implementer.live.jsonl", [_row("user", "PROMPT")])

    run_c = runs / "run-c"
    _profile(run_c, "framework-edit")
    _write_json(run_c / "verdict.json",
                {"verdict": "pass", "levels": {"evidence": True}, "levels_ok": True})
    _write_lines(run_c / "agent-implementer.live.jsonl", [_row("user", SECRET_TEXT)])


@pytest.fixture()
def home(tmp_path, monkeypatch):
    root = tmp_path / "home"
    runs = root / "runs"
    runs.mkdir(parents=True)
    db = root / "state.db"
    _build_db(db)
    _build_runs(runs)
    monkeypatch.setenv("MINI_ORK_HOME", str(root))
    monkeypatch.setenv("MINI_ORK_DB", str(db))
    return {"root": root, "runs": runs, "db": db}


def _records(path) -> list[dict]:
    text = Path(path).read_text(encoding="utf-8")
    return [json.loads(line) for line in text.splitlines() if line.strip()]


def _by_id(records, run_id):
    return next(record for record in records if record["run_id"] == run_id)


def _text(message) -> str:
    return "\n".join(str(b.get("text") or "") for b in message.get("blocks") or [])


def _export(home, out, **kwargs):
    return episodes.export_episodes(str(home["db"]), str(home["runs"]), str(out), **kwargs)


def test_imitate_label_cost_and_session_transcript(home, tmp_path):
    out = tmp_path / "episodes.jsonl"
    _export(home, out)
    record = _by_id(_records(out), "run-a")

    assert record["schema"] == "mini-ork.episodes/v1"
    assert record["label"]["imitate"] is True
    assert record["label"]["negative"] is False
    assert record["cost_usd"] == pytest.approx(0.375)
    assert record["input_tokens"] == 150
    assert record["output_tokens"] == 15

    transcript = record["nodes"][0]["transcript"]
    assert transcript[0]["role"] == "user"
    assert PROMPT in _text(transcript[0])
    assert SIDECAR not in json.dumps(record)

    # The bundle's normaliser emits a placeholder thinking block per raw
    # thinking block; the v1 contract drops them entirely.
    blocks = [
        block
        for node in record["nodes"]
        for message in node["transcript"]
        for block in message["blocks"]
    ]
    assert all(block["type"] != "thinking" for block in blocks)
    assert THINKING_TEXT not in json.dumps(record)
    assert all(
        message["blocks"]
        for node in record["nodes"]
        for message in node["transcript"]
    )


def test_contradicted_evidence_is_negative_and_long_diff_is_clipped(home, tmp_path):
    out = tmp_path / "negative.jsonl"
    _export(home, out)
    record = _by_id(_records(out), "run-b")

    assert record["evidence"] == "contradicted"
    assert record["label"]["negative"] is True
    assert record["label"]["imitate"] is False
    assert 1000 < len(record["diff"]) <= 200_128


def test_secrets_are_redacted_in_the_written_record(home, tmp_path):
    out = tmp_path / "redacted.jsonl"
    _export(home, out)
    text = out.read_text(encoding="utf-8")

    assert GITHUB_TOKEN not in text
    assert AWS_KEY not in text
    assert "/Users/dana/" not in text
    assert "redacted" in text and "~/" in text


def test_residual_secret_refuses_the_run(home, tmp_path, monkeypatch):
    def _identity(value, report=None, **kwargs):
        return value

    monkeypatch.setattr(episodes, "redact_value", _identity)
    out = tmp_path / "refused.jsonl"
    manifest = _export(home, out)

    refused = [e for e in manifest["refused"] if e["run_id"] == "run-c"]
    assert refused and "github_token" in refused[0]["rules"]
    assert "run-c" not in [r["run_id"] for r in _records(out)]
    assert GITHUB_TOKEN not in out.read_text(encoding="utf-8")


def test_target_repo_is_a_basename(home, tmp_path):
    out = tmp_path / "basename.jsonl"
    _export(home, out)
    assert _by_id(_records(out), "run-a")["target_repo"] == TARGET_NAME


def test_a_long_first_user_message_is_exported_in_full(home, tmp_path):
    """The exporter's 20 000 cap must reach the normaliser, not bundle's 4 000."""
    body = "P" * 12_000
    _write_lines(
        home["runs"] / "run-a" / "sessions" / "sess-a.jsonl", [_row("user", body)]
    )
    out = tmp_path / "long.jsonl"
    _export(home, out)
    record = _by_id(_records(out), "run-a")
    transcript = record["nodes"][0]["transcript"]
    assert transcript[0]["role"] == "user"
    assert transcript[0]["blocks"][0]["text"] == body


def test_target_repo_names_the_repo_not_the_worktree_slug(home, tmp_path):
    _write_json(home["runs"] / "run-a" / "run_profile.json", {
        "recipe": "framework-edit",
        "task_class": "framework-edit",
        "user_goal": "Ship the exporter",
        "success_criteria": ["it exports"],
        "roots": {
            "home": "/Volumes/docker-ssd/ps/mini-ork/.mini-ork",
            "target": "/Volumes/docker-ssd/ps/mini-ork-worktrees/ti-m1b1-export-quality",
        },
    })
    out = tmp_path / "worktree.jsonl"
    _export(home, out)
    assert _by_id(_records(out), "run-a")["target_repo"] == "mini-ork"


def test_export_episodes_repos_allow_and_private_set_the_secure_tier(home, tmp_path):
    """``repos_allow`` filters by target repo and ``private`` sets 0o700/0o600."""
    _write_json(home["runs"] / "run-b" / "run_profile.json", {
        "recipe": "code-fix",
        "task_class": "code-fix",
        "user_goal": "Ship the exporter",
        "success_criteria": ["it exports"],
        "roots": {"target": "/repos/other"},
    })
    out_dir = tmp_path / "secure"
    out = out_dir / "episodes-export.jsonl"
    manifest = _export(home, out, run_ids=["run-a", "run-b"],
                       repos_allow=[TARGET_NAME], private=True)

    assert manifest["exported"] == 1, manifest
    assert [record["run_id"] for record in _records(out)] == ["run-a"]
    assert any(
        entry.get("reason") == "target repo not allowlisted"
        and entry.get("run_id") == "run-b"
        for entry in manifest.get("skipped") or []
    ), manifest.get("skipped")
    assert stat.S_IMODE(out_dir.stat().st_mode) == 0o700, oct(
        stat.S_IMODE(out_dir.stat().st_mode)
    )
    assert stat.S_IMODE(out.stat().st_mode) == 0o600, oct(
        stat.S_IMODE(out.stat().st_mode)
    )
    manifest_file = Path(str(out) + ".manifest.json")
    assert stat.S_IMODE(manifest_file.stat().st_mode) == 0o600, oct(
        stat.S_IMODE(manifest_file.stat().st_mode)
    )


def test_private_leaves_a_pre_existing_parent_directory_alone(home, tmp_path):
    """``private`` must not lock a directory it did not create (e.g. ``~``)."""
    parent = tmp_path / "shared"
    parent.mkdir()
    parent.chmod(0o755)
    out = parent / "episodes-export.jsonl"
    _export(home, out, run_ids=["run-a"], private=True)

    assert stat.S_IMODE(parent.stat().st_mode) == 0o755, oct(
        stat.S_IMODE(parent.stat().st_mode)
    )
    assert stat.S_IMODE(out.stat().st_mode) == 0o600


def test_private_creates_missing_nested_directories_0o700(home, tmp_path):
    out = tmp_path / "a" / "b" / "episodes-export.jsonl"
    _export(home, out, run_ids=["run-a"], private=True)

    assert stat.S_IMODE((tmp_path / "a").stat().st_mode) == 0o700
    assert stat.S_IMODE((tmp_path / "a" / "b").stat().st_mode) == 0o700


def test_manifest_sha256_matches_the_jsonl(home, tmp_path):
    out = tmp_path / "manifest.jsonl"
    manifest = _export(home, out)
    on_disk = json.loads(Path(str(out) + ".manifest.json").read_text(encoding="utf-8"))

    assert on_disk["sha256"] == hashlib.sha256(out.read_bytes()).hexdigest()
    assert manifest["sha256"] == on_disk["sha256"]
    assert manifest["exported"] == 3
    assert manifest["label_counts"] == {"imitate": 1, "negative": 1, "unlabelled": 1}


def test_cli_export_prints_summary_and_exits_zero(home, tmp_path, capsys):
    out = tmp_path / "cli.jsonl"
    assert traceotter.main(["export", "--out", str(out)]) == 0
    blob = capsys.readouterr().out
    assert re.search(
        r"exported\s+3\s+runs\s*\(\s*imitate\s+1\s*,\s*negative\s+1\s*,"
        r"\s*unlabelled\s+1\s*\)\s*;\s*refused\s+0\s*;\s*skipped\s+0\s*->\s*.+$",
        blob, re.MULTILINE,
    )
    assert out.exists()
    assert Path(str(out) + ".manifest.json").exists()


def test_cli_missing_db_exits_two(home, tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("MINI_ORK_DB", str(tmp_path / "absent.db"))
    assert traceotter.main(["export", "--out", str(tmp_path / "x.jsonl")]) == 2
    assert re.search(r"(?i)\b(db|database|sqlite)\b", capsys.readouterr().err)


@pytest.mark.parametrize("raw,word", [
    ({"pass": True}, "pass"),
    ({"pass": False}, "fail"),
    ({"verdict": "approved"}, "pass"),
    ({"verdict": "PASSED"}, "pass"),
    ({"verdict": "failed"}, "fail"),
    ({"verdict": "needs_revision"}, "needs_revision"),
    ({}, None),
])
def test_every_runtime_verdict_spelling_is_normalised(raw, word):
    assert episodes._verdict_word(raw) == word


def test_a_boolean_only_verdict_file_still_labels_the_run(home, tmp_path):
    _write_json(home["runs"] / "run-c" / "verdict.json", {"pass": False})
    out = tmp_path / "episodes.jsonl"
    _export(home, out, run_ids=["run-c"])
    record = _by_id(_records(out), "run-c")
    assert record["run_verdict"]["verdict"] == "fail"
    assert record["label"]["negative"] is True


def test_a_retried_node_is_exported_once_with_its_latest_attempt(home, tmp_path):
    con = sqlite3.connect(str(home["db"]))
    con.execute(
        "INSERT INTO execution_traces (trace_id, run_id, agent_version_id, verifier_output,"
        " status, reward_g, process_reward) VALUES (?,?,?,?,?,?,?)",
        ("t-a-3", "run-a", "lane-retry", json.dumps({"node_id": "implementer",
                                                     "node_type": "implementer"}),
         "success-attempt-2", 0.4, 0.5))
    con.commit()
    con.close()
    out = tmp_path / "episodes.jsonl"
    _export(home, out, run_ids=["run-a"])
    record = _by_id(_records(out), "run-a")
    implementers = [n for n in record["nodes"] if n["node_id"] == "implementer"]
    assert len(implementers) == 1
    assert implementers[0]["status"] == "success-attempt-2"
    assert implementers[0]["lane"] == "lane-retry"


def test_a_clipped_diff_is_marked(home, tmp_path, monkeypatch):
    monkeypatch.setattr(episodes, "MAX_RECORD_BYTES", 4_000)
    out = tmp_path / "episodes.jsonl"
    _export(home, out, run_ids=["run-b"])
    assert _by_id(_records(out), "run-b")["diff"].endswith("[clipped]")


def test_dropped_transcript_messages_leave_a_notice(home, tmp_path, monkeypatch):
    monkeypatch.setattr(episodes, "MAX_RECORD_BYTES", 600)
    out = tmp_path / "episodes.jsonl"
    _export(home, out, run_ids=["run-a"])
    record = _by_id(_records(out), "run-a")
    notices = [m for n in record["nodes"] for m in n["transcript"] if m.get("role") == "notice"]
    assert notices and "dropped" in notices[0]["blocks"][0]["text"]


# ── node session ids, probe runs, manifest producer ─────────────────────────

def _insert_probe_run(home, run_id="run-p", recipe="code-fix__probe_123_0"):
    """Add a probe-scorer arm inside the test, so the shared fixtures keep
    their run counts (run-a/b/c) unchanged."""
    run_dir = home["runs"] / run_id
    _profile(run_dir, "code-fix")
    _write_json(run_dir / "verdict.json",
                {"verdict": "pass", "levels": {"evidence": True}, "levels_ok": True})
    created = RUN_C + 1000
    con = sqlite3.connect(str(home["db"]))
    try:
        con.execute(
            "INSERT INTO task_runs (id, task_class, recipe, status, verdict,"
            " cost_usd, created_at, updated_at, ended_at) VALUES (?,?,?,?,?,?,?,?,?)",
            (run_id, "code_fix", recipe, "published", "APPROVE", 0.0,
             created, created, created + 60),
        )
        con.execute(
            "INSERT INTO execution_traces (trace_id, run_id, agent_version_id,"
            " verifier_output, status, reward_g, process_reward)"
            " VALUES (?,?,?,?,?,?,?)",
            (f"t-{run_id}", run_id, "lane-impl",
             json.dumps({"node_id": "implementer", "node_type": "implementer"}),
             "success", 1.0, 0.75),
        )
        con.commit()
    finally:
        con.close()


def _node(record, node_id):
    return next(n for n in record["nodes"] if n["node_id"] == node_id)


def test_node_dicts_carry_the_session_id(home, tmp_path):
    out = tmp_path / "session-ids.jsonl"
    _export(home, out)
    records = _records(out)

    assert _node(_by_id(records, "run-a"), "implementer")["session_id"] == "sess-a"
    assert _node(_by_id(records, "run-b"), "implementer")["session_id"] is None


def test_every_record_has_a_probe_field_null_for_ordinary_runs(home, tmp_path):
    out = tmp_path / "probe.jsonl"
    _export(home, out)
    records = _records(out)

    assert all("probe" in record for record in records)
    assert _by_id(records, "run-a")["probe"] is None


def test_probe_run_is_skipped_by_default_and_exported_when_asked(home, tmp_path):
    _insert_probe_run(home)
    out = tmp_path / "default.jsonl"
    manifest = _export(home, out)

    assert "run-p" not in [record["run_id"] for record in _records(out)]
    entry = next(e for e in manifest["skipped"] if e["run_id"] == "run-p")
    assert "probe" in entry["reason"]

    included = tmp_path / "included.jsonl"
    _export(home, included, include_probes=True)
    assert _by_id(_records(included), "run-p")["probe"] == {"base_recipe": "code-fix"}


def test_manifest_carries_the_producer_block(home, tmp_path):
    out = tmp_path / "producer.jsonl"
    manifest = _export(home, out)
    producer = manifest["producer"]

    assert producer["name"] == "mini-ork"
    assert producer["version"]
    assert producer["url"] == "https://github.com/SourceShift/mini-ork"


def test_cli_include_probes_exports_the_probe_run(home, tmp_path, capsys):
    _insert_probe_run(home)
    out = tmp_path / "cli-probe.jsonl"
    assert traceotter.main(["export", "--include-probes", "--out", str(out)]) == 0
    assert "run-p" in [record["run_id"] for record in _records(out)]
    blob = capsys.readouterr().out
    assert re.search(r"exported\s+4\s+runs.*skipped\s+0\s*->", blob), blob

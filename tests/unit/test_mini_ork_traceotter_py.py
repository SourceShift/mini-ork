"""Unit tests: mini_ork.cli.traceotter.

The distill step shells out to a separate TraceOtter venv, so these probes use
a recording stub in place of `<traceotter_home>/.venv/bin/python`: it records
its argv and cwd, writes the artefacts the render functions read, and exits
with ``$STUB_RC``. No real checkout, no network, no operator-local path.

Covers the kickoff cases (a)-(f): missing configuration, the export-fed
pipeline, stderr surfacing, the secure tier's allowlist and modes, and a bad
tier. The render functions are unit-checked against a fixture OUT dir.
"""
from __future__ import annotations

import json
import os
import re
import shutil
import sqlite3
import stat
import time
from pathlib import Path

import pytest
import yaml

from mini_ork.cli import traceotter

REPO = Path(__file__).resolve().parents[2]
_NOW = int(time.time())

# A stand-in for `<traceotter_home>/.venv/bin/python`. Records how it was
# invoked at `<traceotter_home>/record.json`, writes the artefacts the render
# functions read, then echoes $STUB_STDERR and exits with $STUB_RC.
STUB_SOURCE = '''#!/usr/bin/env python3
import json
import os
import sys

argv = sys.argv[1:]
record = {"argv": argv, "cwd": os.getcwd()}


def _value(flag):
    for index, item in enumerate(argv):
        if item == flag and index + 1 < len(argv):
            return argv[index + 1]
        if item.startswith(flag + "="):
            return item[len(flag) + 1:]
    return None


export_arg = _value("--mini-ork-export")
out_arg = _value("--out")
record["export_arg"] = export_arg
record["out_arg"] = out_arg
record["export_exists"] = bool(export_arg) and os.path.isfile(export_arg)
record["export_text"] = ""
if record["export_exists"]:
    with open(export_arg, encoding="utf-8") as handle:
        record["export_text"] = handle.read()

if out_arg:
    os.makedirs(out_arg, exist_ok=True)
    episode = {
        "outcome": {"costUsd": 1.0, "toolCalls": 2, "toolErrors": 0,
                    "status": "completed", "testsPassed": True},
        "labels": {"shouldImitate": True, "processScore": 0.9},
    }
    with open(os.path.join(out_arg, "episodes.jsonl"), "w", encoding="utf-8") as handle:
        handle.write(json.dumps(episode) + "\\n")
    with open(os.path.join(out_arg, "report.json"), "w", encoding="utf-8") as handle:
        json.dump({"skills": 1,
                   "llamafactory": {"examples": 3, "dataset": "dataset.jsonl",
                                    "train_command": "llamafactory-cli train"}},
                  handle)
    with open(os.path.join(out_arg, "skills.json"), "w", encoding="utf-8") as handle:
        json.dump([{"skillId": "s1", "procedure": ["step one", "step two"],
                    "support": 2, "sourceEpisodeIds": ["run-app"]}], handle)

root = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
with open(os.path.join(root, "record.json"), "w", encoding="utf-8") as handle:
    json.dump(record, handle)

sys.stderr.write(os.environ.get("STUB_STDERR", ""))
sys.exit(int(os.environ.get("STUB_RC", "0")))
'''


# ── fixtures ────────────────────────────────────────────────────────────────

@pytest.fixture(scope="module")
def state_db_template(tmp_path_factory):
    """A real mini-ork state DB (the repo's own migrations) with two runs."""
    from mini_ork.stores.migrate import init_db

    base = tmp_path_factory.mktemp("state-db")
    db = base / "state.db"
    rc, _out, err = init_db(str(db), root=str(REPO))
    assert rc == 0, err
    con = sqlite3.connect(str(db))
    for run_id in ("run-app", "run-other"):
        con.execute(
            "INSERT INTO task_runs (id, task_class, recipe, status, verdict, "
            "created_at, updated_at, ended_at, kickoff_path) "
            "VALUES (?,?,?,?,?,?,?,?,?)",
            (run_id, "code_fix", "code-fix", "published", "APPROVE",
             _NOW, _NOW, _NOW, str(base / "kickoff.md")),
        )
    con.commit()
    con.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    con.execute("PRAGMA journal_mode=DELETE")
    con.close()
    return db


@pytest.fixture
def home(tmp_path, state_db_template, monkeypatch):
    """A temp mini-ork home: a state DB, two run dirs, no traceotter config."""
    root = tmp_path / "home"
    (root / "runs").mkdir(parents=True)
    shutil.copy2(state_db_template, root / "state.db")
    for run_id, repo in (("run-app", "app"), ("run-other", "other")):
        run_dir = root / "runs" / run_id
        run_dir.mkdir()
        (run_dir / "run_profile.json").write_text(
            json.dumps({
                "user_goal": "ship the thing",
                "success_criteria": ["it works"],
                "roots": {"target": f"/repos/{repo}"},
            }),
            encoding="utf-8",
        )
    monkeypatch.setenv("MINI_ORK_HOME", str(root))
    monkeypatch.setenv("MINI_ORK_DB", str(root / "state.db"))
    monkeypatch.setenv("MINI_ORK_ROOT", str(REPO))
    monkeypatch.delenv("TRACEOTTER_HOME", raising=False)
    return root


def _make_fake_traceotter(root):
    py = root / ".venv" / "bin" / "python"
    py.parent.mkdir(parents=True, exist_ok=True)
    py.write_text(STUB_SOURCE, encoding="utf-8")
    py.chmod(0o755)
    return {"root": root, "python": py, "record": root / "record.json"}


@pytest.fixture
def fake_traceotter(tmp_path, monkeypatch):
    monkeypatch.setenv("STUB_RC", "0")
    monkeypatch.delenv("STUB_STDERR", raising=False)
    return _make_fake_traceotter(tmp_path / "TraceOtter")


def _write_config(home, traceotter_home=None, tier="simple", repos_allow=None,
                  out_dir=None):
    document = {}
    if traceotter_home is not None:
        document["traceotter_home"] = str(traceotter_home)
    export = {"tier": tier}
    if repos_allow is not None:
        export["repos_allow"] = list(repos_allow)
    export["out_dir"] = out_dir
    document["export"] = export
    path = home / "config" / "traceotter.yaml"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(yaml.safe_dump(document, sort_keys=False), encoding="utf-8")
    return path


def _real(path):
    return os.path.realpath(str(path))


def _flag_value(argv, flag):
    for index, item in enumerate(argv):
        if item == flag and index + 1 < len(argv):
            return argv[index + 1]
        if item.startswith(flag + "="):
            return item[len(flag) + 1:]
    return None


def _records(out_dir, name="episodes-export.jsonl"):
    path = Path(out_dir) / name
    if not path.exists():
        return []
    return [
        json.loads(line)
        for line in path.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]


def _manifest_path(out_dir):
    candidates = sorted(
        p for p in Path(out_dir).iterdir() if p.is_file() and "manifest" in p.name
    )
    assert candidates, f"no manifest file under {out_dir}"
    for candidate in candidates:
        if "episodes-export" in candidate.name:
            return candidate
    return candidates[0]


def _combined(capsys):
    captured = capsys.readouterr()
    return captured.out + captured.err


# ── cases (a)-(f) ───────────────────────────────────────────────────────────

def test_no_traceotter_home_anywhere_exits_2(home, capsys):
    """(a) Neither TRACEOTTER_HOME nor a config home is set → exit 2 naming both."""
    rc = traceotter.main(["analytics"])
    text = _combined(capsys)
    assert rc == 2, f"expected exit 2, got {rc}; output={text!r}"
    assert "TRACEOTTER_HOME" in text, text
    assert re.search(r"traceotter_home", text), text


def test_missing_traceotter_venv(tmp_path, monkeypatch):
    """An explicit env home without a usable .venv still exits 2."""
    root = tmp_path / "home"
    (root / "runs").mkdir(parents=True)
    monkeypatch.setenv("TRACEOTTER_HOME", str(tmp_path / "nope"))
    monkeypatch.setenv("MINI_ORK_HOME", str(root))
    monkeypatch.setenv("MINI_ORK_DB", str(root / "state.db"))
    assert traceotter.main([]) == 2


def test_missing_runs(tmp_path, monkeypatch):
    """A configured home but no runs dir exits 2 (no hard-coded default)."""
    fake = _make_fake_traceotter(tmp_path / "TraceOtter")
    home = tmp_path / "home"
    home.mkdir()  # no runs/ subdir
    monkeypatch.setenv("TRACEOTTER_HOME", str(fake["root"]))
    monkeypatch.setenv("MINI_ORK_HOME", str(home))
    monkeypatch.setenv("MINI_ORK_DB", str(home / "state.db"))
    monkeypatch.delenv("STUB_RC", raising=False)
    assert traceotter.main([]) == 2


def test_pipeline_gets_the_export_file_and_cwd(home, fake_traceotter, tmp_path,
                                               capsys):
    """(b) The pipeline gets --mini-ork-export (never --mini-ork) and cwd=home."""
    out_dir = tmp_path / "out"
    _write_config(home, traceotter_home=fake_traceotter["root"], tier="simple",
                  out_dir=str(out_dir))
    rc = traceotter.main(["analytics"])
    text = _combined(capsys)
    assert rc == 0, f"expected 0, got {rc}; output={text!r}"
    assert fake_traceotter["record"].exists(), "the TraceOtter pipeline never ran"
    record = json.loads(fake_traceotter["record"].read_text(encoding="utf-8"))
    argv = record["argv"]
    assert "--mini-ork" not in argv, argv
    assert not any(item.startswith("--mini-ork=") for item in argv), argv
    export_arg = _flag_value(argv, "--mini-ork-export")
    assert export_arg is not None, argv
    assert _real(export_arg) == _real(out_dir / "episodes-export.jsonl"), export_arg
    assert _flag_value(argv, "--out") is not None, argv
    assert _real(record["cwd"]) == _real(fake_traceotter["root"]), record["cwd"]
    assert "-m" in argv and "traceotter.cli" in argv, argv
    assert "--json" in argv and "pipeline" in argv, argv
    assert record["export_exists"], "the pipeline was handed no readable export"


def test_a_relative_out_dir_is_handed_over_absolute(home, fake_traceotter,
                                                    tmp_path, monkeypatch, capsys):
    """A relative export.out_dir must not resolve against TraceOtter's cwd."""
    monkeypatch.chdir(tmp_path)
    _write_config(home, traceotter_home=fake_traceotter["root"], tier="simple",
                  out_dir=".traceotter/local")
    rc = traceotter.main(["analytics"])
    text = _combined(capsys)
    assert rc == 0, f"expected 0, got {rc}; output={text!r}"
    record = json.loads(fake_traceotter["record"].read_text(encoding="utf-8"))
    export_arg = _flag_value(record["argv"], "--mini-ork-export")
    out_arg = _flag_value(record["argv"], "--out")
    expected = tmp_path / ".traceotter" / "local"
    assert os.path.isabs(export_arg), export_arg
    assert os.path.isabs(out_arg), out_arg
    assert _real(export_arg) == _real(expected / "episodes-export.jsonl"), export_arg
    assert _real(out_arg) == _real(expected), out_arg
    assert record["export_exists"], "the pipeline was handed no readable export"


def test_a_relative_traceotter_home_is_handed_over_absolute(
        home, tmp_path, monkeypatch, capsys):
    """A relative TRACEOTTER_HOME must not resolve against the child's cwd."""
    fake = _make_fake_traceotter(tmp_path / "vendor" / "TraceOtter")
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("TRACEOTTER_HOME", "vendor/TraceOtter")
    _write_config(home, tier="simple", out_dir="out")
    rc = traceotter.main(["analytics"])
    text = _combined(capsys)
    assert rc == 0, f"expected 0, got {rc}; output={text!r}"
    assert fake["record"].exists(), "the relative TraceOtter home never ran"


def test_nonzero_exit_reports_rc_and_stderr(home, fake_traceotter, tmp_path,
                                            monkeypatch, capsys):
    """(c) A stub rc=3 with stderr makes main return 1 and print that stderr."""
    _write_config(home, traceotter_home=fake_traceotter["root"], tier="simple",
                  out_dir=str(tmp_path / "out"))
    monkeypatch.setenv("STUB_RC", "3")
    monkeypatch.setenv("STUB_STDERR", "stub blew up\nsecond detail line\n")
    rc = traceotter.main(["analytics"])
    text = _combined(capsys)
    assert rc == 1, f"expected 1, got {rc}; output={text!r}"
    assert "[traceotter] distill failed (rc=3)" in text, text
    assert "stub blew up" in text, text


def test_stderr_tail_is_the_last_forty_lines(home, fake_traceotter, tmp_path,
                                             monkeypatch, capsys):
    _write_config(home, traceotter_home=fake_traceotter["root"], tier="simple",
                  out_dir=str(tmp_path / "out"))
    monkeypatch.setenv("STUB_RC", "3")
    monkeypatch.setenv(
        "STUB_STDERR", "\n".join(f"LINE-{n:04d}" for n in range(1, 61)) + "\n"
    )
    rc = traceotter.main(["analytics"])
    text = _combined(capsys)
    assert rc == 1, text
    assert "LINE-0060" in text and "LINE-0021" in text, text
    assert "LINE-0020" not in text and "LINE-0001" not in text, text


def test_secure_empty_allowlist_exits_2(home, fake_traceotter, tmp_path, capsys):
    """(d) tier: secure with an empty repos_allow → exit 2, nothing exported."""
    out_dir = tmp_path / "out"
    _write_config(home, traceotter_home=fake_traceotter["root"], tier="secure",
                  repos_allow=[], out_dir=str(out_dir))
    rc = traceotter.main(["analytics"])
    text = _combined(capsys)
    assert rc == 2, f"expected exit 2, got {rc}; output={text!r}"
    assert not fake_traceotter["record"].exists(), "the pipeline ran despite a bad config"
    assert _records(out_dir) == [], "runs were exported despite an empty allowlist"


def test_secure_tier_filters_and_sets_modes(home, fake_traceotter, tmp_path,
                                            capsys):
    """(e) Only allowlisted repos are exported, and modes are 0o700/0o600."""
    out_dir = tmp_path / "out"
    _write_config(home, traceotter_home=fake_traceotter["root"], tier="secure",
                  repos_allow=["app"], out_dir=str(out_dir))
    rc = traceotter.main(["analytics"])
    text = _combined(capsys)
    assert rc == 0, f"expected 0, got {rc}; output={text!r}"
    assert [r["run_id"] for r in _records(out_dir)] == ["run-app"]
    manifest = json.loads(_manifest_path(out_dir).read_text(encoding="utf-8"))
    assert any(
        entry.get("reason") == "target repo not allowlisted"
        and "other" in str(entry.get("run_id", ""))
        for entry in (manifest.get("skipped") or [])
    ), manifest.get("skipped")
    assert stat.S_IMODE(Path(out_dir).stat().st_mode) == 0o700, oct(
        stat.S_IMODE(Path(out_dir).stat().st_mode)
    )
    export_file = out_dir / "episodes-export.jsonl"
    assert stat.S_IMODE(export_file.stat().st_mode) == 0o600, oct(
        stat.S_IMODE(export_file.stat().st_mode)
    )
    assert stat.S_IMODE(_manifest_path(out_dir).stat().st_mode) == 0o600, oct(
        stat.S_IMODE(_manifest_path(out_dir).stat().st_mode)
    )


def test_all_under_secure_warns_that_the_allowlist_does_not_apply(
        home, fake_traceotter, tmp_path, capsys):
    """(e2) --all keeps its behaviour but says repos_allow does not scope it."""
    _write_config(home, traceotter_home=fake_traceotter["root"], tier="secure",
                  repos_allow=["app"], out_dir=str(tmp_path / "out"))
    rc = traceotter.main(["--all"])
    text = _combined(capsys)
    assert rc == 0, f"expected 0, got {rc}; output={text!r}"
    assert "warning" in text.lower(), text
    assert "repos_allow" in text, text


def test_bogus_tier_exits_2(home, fake_traceotter, tmp_path, capsys):
    """(f) A tier other than simple/secure → exit 2."""
    _write_config(home, traceotter_home=fake_traceotter["root"], tier="bogus",
                  out_dir=str(tmp_path / "out"))
    rc = traceotter.main(["analytics"])
    text = _combined(capsys)
    assert rc == 2, f"expected exit 2, got {rc}; output={text!r}"
    assert "tier" in text.lower(), text


def test_a_config_that_is_not_a_mapping_exits_2(home, fake_traceotter, tmp_path,
                                                capsys):
    config = home / "config" / "traceotter.yaml"
    config.parent.mkdir(parents=True, exist_ok=True)
    config.write_text(yaml.safe_dump(["not", "a", "mapping"]), encoding="utf-8")
    rc = traceotter.main(["analytics"])
    assert rc == 2, _combined(capsys)


def test_the_environment_wins_over_the_config(home, tmp_path, monkeypatch,
                                              capsys):
    from_env = _make_fake_traceotter(tmp_path / "from-env")
    from_config = _make_fake_traceotter(tmp_path / "from-config")
    monkeypatch.setenv("TRACEOTTER_HOME", str(from_env["root"]))
    _write_config(home, traceotter_home=from_config["root"], tier="simple",
                  out_dir=str(tmp_path / "out"))
    monkeypatch.setenv("STUB_RC", "0")
    rc = traceotter.main(["analytics"])
    assert rc == 0, _combined(capsys)
    assert from_env["record"].exists(), "the env TraceOtter home was not used"
    assert not from_config["record"].exists(), "the config TraceOtter home was used"


def test_the_default_output_directory_is_the_home_traceotter_dir(
        home, fake_traceotter, tmp_path, capsys):
    _write_config(home, traceotter_home=fake_traceotter["root"], tier="simple",
                  out_dir=None)
    rc = traceotter.main(["analytics"])
    assert rc == 0, _combined(capsys)
    argv = json.loads(fake_traceotter["record"].read_text(encoding="utf-8"))["argv"]
    export_arg = _flag_value(argv, "--mini-ork-export")
    assert _real(export_arg) == _real(home / "traceotter" / "episodes-export.jsonl")
    assert _real(_flag_value(argv, "--out")) == _real(home / "traceotter")


# ── render functions (fixture OUT dir, no subprocess) ───────────────────────

def _fixture_out(tmp_path):
    out = tmp_path / "traceotter"; out.mkdir()
    eps = [
        {"outcome": {"status": "completed", "costUsd": 1.5, "toolCalls": 10, "toolErrors": 1,
                     "testsPassed": True}, "labels": {"processScore": 0.6, "shouldImitate": True}},
        {"outcome": {"status": "partial", "costUsd": 0.5, "toolCalls": 4, "toolErrors": 0,
                     "testsPassed": None}, "labels": {"processScore": 0.4, "shouldImitate": False}},
    ]
    (out / "episodes.jsonl").write_text("\n".join(json.dumps(e) for e in eps))
    (out / "report.json").write_text(json.dumps({"skills": 7,
        "llamafactory": {"examples": "42", "dataset": "/d/ds.json", "train_command": "llamafactory-cli train x"}}))
    (out / "skills.json").write_text(json.dumps([
        {"skillId": "sk1", "support": 9, "procedure": ["do a", "then b"]},
        {"skillId": "sk2", "sourceEpisodeIds": ["e1"], "procedure": ["x"]}]))
    return str(out)


def test_render_analytics_grounded(tmp_path):
    out = _fixture_out(tmp_path)
    s = traceotter.render_analytics(out, "runs")
    assert "$2.00" in s                       # real cost sum, formatted
    assert "92.9%" in s                       # tool reliability: 14 calls, 1 err → 100*(1-1/14)
    assert "completed 1 · partial 1 · failed 0" in s
    assert "distilled skills  7" in s and "42 examples" in s
    assert "clean-imitate     1" in s         # one shouldImitate


def test_render_skills_and_dataset(tmp_path):
    out = _fixture_out(tmp_path)
    sk = traceotter.render_skills(out)
    assert "2 distilled skills" in sk and "sk1" in sk and "do a → then b" in sk
    ds = traceotter.render_dataset(out)
    assert "SFT examples: 42" in ds and "llamafactory-cli train x" in ds

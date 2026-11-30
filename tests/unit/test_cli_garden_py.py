"""Unit + native-integration tests for ``mini_ork.cli.garden``.

The unit tests drive the ported logic against tmp fixtures (recipes tree,
.mini-ork home, target repo) and assert the exact stderr/stdout/exit-code
contract of the retired ``bin/mini-ork-garden``. The integration tests prove
``mini-ork garden`` is dispatched natively (registered in ``_NATIVE_SUBS``,
native dispatch — ``_EXEC_SUBS`` is deleted) and that ``python3 -m mini_ork.cli.garden
--help`` exits 0 without any ``bin/mini-ork-*`` entrypoint.
"""
from __future__ import annotations

import json
import os
import shutil
import sqlite3
import subprocess
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

import pytest

from mini_ork.cli import garden
from mini_ork.cli import main as cli

REPO = Path(__file__).resolve().parents[2]


# ── fixtures / helpers ────────────────────────────────────────────────────────

@pytest.fixture
def env(tmp_path, monkeypatch):
    """Isolated (root, home, target_repo) wired through the env contract."""
    root = tmp_path / "root"
    home = tmp_path / "home"
    target = tmp_path / "target"
    for sub in (root / "recipes", root / "lib", root / "bin", home, target):
        sub.mkdir(parents=True)
    monkeypatch.setenv("MINI_ORK_ROOT", str(root))
    monkeypatch.setenv("MINI_ORK_HOME", str(home))
    monkeypatch.setenv("MINI_ORK_TARGET_REPO", str(target))
    # The inert-mechanism check resolves MINI_ORK_DB before $home/state.db, so an
    # ambient value would point the fixture at a real database.
    monkeypatch.delenv("MINI_ORK_DB", raising=False)
    # The drift checks describe an *established* install: its instruments were
    # registered before the 30-day grace window opened and it has a first run,
    # so dormancy is judged exactly as it was before the grace window shipped.
    # The window itself is exercised by the dedicated dormant tests below.
    from mini_ork.verify import instrument_registry

    monkeypatch.setattr(instrument_registry, "REGISTRY_EPOCH", "2020-01-01")
    _task_runs(home, [time.time() - 400 * 86400])
    return root, home, target


def _contract(recipe_dir: Path, outputs: list[str]) -> None:
    recipe_dir.mkdir(parents=True, exist_ok=True)
    (recipe_dir / "artifact_contract.yaml").write_text(
        "outputs:\n" + "".join(f"  - {o}\n" for o in outputs), encoding="utf-8")


def _ts() -> str:
    """A ``created_at`` inside the recency window, in the DB's own format."""
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.000Z")


def _db(home: Path, rows: list[tuple]) -> None:
    """``home/state.db`` with the ``execution_traces`` columns garden reads.

    Each row is ``(task_class, lane, margin, predicted_error, route_source,
    created_at)`` — ``None`` where the column is unset, which is how the real
    trace writer leaves a route the router never calibrated.
    """
    con = sqlite3.connect(home / "state.db")
    con.execute(
        "CREATE TABLE execution_traces (task_class TEXT, agent_version_id TEXT, "
        "route_margin REAL, predicted_error REAL, route_source TEXT, "
        "created_at TEXT, status TEXT)")
    for task_class, lane, margin, pred, source, created in rows:
        con.execute("INSERT INTO execution_traces VALUES (?,?,?,?,?,?,?)",
                    (task_class, lane, margin, pred, source, created, "success"))
    con.commit()
    con.close()


def _task_runs(home: Path, created_ats: list[float]) -> None:
    """Replace ``home/state.db``'s ``task_runs`` rows with one per timestamp.

    ``created_at`` is a unix timestamp (db/migrations/0013), which is what the
    dormant check's install-age probe reads. An empty list means the install
    has never run a task.
    """
    con = sqlite3.connect(home / "state.db")
    try:
        con.execute(
            "CREATE TABLE IF NOT EXISTS task_runs (id TEXT PRIMARY KEY, "
            "task_class TEXT, kickoff_path TEXT, created_at INTEGER, "
            "updated_at INTEGER)")
        con.execute("DELETE FROM task_runs")
        for index, when in enumerate(created_ats):
            con.execute("INSERT INTO task_runs VALUES (?,?,?,?,?)",
                        (f"run-{index}", "spec", "/tmp/kickoff.md",
                         int(when), int(when)))
        con.commit()
    finally:
        con.close()


# ── usage / arg parsing ───────────────────────────────────────────────────────

def test_help_to_stdout(capsys):
    assert garden.main(["--help"]) == 0
    assert capsys.readouterr().out == garden.HELP_TEXT
    assert garden.main(["-h"]) == 0
    assert capsys.readouterr().out == garden.HELP_TEXT


def test_usage_errors(capsys):
    assert garden.main(["--nope"]) == 2
    captured = capsys.readouterr()
    assert captured.err == f"Unknown flag: --nope\n{garden.HELP_TEXT}"
    assert garden.main(["positional"]) == 2
    captured = capsys.readouterr()
    assert captured.err == f"Unexpected argument: positional\n{garden.HELP_TEXT}"


# ── checks ────────────────────────────────────────────────────────────────────

def _without_dormant_warnings(stderr: str) -> str:
    """Stderr minus the advisory dormant-instrument warnings.

    Contract 4 prints one uncounted warning per dormant instrument on *any*
    home, so the unrelated-check tests filter that pair of lines out.
    """
    kept: list[str] = []
    dropping_fix = False
    for line in stderr.splitlines():
        if line.startswith("[warning] verification instrument dormant:"):
            dropping_fix = True
            continue
        if dropping_fix and line.startswith("          Fix: "):
            dropping_fix = False
            continue
        dropping_fix = False
        kept.append(line)
    return "\n".join(kept)


def test_clean_tree(env, capsys):
    assert garden.main([]) == 0
    captured = capsys.readouterr()
    assert captured.out == "garden: clean\n"
    assert _without_dormant_warnings(captured.err) == ""


def test_output_collision_is_error(env, capsys):
    root, _home, _target = env
    _contract(root / "recipes" / "r-one", ["dist/app.js"])
    _contract(root / "recipes" / "r-two", ["dist/app.js"])
    assert garden.main([]) == 1
    captured = capsys.readouterr()
    assert ("[error]   output collision: 'dist/app.js' used by r-one,r-two\n"
            "          Fix: use recipe-specific output paths in artifact_contract.yaml\n"
            ) in captured.err
    assert captured.err.endswith("garden: 1 error(s), 0 warning(s), 0 info\n")


def test_run_dir_internal_outputs_are_shared_not_collisions(env, capsys):
    root, _home, _target = env
    _contract(root / "recipes" / "r-one", ["${MINI_ORK_RUN_DIR}/out.md"])
    _contract(root / "recipes" / "r-two", ["${MINI_ORK_RUN_DIR}/out.md"])
    assert garden.main([]) == 0
    assert capsys.readouterr().out == "garden: clean\n"


def test_dict_form_outputs_collide(env, capsys):
    root, _home, _target = env
    for name in ("r-one", "r-two"):
        d = root / "recipes" / name
        d.mkdir(parents=True)
        (d / "artifact_contract.yaml").write_text(
            "outputs:\n  - path: dist/app.js\n", encoding="utf-8")
    assert garden.main([]) == 1
    assert "output collision: 'dist/app.js' used by r-one,r-two" in capsys.readouterr().err


def test_oversize_prompt_and_workflow_warnings_and_strict(env, capsys):
    root, _home, _target = env
    recipe = root / "recipes" / "r"
    (recipe / "prompts").mkdir(parents=True)
    (recipe / "prompts" / "big.md").write_bytes(b"x" * (33 * 1024 + 1))
    (recipe / "workflow.yaml").write_bytes(b"y" * (17 * 1024 + 1))

    assert garden.main([]) == 0
    captured = capsys.readouterr()
    assert f"[warning] recipe prompt exceeds 32 KiB: {recipe}/prompts/big.md (33 KiB)\n" in captured.err
    assert "          Fix: split detail into recipes/<name>/prompts/references/\n" in captured.err
    assert f"[warning] recipe workflow exceeds 16 KiB: {recipe}/workflow.yaml (17 KiB)\n" in captured.err
    assert "          Fix: decompose into smaller nodes or move detail to references/\n" in captured.err
    assert captured.err.endswith("garden: 0 error(s), 2 warning(s), 0 info\n")

    assert garden.main(["--strict"]) == 1
    captured = capsys.readouterr()
    assert captured.err.endswith("garden: 0 error(s), 2 warning(s), 0 info (strict mode)\n")


def test_prompt_exactly_at_cap_is_clean(env, capsys):
    root, _home, _target = env
    recipe = root / "recipes" / "r"
    recipe.mkdir(parents=True)
    (recipe / "ok.md").write_bytes(b"x" * (32 * 1024))  # 32 KiB is NOT > 32
    assert garden.main([]) == 0
    assert capsys.readouterr().out == "garden: clean\n"


def test_stale_run_dir_info(env, capsys):
    _root, home, _target = env
    runs = home / "runs"
    runs.mkdir()
    stale = runs / "run-old"
    stale.mkdir()
    old = time.time() - 40 * 86400
    os.utime(stale, (old, old))
    fresh = runs / "run-new"
    fresh.mkdir()

    assert garden.main([]) == 0
    captured = capsys.readouterr()
    assert f"[info]    run directory older than 30 days: {stale}\n" in captured.err
    assert f"          Fix: archive or remove with 'rm -rf {stale}'\n" in captured.err
    assert "run-new" not in captured.err
    assert captured.err.endswith("garden: 0 error(s), 0 warning(s), 1 info\n")


def test_stale_run_boundary_30_days_is_not_flagged(env, capsys):
    _root, home, _target = env
    runs = home / "runs"
    runs.mkdir()
    borderline = runs / "run-30d"
    borderline.mkdir()
    exactly_30 = time.time() - 30 * 86400  # find -mtime +30 needs > 30 days
    os.utime(borderline, (exactly_30, exactly_30))
    assert garden.main([]) == 0
    assert capsys.readouterr().out == "garden: clean\n"


def test_env_var_docs_drift(env, capsys):
    root, _home, _target = env
    (root / "lib" / "x.sh").write_text("export MO_SPECIAL_THING=1\n", encoding="utf-8")
    assert garden.main([]) == 0
    captured = capsys.readouterr()
    env_doc = root / "docs" / "operator" / "env-vars.md"
    assert f"[warning] env-var documentation missing: {env_doc}\n" in captured.err
    assert f"          Fix: create {env_doc} documenting env vars\n" in captured.err
    assert captured.err.endswith("garden: 0 error(s), 1 warning(s), 0 info\n")


def test_env_var_exclusions_and_doc_present_are_clean(env, capsys):
    root, _home, _target = env
    (root / "lib" / "x.sh").write_text(
        "echo $MINI_ORK_ROOT $MINI_ORK_HOME $MINI_ORK_DB $MINI_ORK_RUN_ID\n"
        "echo $MINI_ORK_RECIPE $MINI_ORK_WORKFLOW $MINI_ORK_TASK_CLASS\n"
        "echo $MINI_ORK_PROFILE_PATH $MINI_ORK_TARGET_REPO\n"
        "echo $MINI_ORK_ENGINE_ROOT $MINI_ORK_PROJECT_HOME\n",
        encoding="utf-8")
    # Even a non-exempt var is fine when the doc file exists.
    (root / "bin" / "y").write_text("MO_EXTRA=1\n", encoding="utf-8")
    doc = root / "docs" / "operator" / "env-vars.md"
    doc.parent.mkdir(parents=True)
    doc.write_text("# env vars\n", encoding="utf-8")
    assert garden.main([]) == 0
    assert capsys.readouterr().out == "garden: clean\n"


@pytest.mark.skipif(not shutil.which("git"), reason="git not available")
def test_orphan_stash_prints_but_does_not_count(env, capsys, tmp_path):
    """bash quirk parity: the stash loop runs in a pipeline subshell, so the
    WARNINGS increment is lost — the line prints, but the summary and
    --strict ignore it."""
    _root, _home, target = env

    def git(*args: str) -> None:
        subprocess.run(["git", "-C", str(target), *args],
                       check=True, capture_output=True, text=True)

    git("init", "-q")
    git("config", "user.email", "t@example.com")
    git("config", "user.name", "t")
    (target / "f.txt").write_text("v1\n", encoding="utf-8")
    git("add", "f.txt")
    git("commit", "-qm", "init")
    (target / "f.txt").write_text("v2\n", encoding="utf-8")
    # git stash save/push prepend "On <branch>:" to the message, which the
    # bash regex ('^stash@\{N\}: wip-pre-implementer') does NOT match — the
    # verbatim-message entries the regex targets are created via stash store.
    sha = subprocess.run(["git", "-C", str(target), "stash", "create"],
                         check=True, capture_output=True, text=True).stdout.strip()
    git("stash", "store", "-m", "wip-pre-implementer node implementer", sha)

    assert garden.main([]) == 0
    captured = capsys.readouterr()
    assert ("[warning] orphaned implementer stash in target repo: "
            "stash@{0}: wip-pre-implementer node implementer\n") in captured.err
    assert ("          Fix: review and drop with 'git stash drop <stash>'\n") in captured.err
    # Quirk: warnings counter unchanged → summary reports clean.
    assert captured.out == "garden: clean\n"

    assert garden.main(["--strict"]) == 0
    assert capsys.readouterr().out == "garden: clean\n"


# ── check 6: installed-but-inert mechanisms (DB-backed) ───────────────────────

def test_absent_db_is_silent(env, capsys):
    """No state.db: the DB checks report nothing. The dormant check cannot date
    an install that never ran, so every dormant instrument is inside its grace
    window — one info line, never a warning."""
    _root, home, _target = env
    (home / "state.db").unlink()
    assert garden.main([]) == 0
    captured = capsys.readouterr()
    assert captured.out != "garden: clean\n"
    assert "[warning] verification instrument dormant:" not in captured.err
    assert "instrument(s) inside their 30-day grace window" in captured.err
    assert captured.err.endswith("garden: 0 error(s), 0 warning(s), 1 info\n")


def test_ucci_inert_below_floor_is_info_not_warning(env, capsys, monkeypatch):
    _root, home, _target = env
    monkeypatch.setenv("MO_UCCI", "1")
    monkeypatch.delenv("MO_UCCI_MIN_SAMPLES", raising=False)
    _db(home, [("code-fix", "glm", 0.40, None, None, _ts())] * 5)

    assert garden.main([]) == 0
    captured = capsys.readouterr()
    assert ("[info]    UCCI escalation installed but inert: 5 margin row(s), "
            "largest slice 5 < floor 12; the map abstains on every call\n") in captured.err
    assert ("          Fix: feed one slice 7 more margin row(s), or lower "
            "MO_UCCI_MIN_SAMPLES to smoke the path\n") in captured.err
    assert captured.err.endswith("garden: 0 error(s), 0 warning(s), 1 info\n")

    # A dormant mechanism is not drift: --strict must stay green.
    assert garden.main(["--strict"]) == 0
    assert capsys.readouterr().err.endswith("garden: 0 error(s), 0 warning(s), 1 info\n")


def test_ucci_lanes_pooled_across_a_task_class_clear_the_floor(env, capsys, monkeypatch):
    """``calibration._fit`` falls back to the task_class pooled across lanes, so
    two lanes that each miss the floor are not inert together."""
    _root, home, _target = env
    monkeypatch.setenv("MO_UCCI", "1")
    monkeypatch.delenv("MO_UCCI_MIN_SAMPLES", raising=False)
    _db(home, [("code-fix", "glm", 0.4, None, None, _ts())] * 5
             + [("code-fix", "minimax", 0.4, None, None, _ts())] * 7)

    assert garden.main([]) == 0
    assert ("UCCI escalation fitted but never fired: largest slice 12 >= floor 12, "
            "0 prediction(s), 0 escalation(s)") in capsys.readouterr().err


def test_ucci_firing_is_reported(env, capsys, monkeypatch):
    _root, home, _target = env
    monkeypatch.setenv("MO_UCCI", "1")
    when = _ts()
    _db(home, [("code-fix", "glm", 0.4, 0.9, "calibrated_escalation", when)] * 12)

    assert garden.main([]) == 0
    err = capsys.readouterr().err
    assert f"UCCI escalation fired: 12 escalation(s), last {when}" in err
    assert "inert" not in err


def test_ucci_disabled_is_reported_as_disabled(env, capsys, monkeypatch):
    """MO_UCCI=0 and "never fired" look identical in the trace columns; only one
    is drift, so the disabled case gets its own line."""
    _root, home, _target = env
    monkeypatch.setenv("MO_UCCI", "0")
    _db(home, [])

    assert garden.main([]) == 0
    err = capsys.readouterr().err
    assert "UCCI escalation disabled (MO_UCCI=0)" in err
    assert "inert" not in err


def test_foreign_db_without_traces_table_fails_open(env, capsys, monkeypatch):
    """A locked, foreign, or pre-migration DB must not be read as "0 firings"."""
    _root, home, _target = env
    monkeypatch.setenv("MO_UCCI", "1")
    con = sqlite3.connect(home / "state.db")
    con.execute("CREATE TABLE unrelated (x INTEGER)")
    con.commit()
    con.close()

    assert garden.main([]) == 0
    captured = capsys.readouterr()
    assert captured.out == "garden: clean\n"
    assert _without_dormant_warnings(captured.err) == ""


# ── native integration ────────────────────────────────────────────────────────

def test_garden_is_registered_natively():
    assert "garden" in cli._NATIVE_SUBS
    assert not hasattr(cli, "_EXEC_SUBS"), "garden must dispatch natively — the bash trampoline set is gone"
    assert "garden" in cli.SUBCOMMAND_REGISTRY


def test_garden_dispatches_via_python_m(monkeypatch):
    calls = []

    class _Done:
        returncode = 0

    monkeypatch.setattr(cli.subprocess, "run", lambda argv, **kw: (calls.append(argv), _Done())[1])
    assert cli.main(["garden", "--strict"], root=str(REPO)) == 0
    assert calls == [[sys.executable, "-m", "mini_ork.cli.garden", "--strict"]]


def test_module_help_exits_zero_without_bin_entrypoint(tmp_path):
    """``python3 -m mini_ork.cli.garden --help`` runs the module directly —
    no bin/mini-ork-garden involved (cwd is an empty tmp dir)."""
    env = {key: value for key, value in os.environ.items()
           if not key.startswith(("MINI_ORK_", "MO_"))}
    env["PYTHONPATH"] = str(REPO) + (os.pathsep + env["PYTHONPATH"]
                                     if env.get("PYTHONPATH") else "")
    run = subprocess.run(
        [sys.executable, "-m", "mini_ork.cli.garden", "--help"],
        capture_output=True, text=True, cwd=tmp_path, env=env, check=False)
    assert run.returncode == 0
    assert run.stdout == garden.HELP_TEXT
    assert run.stderr == ""


# ── dormant instruments (report-only telemetry) ──────────────────────────────

def _fresh_certify_run(home: Path, run_id: str = "run-fresh") -> Path:
    run = home / "runs" / run_id
    run.mkdir(parents=True, exist_ok=True)
    path = run / "certify_terms.json"
    path.write_text(json.dumps({"status": "ran", "mode": "shadow"}), encoding="utf-8")
    return path


def test_dormant_instruments_warn_once_and_skip_firing(env, capsys):
    from mini_ork.verify import instrument_traces

    _root, home, _target = env
    _fresh_certify_run(home)

    rows = instrument_traces.report(
        str(home), str(home / "state.db"),
        since_epoch=time.time() - garden.DORMANT_INSTRUMENT_WINDOW_DAYS * 86400)
    dormant = [row["key"] for row in rows
               if row["assessment"] == "dormant" and row["state"] != "starved"]
    starved = [row["key"] for row in rows
               if row["assessment"] == "dormant" and row["state"] == "starved"]
    firing = [row["key"] for row in rows if row["assessment"] == "firing"]
    assert {"①", "②"} <= set(firing)
    assert "③" in dormant

    assert garden.main([]) == 0
    captured = capsys.readouterr()
    warnings = [line for line in captured.err.splitlines()
                if line.startswith("[warning] verification instrument dormant:")]
    for key in dormant:
        assert sum(f"dormant: {key} " in line for line in warnings) == 1, key
    for key in firing:
        assert key not in captured.err, key
    # A starved instrument is dormant by construction (the registry says why);
    # garden leaves it to `instruments status` so the RSI garden source, which
    # harvests [warning] lines, is not filled with a known state every cycle.
    for key in starved:
        assert f"dormant: {key} " not in captured.err, key
    stray = [line for line in warnings
             if not any(f"dormant: {key} " in line for key in dormant)]
    assert not stray, stray
    # counted=False: the summary stays at zero warnings even though each dormant
    # instrument printed one.
    assert "0 error(s), 0 warning(s)" in captured.err


def test_dormant_check_warns_even_when_nothing_ever_fired(env, capsys):
    """One warning per dormant live/shadow row — including the all-silent home;
    starved rows are left to `instruments status`."""
    from mini_ork.verify import instrument_traces

    _root, home, _target = env
    assert not (home / "runs").exists()

    rows = instrument_traces.report(
        str(home), str(home / "state.db"),
        since_epoch=time.time() - garden.DORMANT_INSTRUMENT_WINDOW_DAYS * 86400)
    dormant = [row["key"] for row in rows
               if row["assessment"] == "dormant" and row["state"] != "starved"]
    starved = [row["key"] for row in rows
               if row["assessment"] == "dormant" and row["state"] == "starved"]
    assert dormant, "a home with no runs must still have dormant instruments"
    assert starved, "the fixture registry has starved instruments to exclude"

    assert garden.main([]) == 0
    captured = capsys.readouterr()
    warnings = [line for line in captured.err.splitlines()
                if line.startswith("[warning] verification instrument dormant:")]
    for key in dormant:
        assert sum(f"dormant: {key} " in line for line in warnings) == 1, key
    stray = [line for line in warnings
             if not any(f"dormant: {key} " in line for key in dormant)]
    assert not stray, stray
    for key in starved:
        assert f"dormant: {key} " not in captured.err, key
    # counted=False: the advisories do not turn the summary red.
    assert captured.out == "garden: clean\n"


# ── dormant instruments: the 30-day grace window ────────────────────────────

def _install_spec_instruments(monkeypatch, *specs) -> None:
    """Point the dormant check at synthetic rows instead of the real registry.

    Each spec is ``(key, state, assessment, since)``. The check reads traces
    through ``instrument_traces.report`` and registration dates through
    ``instrument_registry.by_key``, so both seams are patched.
    """
    from mini_ork.verify import instrument_registry, instrument_traces

    instruments = {
        key: instrument_registry.Instrument(
            key=key, name=f"Spec {key}",
            module="mini_ork/verify/spec_instrument.py", symbol="check",
            state=state, since=since)
        for key, state, _assessment, since in specs
    }
    rows = [
        {"key": key, "state": state, "traces": 0, "newest": None,
         "assessment": assessment}
        for key, state, assessment, _since in specs
    ]
    monkeypatch.setattr(instrument_registry, "by_key",
                        lambda key: instruments.get(key))
    monkeypatch.setattr(instrument_traces, "report", lambda *args, **kwargs: rows)


def _dormant_warnings(err: str) -> list[str]:
    return [line for line in err.splitlines()
            if line.startswith("[warning] verification instrument dormant:")]


def _grace_infos(err: str) -> list[str]:
    return [line for line in err.splitlines()
            if line.startswith("[info]") and "grace window" in line]


def _date_days_ago(days: float) -> str:
    return time.strftime("%Y-%m-%d", time.gmtime(time.time() - days * 86400))


def test_empty_task_runs_keeps_every_instrument_inside_its_grace_window(
        env, capsys, monkeypatch):
    """(a) An install that never ran cannot call anything dormant — even an
    instrument registered long ago, because no run has had a chance to fire."""
    _root, home, _target = env
    _task_runs(home, [])
    _install_spec_instruments(
        monkeypatch, ("spec:grace", "live", "dormant", _date_days_ago(400)))

    findings = garden.Findings()
    garden._check_dormant_instruments(str(home), findings)
    err = capsys.readouterr().err
    assert _dormant_warnings(err) == []
    assert len(_grace_infos(err)) == 1
    assert findings.infos == 1


def test_an_instrument_registered_inside_the_window_is_not_dormant(
        env, capsys, monkeypatch):
    """(b) First run 40 days ago, registration 10 days ago: still in grace."""
    _root, home, _target = env
    _task_runs(home, [time.time() - 40 * 86400])
    _install_spec_instruments(
        monkeypatch, ("spec:grace", "live", "dormant", _date_days_ago(10)))

    findings = garden.Findings()
    garden._check_dormant_instruments(str(home), findings)
    err = capsys.readouterr().err
    assert _dormant_warnings(err) == []
    assert len(_grace_infos(err)) == 1


def test_the_warning_fires_forty_days_after_registration_and_first_run(
        env, capsys, monkeypatch):
    """(c) Both clocks are 40 days old: the warning fires as it did before."""
    _root, home, _target = env
    _task_runs(home, [time.time() - 40 * 86400])
    _install_spec_instruments(
        monkeypatch, ("spec:grace", "live", "dormant", _date_days_ago(40)))

    findings = garden.Findings()
    garden._check_dormant_instruments(str(home), findings)
    err = capsys.readouterr().err
    warnings = _dormant_warnings(err)
    assert len(warnings) == 1 and "spec:grace" in warnings[0]
    assert _grace_infos(err) == []
    assert findings.warnings == 0  # counted=False, as today

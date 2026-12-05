"""Unit tests for the VF-K15 false-rejection audit.

Every database is built in ``tmp_path`` with a minimal ``task_runs`` table;
nothing touches the repository or the real state DB.
"""

from __future__ import annotations

import hashlib
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from mini_ork.verify.false_reject_audit import (
    AuditError,
    audit,
    wilson_interval,
    write_record,
)

REPO_ROOT = Path(__file__).resolve().parents[2]
MODULE = "mini_ork.verify.false_reject_audit"

_MINIMAL_COLUMNS = (
    ("id", "TEXT PRIMARY KEY"),
    ("recipe", "TEXT"),
    ("kickoff_path", "TEXT NOT NULL DEFAULT ''"),
    ("kickoff_sha256", "TEXT"),
    ("status", "TEXT NOT NULL DEFAULT 'classified'"),
    ("verdict", "TEXT"),
    ("cost_usd", "REAL NOT NULL DEFAULT 0"),
    ("created_at", "INTEGER NOT NULL DEFAULT 0"),
)


def _create_db(path, rows=(), with_sha_column=True):
    cols = [c for c in _MINIMAL_COLUMNS if with_sha_column or c[0] != "kickoff_sha256"]
    ddl = ", ".join("{} {}".format(name, spec) for name, spec in cols)
    available = {name for name, _ in cols}
    conn = __import__("sqlite3").connect(str(path))
    try:
        conn.execute("CREATE TABLE task_runs ({})".format(ddl))
        for row in rows:
            keys = [k for k in sorted(row) if k in available]
            conn.execute(
                "INSERT INTO task_runs ({}) VALUES ({})".format(
                    ", ".join(keys), ", ".join(["?"] * len(keys))
                ),
                [row[k] for k in keys],
            )
        conn.commit()
    finally:
        conn.close()
    return str(path)


def _row(
    rid,
    status,
    verdict=None,
    recipe="code-fix",
    path="/k/kickoff.md",
    sha=None,
    cost=0.0,
    created_at=0,
):
    row = {
        "id": rid,
        "recipe": recipe,
        "kickoff_path": path,
        "status": status,
        "verdict": verdict,
        "cost_usd": cost,
        "created_at": created_at,
    }
    if sha is not None:
        row["kickoff_sha256"] = sha
    return row


def _cli(*args, env=None):
    run_env = dict(os.environ)
    for key, value in (env or {}).items():
        if value is None:
            run_env.pop(key, None)
        else:
            run_env[key] = value
    pythonpath = [str(REPO_ROOT)]
    if run_env.get("PYTHONPATH"):
        pythonpath.append(run_env["PYTHONPATH"])
    run_env["PYTHONPATH"] = os.pathsep.join(pythonpath)
    return subprocess.run(
        [sys.executable, "-m", MODULE] + [str(a) for a in args],
        cwd=str(REPO_ROOT),
        env=run_env,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        universal_newlines=True,
        timeout=180,
    )


# ── report shape ─────────────────────────────────────────────────────────────


def test_empty_db_yields_schema_window_and_no_rate(tmp_path):
    db = _create_db(tmp_path / "state.db", [])
    report = audit(db)
    assert report["schema"] == "mini-ork.false-reject-audit/v1"
    assert report["window"] == {"since_days": None, "recipe": None}
    assert report["rejected"] == 0
    assert report["paired"] == 0
    assert report["rate"] is None
    assert report["wilson_low"] is None
    assert report["wilson_high"] is None
    assert report["pairs"] == []
    assert report["by_stage"] == {
        "reviewer": {"rejected": 0, "paired": 0},
        "verifier": {"rejected": 0, "paired": 0},
    }


# ── pairing ──────────────────────────────────────────────────────────────────


def test_reviewer_rejection_pairs_with_later_publication_same_spec(tmp_path):
    db = _create_db(
        tmp_path / "state.db",
        [
            _row(
                "r-rev",
                status="rolled_back",
                verdict="REQUEST_CHANGES",
                sha="sha-1",
                cost=1.5,
                created_at=1000,
            ),
            _row("a-1", status="published", sha="sha-1", created_at=1300),
        ],
    )
    report = audit(db)
    assert report["rejected"] == 1
    assert report["paired"] == 1
    assert report["rate"] == 1.0
    pair = report["pairs"][0]
    assert pair["rejected_run"] == "r-rev"
    assert pair["accepted_run"] == "a-1"
    assert pair["stage"] == "reviewer"
    assert pair["strength"] == "same_spec"
    assert pair["recipe"] == "code-fix"
    assert pair["gap_s"] == 300
    assert report["by_stage"]["reviewer"] == {"rejected": 1, "paired": 1}


def test_verifier_rollback_pairs_by_path_when_sha_missing(tmp_path):
    db = _create_db(
        tmp_path / "state.db",
        [
            _row(
                "r-ver",
                status="rolled_back",
                verdict=None,
                path="/k/other.md",
                created_at=1000,
            ),
            _row("a-1", status="published", path="/k/other.md", created_at=1300),
        ],
    )
    report = audit(db)
    assert report["rejected"] == 1
    assert report["paired"] == 1
    pair = report["pairs"][0]
    assert pair["stage"] == "verifier"
    assert pair["strength"] == "same_path"
    assert report["by_strength"]["same_path"] == 1


def test_rejection_without_a_later_acceptance_is_unpaired(tmp_path):
    db = _create_db(
        tmp_path / "state.db",
        [
            _row(
                "r-1",
                status="rolled_back",
                verdict="REQUEST_CHANGES",
                sha="sha-1",
                created_at=1000,
            )
        ],
    )
    report = audit(db)
    assert report["rejected"] == 1
    assert report["paired"] == 0
    assert report["rate"] == 0.0
    assert report["pairs"] == []


def test_crash_is_never_counted_as_rejection(tmp_path):
    db = _create_db(
        tmp_path / "state.db",
        [_row("r-crash", status="failed", verdict="CRASH", sha="sha-1", cost=5.0)],
    )
    report = audit(db)
    assert report["rejected"] == 0
    assert report["paired"] == 0
    assert report["rate"] is None
    assert report["pairs"] == []


def test_acceptance_before_rejection_is_not_a_pair(tmp_path):
    db = _create_db(
        tmp_path / "state.db",
        [
            _row("a-1", status="published", sha="sha-1", created_at=1000),
            _row(
                "r-1",
                status="failed",
                verdict="REQUEST_CHANGES",
                sha="sha-1",
                created_at=2000,
            ),
        ],
    )
    report = audit(db)
    assert report["rejected"] == 1
    assert report["paired"] == 0
    assert report["pairs"] == []


def test_runs_with_no_spec_identity_never_pair(tmp_path):
    """A NULL sha and empty kickoff_path is no identity, not a shared group."""
    db = _create_db(
        tmp_path / "state.db",
        [
            _row(
                "r-no-id",
                status="failed",
                verdict="REQUEST_CHANGES",
                sha=None,
                path="",
                created_at=1000,
            ),
            _row(
                "a-no-id",
                status="published",
                sha=None,
                path="",
                created_at=1300,
            ),
        ],
    )
    report = audit(db)
    assert report["rejected"] == 1
    assert report["paired"] == 0
    assert report["pairs"] == []
    assert report["by_strength"] == {"same_spec": 0, "same_path": 0}


def test_same_created_at_is_not_a_later_acceptance(tmp_path):
    """A pair needs a strictly later ``created_at``; rowid is only a tiebreak."""
    db = _create_db(
        tmp_path / "state.db",
        [
            _row(
                "r-1",
                status="failed",
                verdict="REQUEST_CHANGES",
                sha="sha-1",
                created_at=1000,
            ),
            _row("a-1", status="published", sha="sha-1", created_at=1000),
        ],
    )
    report = audit(db)
    assert report["rejected"] == 1
    assert report["paired"] == 0
    assert report["pairs"] == []


def test_two_rejections_pair_with_the_same_later_acceptance(tmp_path):
    db = _create_db(
        tmp_path / "state.db",
        [
            _row(
                "r-1",
                status="failed",
                verdict="REQUEST_CHANGES",
                sha="sha-1",
                created_at=1000,
            ),
            _row(
                "r-2",
                status="rolled_back",
                verdict="REQUEST_CHANGES",
                sha="sha-1",
                created_at=1100,
            ),
            _row("a-1", status="published", sha="sha-1", created_at=1200),
        ],
    )
    report = audit(db)
    assert report["rejected"] == 2
    assert report["paired"] == 2
    assert {p["rejected_run"] for p in report["pairs"]} == {"r-1", "r-2"}
    assert {p["accepted_run"] for p in report["pairs"]} == {"a-1"}


def test_first_later_acceptance_wins(tmp_path):
    db = _create_db(
        tmp_path / "state.db",
        [
            _row(
                "r-1",
                status="failed",
                verdict="REQUEST_CHANGES",
                sha="sha-1",
                created_at=1000,
            ),
            _row("a-first", status="published", sha="sha-1", created_at=1100),
            _row("a-later", status="published", sha="sha-1", created_at=1200),
        ],
    )
    report = audit(db)
    assert len(report["pairs"]) == 1
    assert report["pairs"][0]["accepted_run"] == "a-first"
    assert report["pairs"][0]["gap_s"] == 100


def test_pairs_are_newest_first_and_capped_at_200(tmp_path):
    rows = []
    for idx in range(250):
        base = 1_000_000 + idx * 10
        rows.append(
            _row(
                "r-{:03d}".format(idx),
                status="failed",
                verdict="REQUEST_CHANGES",
                sha="sha-{}".format(idx),
                cost=1.0,
                created_at=base,
            )
        )
        rows.append(
            _row(
                "a-{:03d}".format(idx),
                status="published",
                sha="sha-{}".format(idx),
                created_at=base + 5,
            )
        )
    report = audit(_create_db(tmp_path / "state.db", rows))
    assert report["rejected"] == 250
    assert report["paired"] == 250
    assert len(report["pairs"]) == 200
    assert [p["rejected_run"] for p in report["pairs"]] == [
        "r-{:03d}".format(idx) for idx in range(249, 49, -1)
    ]


# ── splits, cost, interval ───────────────────────────────────────────────────


def test_splits_by_stage_recipe_and_strength(tmp_path):
    db = _create_db(
        tmp_path / "state.db",
        [
            _row(
                "r-1",
                status="rolled_back",
                verdict="REQUEST_CHANGES",
                sha="sha-1",
                recipe="code-fix",
                created_at=1000,
            ),
            _row(
                "a-1", status="published", sha="sha-1", recipe="code-fix", created_at=1100
            ),
            _row(
                "r-2",
                status="rolled_back",
                verdict="APPROVE",
                path="/k/other.md",
                recipe="bdd-first-delivery",
                created_at=2000,
            ),
            _row(
                "a-2",
                status="published",
                path="/k/other.md",
                recipe="bdd-first-delivery",
                created_at=2100,
            ),
        ],
    )
    report = audit(db)
    assert report["by_stage"]["reviewer"] == {"rejected": 1, "paired": 1}
    assert report["by_stage"]["verifier"] == {"rejected": 1, "paired": 1}
    assert set(report["by_recipe"]) == {"code-fix", "bdd-first-delivery"}
    assert report["by_recipe"]["code-fix"] == {"rejected": 1, "paired": 1}
    assert report["by_recipe"]["bdd-first-delivery"] == {"rejected": 1, "paired": 1}
    assert report["by_strength"]["same_spec"] == 1
    assert report["by_strength"]["same_path"] == 1


def test_cost_counts_only_paired_rejections(tmp_path):
    db = _create_db(
        tmp_path / "state.db",
        [
            _row(
                "r-paired",
                status="failed",
                verdict="REQUEST_CHANGES",
                sha="sha-1",
                cost=1.5,
                created_at=1000,
            ),
            _row("a-1", status="published", sha="sha-1", cost=0.25, created_at=1100),
            _row(
                "r-unpaired",
                status="failed",
                verdict="REQUEST_CHANGES",
                sha="sha-2",
                cost=9.0,
                created_at=2000,
            ),
        ],
    )
    report = audit(db)
    assert report["rejected"] == 2
    assert report["paired"] == 1
    assert report["cost_of_paired_rejections_usd"] == pytest.approx(1.5)


def test_wilson_matches_hand_computed_bounds():
    low, high = wilson_interval(2, 4)
    assert low == pytest.approx(0.15003570882017148, abs=1e-12)
    assert high == pytest.approx(0.8499642911798285, abs=1e-12)


def test_wilson_is_none_without_trials():
    assert wilson_interval(0, 0) == (None, None)


# ── filters ──────────────────────────────────────────────────────────────────


def test_since_days_bounds_the_window(tmp_path):
    import time

    now = int(time.time())
    old = now - 10 * 86400
    db = _create_db(
        tmp_path / "state.db",
        [
            _row(
                "r-old",
                status="failed",
                verdict="REQUEST_CHANGES",
                sha="sha-old",
                created_at=old,
            ),
            _row("a-old", status="published", sha="sha-old", created_at=old + 60),
            _row(
                "r-new",
                status="failed",
                verdict="REQUEST_CHANGES",
                sha="sha-new",
                created_at=now - 3600,
            ),
            _row("a-new", status="published", sha="sha-new", created_at=now - 3540),
        ],
    )
    assert audit(db)["paired"] == 2
    windowed = audit(db, since_days=1)
    assert windowed["window"]["since_days"] == 1
    assert windowed["rejected"] == 1
    assert windowed["paired"] == 1
    assert [p["rejected_run"] for p in windowed["pairs"]] == ["r-new"]


def test_recipe_filter_limits_the_window(tmp_path):
    db = _create_db(
        tmp_path / "state.db",
        [
            _row(
                "r-1",
                status="failed",
                verdict="REQUEST_CHANGES",
                sha="sha-1",
                recipe="code-fix",
                created_at=1000,
            ),
            _row(
                "a-1", status="published", sha="sha-1", recipe="code-fix", created_at=1100
            ),
            _row(
                "r-2",
                status="failed",
                verdict="REQUEST_CHANGES",
                sha="sha-2",
                recipe="bdd-first-delivery",
                created_at=2000,
            ),
            _row(
                "a-2",
                status="published",
                sha="sha-2",
                recipe="bdd-first-delivery",
                created_at=2100,
            ),
        ],
    )
    only = audit(db, recipe="code-fix")
    assert only["window"]["recipe"] == "code-fix"
    assert only["rejected"] == 1
    assert only["paired"] == 1
    assert set(only["by_recipe"]) == {"code-fix"}


# ── schema tolerance and errors ──────────────────────────────────────────────


def test_db_without_task_runs_table_still_works(tmp_path):
    import sqlite3

    db = tmp_path / "state.db"
    conn = sqlite3.connect(str(db))
    try:
        conn.execute("CREATE TABLE unrelated (note TEXT)")
        conn.commit()
    finally:
        conn.close()
    report = audit(str(db))
    assert report["rejected"] == 0
    assert report["rate"] is None
    assert report["pairs"] == []


def test_db_without_sha_column_pairs_by_path(tmp_path):
    db = _create_db(
        tmp_path / "state.db",
        [
            _row(
                "r-1",
                status="failed",
                verdict="REQUEST_CHANGES",
                path="/k/legacy.md",
                created_at=1000,
            ),
            _row("a-1", status="published", path="/k/legacy.md", created_at=1300),
        ],
        with_sha_column=False,
    )
    report = audit(db)
    assert report["paired"] == 1
    assert report["pairs"][0]["strength"] == "same_path"


def test_missing_database_raises_audit_error(tmp_path):
    with pytest.raises(AuditError):
        audit(str(tmp_path / "absent.db"))


def test_garbage_database_raises_audit_error(tmp_path):
    garbage = tmp_path / "garbage.db"
    garbage.write_text("this is not a sqlite database\n")
    with pytest.raises(AuditError):
        audit(str(garbage))


# ── read-only + record ───────────────────────────────────────────────────────


def test_audit_and_write_record_leave_the_db_untouched(tmp_path):
    db = tmp_path / "state.db"
    _create_db(
        db,
        [
            _row(
                "r-1",
                status="failed",
                verdict="REQUEST_CHANGES",
                sha="sha-1",
                created_at=1000,
            ),
            _row("a-1", status="published", sha="sha-1", created_at=1100),
        ],
    )
    before = hashlib.sha256(db.read_bytes()).hexdigest()
    report = audit(str(db))
    path = write_record(str(db), report)
    assert hashlib.sha256(db.read_bytes()).hexdigest() == before
    assert not (tmp_path / "state.db-wal").exists()
    assert not (tmp_path / "state.db-shm").exists()
    assert not (tmp_path / "state.db-journal").exists()
    assert Path(path) == tmp_path / "false-reject-audit" / "latest.json"
    written = json.loads(Path(path).read_text())
    assert written["schema"] == report["schema"]
    assert written["rejected"] == 1
    assert written["paired"] == 1


# ── CLI ──────────────────────────────────────────────────────────────────────


def _fixture_db(tmp_path):
    return _create_db(
        tmp_path / "state.db",
        [
            _row(
                "r-1",
                status="failed",
                verdict="REQUEST_CHANGES",
                sha="sha-1",
                cost=1.0,
                created_at=1000,
            ),
            _row("a-1", status="published", sha="sha-1", created_at=1100),
            _row(
                "r-2",
                status="rolled_back",
                verdict="APPROVE",
                sha="sha-2",
                cost=2.0,
                created_at=2000,
            ),
        ],
    )


def test_cli_help_exits_zero():
    proc = _cli("--help")
    assert proc.returncode == 0, proc.stderr
    assert "--db" in proc.stdout


def test_cli_json_exit_zero(tmp_path):
    db = _fixture_db(tmp_path)
    proc = _cli("--db", db, "--json")
    assert proc.returncode == 0, proc.stderr
    report = json.loads(proc.stdout)
    assert report["rejected"] == 2
    assert report["paired"] == 1
    assert report["rate"] == pytest.approx(0.5)


def test_cli_human_summary_mentions_the_parts(tmp_path):
    db = _fixture_db(tmp_path)
    proc = _cli("--db", db)
    assert proc.returncode == 0, proc.stderr
    out = proc.stdout.lower()
    for word in ("reject", "pair", "rate", "reviewer"):
        assert word in out


def test_cli_write_places_record_next_to_db(tmp_path):
    db = _fixture_db(tmp_path)
    proc = _cli("--db", db, "--json", "--write")
    assert proc.returncode == 0, proc.stderr
    record = tmp_path / "false-reject-audit" / "latest.json"
    assert record.exists()
    written = json.loads(record.read_text())
    assert written["rejected"] == 2
    assert written["paired"] == 1


def test_cli_without_write_writes_nothing(tmp_path):
    db = _fixture_db(tmp_path)
    proc = _cli("--db", db, "--json")
    assert proc.returncode == 0, proc.stderr
    assert not (tmp_path / "false-reject-audit").exists()


def test_cli_missing_db_exits_two_without_traceback(tmp_path):
    proc = _cli("--db", tmp_path / "absent.db")
    assert proc.returncode == 2
    assert "Traceback" not in proc.stdout
    assert "Traceback" not in proc.stderr


def test_cli_garbage_db_exits_two_without_traceback(tmp_path):
    garbage = tmp_path / "garbage.db"
    garbage.write_text("not a database\n")
    proc = _cli("--db", garbage)
    assert proc.returncode == 2
    assert "Traceback" not in proc.stdout
    assert "Traceback" not in proc.stderr


def test_cli_db_default_follows_mini_ork_db_then_home(tmp_path):
    home = tmp_path / "home"
    home.mkdir()
    _fixture_db(home)  # home/state.db: 2 rejected, 1 paired

    # A distinct DB at the explicit path, with different content, so the test
    # proves MINI_ORK_DB takes precedence over MINI_ORK_HOME.
    explicit = tmp_path / "explicit.db"
    _create_db(
        explicit,
        [
            _row(
                "r-x",
                status="failed",
                verdict="REQUEST_CHANGES",
                sha="sha-x",
                created_at=1000,
            )
        ],
    )

    proc = _cli(
        "--json",
        env={"MINI_ORK_DB": str(explicit), "MINI_ORK_HOME": str(home)},
    )
    assert proc.returncode == 0, proc.stderr
    assert json.loads(proc.stdout)["rejected"] == 1

    proc = _cli("--json", env={"MINI_ORK_DB": None, "MINI_ORK_HOME": str(home)})
    assert proc.returncode == 0, proc.stderr
    assert json.loads(proc.stdout)["rejected"] == 2

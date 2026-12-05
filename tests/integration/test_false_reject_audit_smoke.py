"""Integration smoke test for the VF-K15 false-rejection audit.

Builds a fresh database from the repository's own schema bootstrap
(``mini_ork.stores.migrate.init_db``, the Python port of ``db/init.sh``), inserts
a realistic run history, then drives the CLI end to end with ``--json --write``.
"""

from __future__ import annotations

import json
import os
import sqlite3
import subprocess
import sys
from pathlib import Path

import pytest

from mini_ork.stores.migrate import init_db

REPO_ROOT = Path(__file__).resolve().parents[2]
MODULE = "mini_ork.verify.false_reject_audit"


def _build_db(tmp_path: Path) -> Path:
    db = tmp_path / "state.db"
    rc, _out, err = init_db(db=str(db), root=str(REPO_ROOT))
    assert rc == 0, err
    return db


def _insert_runs(db: Path, runs) -> None:
    conn = sqlite3.connect(str(db))
    try:
        for run in runs:
            columns = sorted(run)
            conn.execute(
                "INSERT INTO task_runs ({}) VALUES ({})".format(
                    ", ".join(columns), ", ".join(["?"] * len(columns))
                ),
                [run[c] for c in columns],
            )
        conn.commit()
    finally:
        conn.close()


def _run(
    rid,
    status,
    *,
    verdict=None,
    recipe="code-fix",
    path="/kickoffs/smoke.md",
    sha="sha-smoke",
    cost=0.0,
    created_at=1_000_000,
):
    return {
        "id": rid,
        "task_class": "framework_edit",
        "recipe": recipe,
        "kickoff_path": path,
        "kickoff_sha256": sha,
        "status": status,
        "verdict": verdict,
        "cost_usd": cost,
        "created_at": created_at,
        "updated_at": created_at,
    }


def _cli(*args):
    env = dict(os.environ)
    pythonpath = [str(REPO_ROOT)]
    if env.get("PYTHONPATH"):
        pythonpath.append(env["PYTHONPATH"])
    env["PYTHONPATH"] = os.pathsep.join(pythonpath)
    return subprocess.run(
        [sys.executable, "-m", MODULE] + [str(a) for a in args],
        cwd=str(REPO_ROOT),
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        universal_newlines=True,
        timeout=180,
    )


@pytest.fixture()
def seeded_db(tmp_path):
    db = _build_db(tmp_path)
    _insert_runs(
        db,
        [
            # A reviewer rejection later published on the same kickoff.
            _run(
                "run-reviewer-rejected",
                "failed",
                verdict="REQUEST_CHANGES",
                sha="sha-reviewer",
                cost=1.25,
                created_at=1_000_000,
            ),
            _run(
                "run-reviewer-accepted",
                "published",
                sha="sha-reviewer",
                created_at=1_000_120,
            ),
            # A verifier rollback later published on the same kickoff.
            _run(
                "run-verifier-rejected",
                "rolled_back",
                verdict=None,
                sha="sha-verifier",
                cost=0.5,
                created_at=1_100_000,
            ),
            _run(
                "run-verifier-accepted",
                "published",
                sha="sha-verifier",
                created_at=1_100_060,
            ),
            # A rejection with no later acceptance.
            _run(
                "run-unpaired",
                "failed",
                verdict="REQUEST_CHANGES",
                sha="sha-unpaired",
                cost=4.0,
                created_at=1_200_000,
            ),
            # A crash is not a rejection.
            _run(
                "run-crash",
                "failed",
                verdict="CRASH",
                sha="sha-crash",
                cost=9.0,
                created_at=1_300_000,
            ),
        ],
    )
    return db


def test_cli_json_write_against_real_schema(seeded_db):
    record_path = seeded_db.parent / "false-reject-audit" / "latest.json"
    assert not record_path.exists()

    proc = _cli("--db", seeded_db, "--json", "--write")
    assert proc.returncode == 0, proc.stderr

    report = json.loads(proc.stdout)
    assert report["schema"] == "mini-ork.false-reject-audit/v1"
    assert report["rejected"] == 3
    assert report["paired"] == 2
    assert report["rate"] == pytest.approx(2.0 / 3.0)
    # The two paired rejections cost 1.25 + 0.5; the unpaired 4.0 and the
    # CRASH 9.0 are excluded.
    assert report["cost_of_paired_rejections_usd"] == pytest.approx(1.75)
    assert report["by_stage"]["reviewer"] == {"rejected": 2, "paired": 1}
    assert report["by_stage"]["verifier"] == {"rejected": 1, "paired": 1}
    assert {p["rejected_run"] for p in report["pairs"]} == {
        "run-reviewer-rejected",
        "run-verifier-rejected",
    }

    assert record_path.exists()
    written = json.loads(record_path.read_text())
    assert written["schema"] == report["schema"]
    assert written["rejected"] == report["rejected"]
    assert written["paired"] == report["paired"]
    assert written["rate"] == pytest.approx(report["rate"])


def test_audit_is_read_only_on_the_real_schema(seeded_db):
    import hashlib

    before = hashlib.sha256(seeded_db.read_bytes()).hexdigest()
    proc = _cli("--db", seeded_db, "--json")
    assert proc.returncode == 0, proc.stderr
    assert hashlib.sha256(seeded_db.read_bytes()).hexdigest() == before
    assert not (seeded_db.parent / "false-reject-audit").exists()

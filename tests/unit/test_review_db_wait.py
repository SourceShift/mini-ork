"""A finished pre-push review must survive another process holding the DB."""

from __future__ import annotations

import sqlite3
import subprocess
import threading
import time
from pathlib import Path

import pytest

from mini_ork import pre_push_review
from mini_ork.review import findings
from mini_ork.stores.db_open import patient_busy_ms

REPO = Path(__file__).resolve().parents[2]


def _hold_lock(db: str, seconds: float) -> threading.Thread:
    ready = threading.Event()

    def run() -> None:
        con = sqlite3.connect(db)
        con.execute("BEGIN IMMEDIATE")
        ready.set()
        time.sleep(seconds)
        con.rollback()
        con.close()

    thread = threading.Thread(target=run)
    thread.start()
    assert ready.wait(5)
    return thread


@pytest.fixture()
def db(tmp_path):
    path = str(tmp_path / "state.db")
    con = sqlite3.connect(path)
    findings.ensure_schema(con)
    con.execute(
        "INSERT INTO review_findings (fingerprint, lens_kind, file_path, title,"
        " severity, status, first_review_id, last_review_id, created_at, updated_at)"
        " VALUES ('fp1','llm','a.py','t','low','open',1,1,1,1)"
    )
    con.commit()
    con.close()
    return path


def test_patient_wait_outlasts_the_observed_holds(monkeypatch):
    monkeypatch.delenv("MO_SQLITE_BUSY_MS", raising=False)
    assert patient_busy_ms() >= 60_000
    monkeypatch.setenv("MO_SQLITE_BUSY_MS", "250")
    assert patient_busy_ms() == 250


@pytest.mark.parametrize("value", ["5s", "-1", "", " ", "1.5", "\u00b2"])
def test_a_malformed_override_does_not_crash_the_review(monkeypatch, value):
    monkeypatch.setenv("MO_SQLITE_BUSY_MS", value)
    assert patient_busy_ms() == 60_000


def test_write_survives_a_hold_longer_than_the_old_five_seconds(db, monkeypatch):
    monkeypatch.delenv("MO_SQLITE_BUSY_MS", raising=False)
    holder = _hold_lock(db, 6.5)
    try:
        findings.resolve(db, "fp1", "fixed", "", "test")
    finally:
        holder.join()
    assert findings.list_findings(db, status="fixed")[0]["fingerprint"] == "fp1"


def test_a_short_override_still_fails_fast(db, monkeypatch):
    monkeypatch.setenv("MO_SQLITE_BUSY_MS", "100")
    holder = _hold_lock(db, 1.0)
    try:
        with pytest.raises(sqlite3.OperationalError, match="locked"):
            findings.resolve(db, "fp1", "fixed", "", "test")
    finally:
        holder.join()


def test_a_finished_review_is_saved_while_another_process_holds_the_db(
        tmp_path, monkeypatch):
    """The failure this file is about: the lock is taken while the models run,
    so the write of their findings is what has to wait."""
    monkeypatch.delenv("MO_SQLITE_BUSY_MS", raising=False)
    repo = tmp_path / "repo"
    repo.mkdir()

    def git(*args: str) -> str:
        return subprocess.run(
            ["git", "-c", "user.name=t", "-c", "user.email=t@t",
             "-c", "commit.gpgsign=false", *args],
            cwd=repo, check=True, capture_output=True, text=True).stdout.strip()

    git("init", "-q", "-b", "main")
    git("commit", "-q", "--allow-empty", "-m", "base")
    (repo / "app.py").write_text("x = 1\n")
    git("add", "app.py")
    git("commit", "-q", "-m", "change")
    path = str(tmp_path / "state.db")
    con = sqlite3.connect(path)
    for sql in sorted((REPO / "db" / "migrations").glob("*pre_push_review*.sql")):
        con.executescript(sql.read_text())
    con.commit()
    con.close()
    holders = []

    def panel(_diff: str) -> list[dict]:
        holders.append(_hold_lock(path, 6.5))
        return [{"lens": "llm.x", "severity": "low", "file": "app.py", "line": 1,
                 "title": "a finding worth keeping"}]

    started = time.monotonic()
    rid = pre_push_review.review_run(
        git("rev-parse", "HEAD"), "main", mode="llm_panel", cwd=str(repo),
        db=path, llm_panel=panel, base=git("rev-parse", "HEAD~1"))
    assert time.monotonic() - started >= 6  # it really waited
    holders[0].join()
    con = sqlite3.connect(path)
    try:
        assert con.execute("SELECT title FROM pre_push_review_issues WHERE review_id=?"
                           " AND lens='llm.x'", (rid,)).fetchall()
        verdict = con.execute(
            "SELECT verdict FROM pre_push_reviews WHERE id=?", (rid,)).fetchone()[0]
        assert verdict != "pending"
    finally:
        con.close()

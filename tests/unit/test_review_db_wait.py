"""A finished pre-push review must survive another process holding the DB."""

from __future__ import annotations

import sqlite3
import threading
import time

import pytest

from mini_ork.review import findings
from mini_ork.stores.db_open import patient_busy_ms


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

-- 0095_lesson_run_design.sql
-- Which lesson experiment a run was part of, one row per run.
--
-- Until now the held-out arm was `sha1("kind:id")`: a lesson was withheld from
-- every run or from none, so "delivered minus held-out" for one lesson never
-- had both sides. The arm is now drawn per (run, lesson). Rows written before
-- that change stay in `lesson_injections`, and pooling them with randomized
-- rows would compare two time periods, not two arms. This table is how a
-- reader tells them apart: only a run recorded here was randomized.
--
--   design    'run' = arm drawn from (run id, lesson)
--   no_lesson 1 = every lesson was withheld from this run
--   rate      the per-lesson rate in force, so an arm can be recomputed
--
-- Additive only: no ALTER, and reapplying this file is a no-op.

PRAGMA foreign_keys = OFF;

CREATE TABLE IF NOT EXISTS lesson_run_design (
  run_id    TEXT    PRIMARY KEY,
  design    TEXT    NOT NULL,
  no_lesson INTEGER NOT NULL DEFAULT 0 CHECK (no_lesson IN (0,1)),
  rate      REAL    NOT NULL DEFAULT 0,
  ts        INTEGER NOT NULL
);

PRAGMA foreign_keys = ON;

INSERT OR IGNORE INTO schema_migrations(filename, applied_at, checksum)
VALUES ('0095_lesson_run_design.sql',
        strftime('%Y-%m-%dT%H:%M:%fZ','now'),
        'lesson-run-design-v1');

# VF-K16: suite adequacy for JS/TS, Rust and Go via native mutation engines (shadow)

## Goal

`mini_ork/gates/suite_adequacy.py` audits whether a green suite can kill its own
mutants, but only for Python: `_audit` returns `NOT_APPLICABLE` ("no eligible .py
files in scope") for every other language, so a JS/TS, Rust or Go change keeps
an UNAUDITED green. Mature native engines already scope mutation to a change and
write machine-readable reports: StrykerJS (`--mutate file:a-b`,
`reports/mutation/mutation.json` in the mutation-testing-report-schema),
cargo-mutants (`--in-diff <file>`, `mutants.out/outcomes.json`), gremlins
(`unleash --diff <ref> --output <file>`).

This change delegates non-Python changes to those engines, normalises every
report to suite_adequacy's own accounting, and keeps mini-ork's honest rules:
timeouts, compile errors and runtime errors are `invalid` (never kills),
"nothing judged" is `UNVERIFIED`, a missing engine is `NOT_APPLICABLE` with the
reason recorded. It lands in **shadow**: the polyglot result is recorded beside
the existing verdict and changes nothing unless
`MO_SUITE_ADEQUACY_POLYGLOT=1`, because a new instrument that downgrades greens
must be measured first.

Source: `docs/research/2026-12-05-verification-oss-comparison.md`, R4.

All paths are relative to the repository root. Execute the workflow exactly; do
not research and do not add lens or drafter nodes.

## Mechanism (exact spec)

### 1. `mini_ork/gates/mutation_engines.py` (new)

Standard library only; `from __future__ import annotations`. No model.

```python
POLYGLOT_ENV = "MO_SUITE_ADEQUACY_POLYGLOT"   # shadow (default) | 1/enforce | 0/off
ENGINES = ("stryker", "cargo-mutants", "gremlins")
LANG_OF_SUFFIX = {".js": "stryker", ".jsx": "stryker", ".ts": "stryker",
                  ".tsx": "stryker", ".mjs": "stryker", ".cjs": "stryker",
                  ".rs": "cargo-mutants", ".go": "gremlins"}
```

**Normalisers** (pure; each returns `{"killed", "survived", "invalid",
"excluded", "by_status": {...}, "survivors": [{"file", "line", "mutator",
"id"}]}`):

- `normalise_stryker(report: dict)` — `files[path].mutants[].status`:
  `Killed` → killed; `Survived`, `NoCoverage` → survived; `Timeout`,
  `CompileError`, `RuntimeError` → invalid; `Ignored`, `Pending` → excluded.
  Survivor line from `location.start.line`.
- `normalise_cargo_mutants(outcomes: dict)` — `outcomes[].summary`:
  `CaughtMutant` → killed; `MissedMutant` → survived; `Timeout`, `Unviable` →
  invalid; `Success` (the baseline) and anything else → excluded. Survivor
  file/line from the outcome's `scenario` mutant fields when present.
- `normalise_gremlins(report: dict)` — mutation `status`: `KILLED` → killed;
  `LIVED`, `NOT COVERED` → survived; `TIMED OUT`, `NOT VIABLE` → invalid;
  `SKIPPED`, `RUNNABLE` and anything else → excluded. When the report has
  `baseline_verified` false, the caller must treat the run as UNVERIFIED.

Unknown statuses go to `excluded` and are counted in `by_status` — never to
killed.

**Runners** — `run_engine(engine, repo_dir, changed: dict[str, list[int]],
base_ref, *, timeout_s) -> dict` builds the argv, runs it with `cwd=repo_dir`,
reads the report, and returns `{"engine", "status", "reason", "argv", "rc",
**normalised}` where `status` is one of `MEASURED`, `UNVERIFIED`,
`NOT_APPLICABLE`:

- engine binary missing (`shutil.which` for `npx`+a local
  `node_modules/.bin/stryker`, `cargo` + `cargo mutants --version` exit 0,
  `gremlins`) → `NOT_APPLICABLE`, reason `"<engine> not installed"`;
- stryker argv: `<repo>/node_modules/.bin/stryker run --reporters json
  --mutate <file>:<first>-<last> …` (one `--mutate` per changed file, spanning
  its changed lines); report `reports/mutation/mutation.json`;
- cargo-mutants argv: write `git diff <base_ref>` to a temp file, then
  `cargo mutants --in-diff <file> --no-shuffle`; report
  `mutants.out/outcomes.json`; exit 4 → `UNVERIFIED` ("baseline failed"), exit
  5/6 → `UNVERIFIED` ("diff could not be applied");
- gremlins argv: `gremlins unleash --diff <base_ref> --output <tmpfile>`;
  exit 19 or `baseline_verified: false` → `UNVERIFIED`;
- timeout → `UNVERIFIED` ("timeout"); missing/unparsable report → `UNVERIFIED`;
- `killed + survived < MIN_VALID` (import it from `suite_adequacy`) →
  `UNVERIFIED` ("too-few-valid").

Report and output files the engines write inside the repo (`reports/`,
`mutants.out/`) must be removed afterwards; the runner must leave
`git status --porcelain` as it found it.

**`audit_polyglot(repo_dir, source_files, base_ref, *, min_score,
timeout_s) -> dict | None`** — groups `source_files` by
`LANG_OF_SUFFIX`; `None` when none of them maps to an engine. Otherwise runs
each engine on its files (changed lines from `git diff -U0 <base_ref>`) and
combines: any engine `UNVERIFIED` → `UNVERIFIED`; all `NOT_APPLICABLE` →
`NOT_APPLICABLE`; else `score = killed / (killed + survived)` over the measured
engines, `ADEQUATE` when `score >= min_score`, else `INADEQUATE`. Returns
`{"verdict", "reason", "score", "killed", "survived", "invalid", "engines":
[...], "mode": <POLYGLOT mode>}`.

**CLI** — `python -m mini_ork.gates.mutation_engines normalise --engine E
--report FILE` prints the normalised counts (exit 0; 2 on a bad file). This is
what the smoke uses on canned reports.

### 2. `mini_ork/gates/suite_adequacy.py`

In `audit_suite` only (not `_audit`): after `result` is computed, when
`result["verdict"] == "NOT_APPLICABLE"` and the reason starts with
`"no-sources"`, and the polyglot mode is not `off`, call
`mutation_engines.audit_polyglot(repo_dir, source_files, <base ref>, …)`. The
base ref is a new optional keyword argument `base_ref=None` on `audit_suite`;
when it is `None`, skip the polyglot audit. If the polyglot result is not
`None`, attach it as `result["polyglot"]`. Under mode `enforce`, ALSO replace
`verdict`, `reason` and `score` with the polyglot result's values; under
`shadow` leave them unchanged. Wrap the whole addition in `try/except
Exception` → `result["polyglot"] = {"verdict": "UNVERIFIED", "reason":
"harness-error: …"}` (shadow never fails the audit). With mode `off` or no
`base_ref`, `result` is byte-identical to today. Do NOT change any caller of
`audit_suite` in this slice (passing `base_ref` from the code-fix verifier is
the next slice); the knob and the attachment are what ship here.

### 3. Tests

- `tests/unit/test_mutation_engines.py` (new): each normaliser on a hand-built
  report covering every status (including an unknown one); runner decisions with
  `subprocess.run` and `shutil.which` stubbed: engine missing, timeout, exit 4 /
  19, `baseline_verified: false`, too-few-valid, a clean MEASURED run, cleanup of
  `reports/`/`mutants.out/`; `audit_polyglot` combination rules; mode parsing.
- `tests/unit/test_suite_adequacy_polyglot.py` (new): `audit_suite` with a
  JS-only change and a stubbed `audit_polyglot` — shadow attaches `polyglot` and
  keeps `NOT_APPLICABLE`; enforce replaces the verdict; off and
  `base_ref=None` are byte-identical to today; a raising polyglot audit is
  recorded, never raised.

### 4. `tests/integration/test_polyglot_adequacy_smoke.py` (new) — the smoke test

No engine install required: write a realistic Stryker `mutation.json`, a
cargo-mutants `outcomes.json` and a gremlins output JSON into `tmp_path`
(statuses mixing kill, survive, timeout, compile error, no-coverage) and run the
`normalise` CLI as a subprocess on each; assert the counts, and that no
timeout/compile/runtime error is ever counted as killed. Then, in a real `git
init` repo containing only a changed `.go` file: if `gremlins` is on PATH, run
`audit_polyglot` for real and assert a verdict in `ADEQUATE|INADEQUATE|
UNVERIFIED`; if it is not, assert `NOT_APPLICABLE` with reason
`"gremlins not installed"` and an unchanged `git status`.

## Files in scope (touch ONLY these)

- `mini_ork/gates/mutation_engines.py` (new)
- `mini_ork/gates/suite_adequacy.py`
- `tests/unit/test_mutation_engines.py` (new)
- `tests/unit/test_suite_adequacy_polyglot.py` (new)
- `tests/integration/test_polyglot_adequacy_smoke.py` (new)

Do NOT touch `recipes/code-fix/verifiers/test.py`, `mini_ork/gates/suite_strengthen.py`,
any recipe, or any doc.

## Verification commands

- `python3 -m pytest -q -p no:cacheprovider tests/unit/test_mutation_engines.py tests/unit/test_suite_adequacy_polyglot.py tests/unit/test_suite_adequacy.py`
- `python3 -m pytest -q -p no:cacheprovider tests/integration/test_polyglot_adequacy_smoke.py`
- `python3 -m ruff check --select F,E9 mini_ork/gates/mutation_engines.py mini_ork/gates/suite_adequacy.py tests/unit/test_mutation_engines.py tests/unit/test_suite_adequacy_polyglot.py tests/integration/test_polyglot_adequacy_smoke.py`

## Done when

1. Stryker, cargo-mutants and gremlins reports normalise to killed / survived /
   invalid / excluded, and no timeout, compile error or runtime error is ever a
   kill.
2. A run where an engine judged nothing (baseline failed, exit 19/4/5/6, too few
   valid mutants, timeout, unreadable report) is UNVERIFIED; a missing engine is
   NOT_APPLICABLE with the reason recorded.
3. A non-Python change gets a `polyglot` record in shadow and changes the
   adequacy verdict only under `MO_SUITE_ADEQUACY_POLYGLOT=1`; with the knob off
   or no base ref, `audit_suite` is byte-identical to today.
4. The engines' report directories are cleaned up and the repo's status is
   unchanged.
5. All three verification commands exit 0 and no existing test changed.

## Rules

Edit files directly; do not emit unified diffs. When the spec and your
preference disagree, the spec wins.

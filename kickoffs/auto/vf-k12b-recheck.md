# VF-K12b: `recheck` — re-run a finished run's verification on its exact tree

## Goal

A mini-ork verdict is produced once, inside the run's own working tree. Nothing
re-runs it independently, so a flaky pass, a dirty environment or a verifier bug
cannot be told apart from a real result after the fact. Nix `--check` rebuilds
and fails on a differing result; SLSA's "reproduced" property needs two
independent platforms that agree.

This slice adds a deterministic `recheck`: reconstruct the exact tree a run
verified, in a fresh checkout, run the run's own verification commands there,
and report whether the original result REPRODUCED, DIVERGED or could not be
rechecked (UNVERIFIED).

Two tiers, chosen by one flag:

- **local** (simple tier, default): a temporary `git worktree` on this machine.
- **image** (secure tier): the same commands inside a container started from an
  image pinned BY DIGEST (`--image name@sha256:…`; a tag is refused), with
  `--network none`, so the recheck environment is hermetic and named by content.

Source: `docs/research/2026-12-05-verification-oss-comparison.md`, R6 item 2.

All paths are relative to the repository root. Execute the workflow exactly; do
not research and do not add lens or drafter nodes.

## Mechanism (exact spec)

### 1. `mini_ork/verify/recheck.py` (new)

Standard library only. Start with `from __future__ import annotations`. No model.

```python
SCHEMA = "mini-ork.recheck/v1"
REPRODUCED, DIVERGED, UNVERIFIED = "REPRODUCED", "DIVERGED", "UNVERIFIED"
PATCH_FILES = ("framework-edit.diff", "candidate.diff", "review-diff.patch")
DEFAULT_TIMEOUT_S = 900.0
_DIGEST_REF_RE = re.compile(r"^[^\s@]+@sha256:[0-9a-f]{64}$")
```

**Inputs read from the run dir** (each missing one → `UNVERIFIED` with a reason
naming it):

- commands: `run_profile.json` → `verification_command` (a non-empty list);
- base: the `pre-implementer-ref` file (a commit sha, first line);
- patch: the first non-empty file in `PATCH_FILES`;
- original outcome: `verifier_test.json` → `pass` (bool) and `status`. A
  `status` of `unverified`/`abstain`, or no `pass` bool, means the original
  result itself was not a pass/fail, so the recheck is `UNVERIFIED` with reason
  `"original verdict was not a pass or a fail"`.

**`reconstruct(target_repo, base, patch_path, dest) -> None`** —
`git -C target_repo worktree add --detach <dest> <base>`, then
`git -C <dest> apply --whitespace=nowarn <patch_path>`. Any failure raises
`RecheckError` (module exception) naming the step. A base the repo does not
have is a `RecheckError("base not in repo")`.

**`run_commands(dest, commands, *, image=None, timeout_s) -> list[dict]`** — one
record per command `{"command", "rc", "seconds", "output_tail"}` (last 2000
chars). Local: `subprocess.run(["bash", "-c", cmd], cwd=dest, …)` with
`PYTHONDONTWRITEBYTECODE=1`. Image: `docker run --rm --network none -v
<dest>:/w -w /w <image> bash -c <cmd>`; `image` must match `_DIGEST_REF_RE` or
`RecheckError("image must be pinned by digest")` is raised before anything runs;
a missing `docker` binary → `RecheckError("docker not available")`. A command
timeout records `rc: null` and `"timeout": true`.

**`recheck(run_dir, target_repo, *, image=None, timeout_s=DEFAULT_TIMEOUT_S) -> dict`**:

1. Read inputs (above).
2. Reconstruct into `tempfile.mkdtemp()`; ALWAYS remove the worktree afterwards
   (`git worktree remove --force` then `shutil.rmtree`), even on error.
3. Run the commands.
4. Decide: any command with `rc is None` (timeout) → `UNVERIFIED`. Recheck pass
   = every rc == 0. If the recheck pass equals the original `pass` →
   `REPRODUCED`, else `DIVERGED`.
5. Report (all keys always present): `{"schema", "status", "reason", "run_dir",
   "base", "patch", "tier": "local" | "image", "image", "original": {"pass",
   "status"}, "commands": [...], "checked_at"}`. Write it to
   `<run_dir>/recheck.json` atomically and return it. A `RecheckError` becomes
   `UNVERIFIED` with the error message as `reason` (and is still written).

**CLI** — `python -m mini_ork.verify.recheck --run-dir D --target-repo R
[--image REF@sha256:…] [--timeout S]` prints the report. Exit `0` REPRODUCED,
`1` DIVERGED, `3` UNVERIFIED, `2` usage error.

### 2. `tests/unit/test_verify_recheck_py.py` (new)

Real `git` in `tmp_path` (no docker): a repo with a base commit and a patch
file; `reconstruct` applies it; a base sha the repo lacks raises; the image
digest regex accepts `repo@sha256:<64 hex>` and refuses `repo:tag`; the decision
table (original pass + recheck pass → REPRODUCED; original pass + recheck fail →
DIVERGED; original fail + recheck fail → REPRODUCED; original unverified →
UNVERIFIED; timeout → UNVERIFIED); missing profile/ref/patch/verdict →
UNVERIFIED naming the missing input; the temporary worktree is gone afterwards
(`git worktree list` shows only the main one); CLI exit codes. Stub
`subprocess.run` only for the docker path.

### 3. `tests/integration/test_recheck_smoke.py` (new) — the smoke test

Real git, real `python -m pytest`, no model: a `tmp_path` repo with `calc.py`
(`add` returns `a - b`) and `test_calc.py` committed; record the commit as
`pre-implementer-ref`; write a patch fixing `add` as `framework-edit.diff`; a
`run_profile.json` whose `verification_command` is
`["<sys.executable> -m pytest -q -p no:cacheprovider test_calc.py"]`; a
`verifier_test.json` with `{"pass": true, "status": "pass"}`. Run the CLI →
exit 0, `REPRODUCED`, `recheck.json` written, the repo's own working tree and
`git worktree list` unchanged afterwards. Then set the original to
`{"pass": false}` → exit 1, `DIVERGED`. Then `--image busybox:latest` → exit 3
with the digest-pinning reason (no docker needed for that refusal).

## Files in scope (touch ONLY these)

- `mini_ork/verify/recheck.py` (new)
- `tests/unit/test_verify_recheck_py.py` (new)
- `tests/integration/test_recheck_smoke.py` (new)

Do NOT touch any other module, any recipe, `mini_ork/cli/main.py`, or any doc.

## Verification commands

- `python3 -m pytest -q -p no:cacheprovider tests/unit/test_verify_recheck_py.py`
- `python3 -m pytest -q -p no:cacheprovider tests/integration/test_recheck_smoke.py`
- `python3 -m ruff check --select F,E9 mini_ork/verify/recheck.py tests/unit/test_verify_recheck_py.py tests/integration/test_recheck_smoke.py`
- `python3 -m mini_ork.verify.recheck --help`

## Done when

1. `recheck` rebuilds the run's exact tree (base ref + patch) in a throwaway
   worktree, runs the run's own verification commands there, and reports
   REPRODUCED or DIVERGED against the original test verdict.
2. Any missing input, an original that was itself an abstention, a timeout, or
   an un-pinned image is UNVERIFIED with a reason — never REPRODUCED.
3. The image tier refuses any image not pinned by digest and runs with no
   network.
4. The target repo's working tree and worktree list are unchanged afterwards,
   including after an error.
5. All four verification commands exit 0.

## Rules

Edit files directly; do not emit unified diffs. When the spec and your
preference disagree, the spec wins.

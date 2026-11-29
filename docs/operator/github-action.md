# GitHub Action — mini-ork scanners and gates in CI

`action.yml` at the repository root is a **composite** Action: it installs
mini-ork from the action checkout, runs one command, and — for the two scanners
— uploads the findings as SARIF 2.1.0 so GitHub shows them on the pull request
and in the **Security → Code scanning** tab.

Two scanners produce SARIF:

| Command | What it finds | Level in SARIF |
|---|---|---|
| `fallbacks` | silent `except: pass` / `return None` handlers | `warning` |
| `security-scan` | credentials and dangerous API use on **added** lines | `error` |

`certify` and `eval-report` produce a verdict and an exit code instead: they gate
a job but upload no SARIF.

> **Honesty caveat.** A passing scan means **no known pattern matched** — never
> that the code is safe. The detectors are deliberately narrow, and `security-scan`
> only reads lines the diff adds. Treat a green scan as "this check found nothing
> in its lane", not as clearance.

## Inputs

| Input | Default | Meaning |
|---|---|---|
| `command` | *(required)* | `fallbacks`, `security-scan`, `certify` or `eval-report` |
| `args` | `""` | Extra arguments for the command, split shell-style by Python |
| `sarif-file` | `mini-ork.sarif` | Where the two scanners write SARIF |
| `python-version` | `3.12` | Interpreter to install and run with |
| `upload-sarif` | `"true"` | Upload the SARIF file when the command produced one |

`args` is passed to the step **only** as an environment variable and is split
inside Python (`shlex.split`) before the command is exec'd as an argv list. No
shell ever evaluates it, so a pull-request title or a branch name cannot inject
a command.

The step's exit code is the command's own — `certify` (0 PROVEN, 1 REFUTED,
2 UNVERIFIED) and `eval-report` (0 READY, 1 NOT_READY, 3 INSUFFICIENT_DATA) gate
the job. The SARIF upload and the step summary run with `always()`, so findings
are still published when the scan itself fails the job.

## Scans on a pull request

SARIF upload needs `security-events: write`; checking the base ref out needs
`fetch-depth: 0`, because `security-scan` diffs the pull request against its
base and exits **3** when that history is not measurable.

```yaml
name: mini-ork scans
on: pull_request

permissions:
  contents: read
  security-events: write   # required by upload-sarif

jobs:
  security-scan:
    runs-on: ubuntu-latest
    steps:
      - uses: actions/checkout@v4
        with:
          fetch-depth: 0
      - uses: SourceShift/mini-ork@v0.10.0
        with:
          command: security-scan
          args: --base origin/${{ github.base_ref }}
          sarif-file: security.sarif

  fallbacks:
    runs-on: ubuntu-latest
    steps:
      - uses: actions/checkout@v4
      - uses: SourceShift/mini-ork@v0.10.0
        with:
          command: fallbacks
          # A fresh checkout has no modified files, so scan the tree explicitly.
          args: --all
          sarif-file: fallbacks.sarif
```

Each job uploads its own SARIF file, so a finding in one scanner does not hide
the other's. If you prefer one job, give each scan step its own `sarif-file` and
put the later steps behind `if: always()` so a failing first scan does not skip
the upload of the rest.

## `certify` gating a pull request

`certify` judges whether a change actually fixes the claimed bug. It builds and
runs the repository in **Docker** (available on `ubuntu-latest`) and needs a
model lane key, supplied from repository secrets — never written into the
workflow.

```yaml
name: certify
on: pull_request

permissions:
  contents: read

jobs:
  certify:
    runs-on: ubuntu-latest
    steps:
      - uses: actions/checkout@v4
        with:
          fetch-depth: 0
      - uses: SourceShift/mini-ork@v0.10.0
        with:
          command: certify
          args: >-
            --repo .
            --base origin/${{ github.base_ref }}
            --head HEAD
            --issue-file .github/pull-request.md
          upload-sarif: "false"
        env:
          ANTHROPIC_API_KEY: ${{ secrets.ANTHROPIC_API_KEY }}
```

`--issue` (or `--issue-file`) is required. Exit 0 (PROVEN) passes the job; exit
1 (REFUTED) fails it; exit 2 (UNVERIFIED — Docker or the model lane unavailable)
is neither, and should be treated as "not proven" by a required check.

## `eval-report` as a release gate

`eval-report` computes delivery, verification and cost metrics for a recipe from
`state.db` and returns a gateable exit code. The runner must therefore see the
run history: restore `.mini-ork/` from a cache or artifact first, or gate a
report produced elsewhere with `--verify`.

```yaml
name: release gate
on:
  release:
    types: [published]

permissions:
  contents: read

jobs:
  eval-report:
    runs-on: ubuntu-latest
    steps:
      - uses: actions/checkout@v4
      - uses: actions/cache/restore@v4
        with:
          path: .mini-ork
          key: mini-ork-state-${{ github.ref_name }}
      - uses: SourceShift/mini-ork@v0.10.0
        with:
          command: eval-report
          args: code-fix --last 20 --format json --out eval-report.json
          upload-sarif: "false"
      - uses: actions/upload-artifact@v4
        if: always()
        with:
          name: eval-report
          path: eval-report.json
```

Exit 0 (READY) allows the release step to continue; 1 (NOT_READY) fails the job;
3 (INSUFFICIENT_DATA) fails closed — not enough runs is not a pass. To gate on a
report generated on another machine, run `eval-report --verify report.json`
instead: it exits 0 only when the report's digest (and, in the secure tier, its
signature) is valid.

## Notes

- **Private repositories** need code scanning enabled (GitHub Advanced Security)
  for the SARIF upload to be accepted.
- The Action's default `sarif-file` is `mini-ork.sarif` in the workspace; keep it
  a plain relative filename so the upload step can find it.
- Pin the action to a tag or commit (`@v0.10.0`, not `@main`) in workflows you
  depend on.
- No new runtime dependency is installed: the Action runs the scanner modules
  already shipped in the mini-ork package.

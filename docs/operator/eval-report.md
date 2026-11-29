# `mini-ork eval-report` — release readiness per recipe

`mini-ork eval-report <recipe>` reads `state.db` **read-only** and turns a
window of that recipe's finished runs into a release-readiness report:
delivery, verification and cost metrics, a set of YAML release gates, and a
verdict with an exit code CI can gate on.

It makes no model calls, writes nothing to `state.db`, needs no server, and no
network. Point it at an existing database and it answers "are we ready to ship
this recipe?".

```bash
mini-ork eval-report code-fix              # Markdown to stdout
mini-ork eval-report code-fix --format json
mini-ork eval-report code-fix --since 90 --last 20 --out report.md
```

## Window and population

Runs are the recipe's **terminal** runs (`published`, `failed`, `rolled_back`,
`not_needed`, `superseded`) created within the window. A LIVE run is never part
of a report.

- `--since DAYS` — window size, default `30`.
- `--last N` — only the N newest runs in that window.

Two populations matter:

- **counted** — every terminal run in the window; this is what `counts` reports.
- **considered** — `published` + `failed` + `rolled_back`. These are runs that
  were an attempt to deliver. `not_needed` and `superseded` are counted but
  excluded from every rate below, because neither is a delivery attempt.

## Metrics

| Metric | Meaning |
| --- | --- |
| `delivery_rate` | `published / considered`. |
| `vacuous_rate` | `considered` runs with any `execution_traces.status == 'vacuous'` or any `verifier_results.verdict == 'vacuous'`, divided by `considered`. A run counts once. |
| `verifier_pass_rate` | `pass / (pass + fail)` over `verifier_results` of considered runs; `n/a` when there are none. `vacuous`/`indeterminate` are outside the base. |
| `false_positives` / `false_negatives` | Sums of `verifier_results.is_false_positive` / `is_false_negative`. |
| `reviewer_verdicts` | Count per `task_runs.verdict` (`APPROVE`, `REQUEST_CHANGES`, `ESCALATE`, `CRASH`, …); a NULL verdict counts as `none`. |
| `cost_total_usd` | Sum of per-run cost. |
| `cost_p50_usd` / `cost_p95_usd` | Nearest-rank percentiles of per-run cost. |
| `duration_p50_s` / `duration_p95_s` | Nearest-rank percentiles of per-run duration. |

**Per-run cost** is the sum of `llm_calls.cost_usd` for the run when it has
`llm_calls` rows, otherwise `task_runs.cost_usd`. **Per-run duration** is
`duration_ms` when it is positive, otherwise `ended_at - created_at` when
`ended_at` is set.

The percentiles use the **nearest-rank** definition: sort the values and take
the one at 1-based rank `ceil(p/100 * n)`. It is not linear interpolation, so
the reported p95 is always an observed run's value.

`failing_nodes` is the top five `node_id` by number of `result == 'failure'`
attempts, each with its most common `failure_class`. `lanes` gives calls and
cost per `llm_calls.lane`, sorted by cost descending.

## Gates and verdict

Gates come from the defaults merged with `<home>/config/release-gates.yaml`, or
with `--gates FILE`. See `config/release-gates.example.yaml`.

| Gate | Default | Fails when |
| --- | --- | --- |
| `min_runs` | `5` | `considered < min_runs` |
| `min_delivery_rate` | `0.8` | `delivery_rate < threshold` |
| `max_vacuous_rate` | `0.05` | `vacuous_rate > threshold` |
| `min_verifier_pass_rate` | `null` | `verifier_pass_rate < threshold` |
| `max_p95_cost_usd` | `null` | `cost_p95_usd > threshold` |
| `max_p95_duration_s` | `null` | `duration_p95_s > threshold` |

A gate whose threshold is `null` is not applied. An **unknown key** is a hard
error (`ValueError`, exit 2): a typo'd gate that silently does nothing would
make a release look safer than it is.

The verdict is:

- `INSUFFICIENT_DATA` when `considered < min_runs` (no other gate is judged);
- otherwise `NOT_READY` when any applied gate fails;
- otherwise `READY`.

`failed_gates` lists `{gate, threshold, actual}` for each failure.

## Exit codes

| Code | Meaning |
| --- | --- |
| `0` | `READY` |
| `1` | `NOT_READY` |
| `3` | `INSUFFICIENT_DATA` |
| `2` | usage error, missing `state.db`, `ValueError`, or `ReportConfigError` |

`--verify FILE` is separate from the verdict codes: it reads a JSON report and
exits `0` when the digest (and, in the secure tier, the signature) is valid and
`1` when it is not. It takes no `<recipe>`.

## Home and database

Home resolves like the rest of the CLI: `MINI_ORK_HOME`, else `.mini-ork` under
the current directory. The database is `MINI_ORK_DB`, else `<home>/state.db`.
All reads go through `mini_ork.sqlite_read.connect_readonly`; the database's
bytes and mtime are left untouched. An older database that is missing one of
the per-run tables still produces a report, with a warning naming the table.

## Two tiers

Select the tier in `<home>/config/eval-report.yaml` (see
`config/eval-report.example.yaml`). A missing file means `simple`; any value
other than `simple` or `secure` is an error.

### Simple tier (default)

The laptop tier: no secrets, no server, no setup. The report carries the
absolute `state.db` path and is meant for the operator on this machine. Start
here.

### Secure tier

The shareable tier. Choose it when the report goes to someone outside the
machine or into a shared CI artifact.

- **Redaction.** Every string value is redacted: the home path becomes
  `<home>`, your user home becomes `~`, and `db` becomes `<home>/state.db`.
- **Signature.** The report carries an HMAC-SHA256 `signature` (64 hex chars)
  over the same canonical JSON as its `digest`. The key is
  `MO_REPORT_SIGNING_KEY`, resolved through the vault
  (`mini_ork.dispatch.vault.vault_environment`) — a real secret store (sops,
  command, openbao) in the secure deployment, the environment or a local file
  when you are trying it out.
- **Fails closed.** A missing `MO_REPORT_SIGNING_KEY`, or a secret chain with
  no at-rest protection (env/file only), raises `ReportConfigError` naming the
  variable, exits 2, and writes no report. There is no unsigned fallback.

Both tiers share one config file and one call site, so switching is a one-line
change.

## CI example

Gate a release lane on the last 20 runs of `code-fix`:

```bash
mini-ork eval-report code-fix --last 20 || exit 1
```

That passes on `READY` (0) and fails on `NOT_READY` (1) and
`INSUFFICIENT_DATA` (3) — a release should not ship on too little evidence
either. To treat insufficient data as a separate outcome:

```bash
mini-ork eval-report code-fix --last 20
case $? in
  0) echo "ready" ;;
  1) echo "not ready"; exit 1 ;;
  3) echo "not enough runs"; exit 1 ;;
  *) echo "report error"; exit 1 ;;
esac
```

For a tamper-evident artifact, publish JSON in the secure tier and verify it
where it is consumed:

```bash
mini-ork eval-report code-fix --last 20 --format json --out report.json
mini-ork eval-report --verify report.json
```

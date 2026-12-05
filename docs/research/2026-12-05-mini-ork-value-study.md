# What does mini-ork add over one agent session? — study protocol

Status: **pre-registered protocol**, committed before the results of the runs it describes.
Results go in a later revision of this file.

## Why

mini-ork's claims are only worth what they beat. The comparison that counts is one agent
session on the same model, the same code and the same prompt. A different model, or a weaker
prompt, hides whether the orchestration added anything.

A pilot on one audit (chrome-devtools-mcp at `92250bc`, issue #3607) showed why this matters:
- A single Fable 5.1 session spent its $15 budget three times without writing a report.
- The mini-ork panel found the bug for $6.97.
- But the panel's lenses were in fact served by GLM-5.3 (three of four, by fallback). A plain
  GLM-5.3 session given the same kickoff also found most of the same confirmed bugs.

That comparison changed the model and the harness at once.

## Claims under test

| | Claim | Baseline that settles it | This round |
|---|---|---|---|
| H1 | The bug-audit panel finds more real bugs | plain sessions on the panel's model, same kickoff, about equal tokens | 4 repos (below) |
| H2 | The gates (tracker dedupe, verification) stop bad public filings | the same candidates without the gates | from existing filing outcomes |
| H3 | `certify` stops wrong patches that a single agent ships as fixed | the agent's own "tests pass" claim | existing n=120 oracle run; an outside replication is future work |
| H4 | Cheap lanes give the same result for less | one frontier-model session | pilot data |
| H5 | The learning loop improves the system over time | a frozen version on a held-out set | not tested this round |

## H1 protocol

**Repos and ground truth** are past mini-ork audits where a maintainer confirmed at least one
finding:

| Repo | Commit | Confirmed bugs (hit rules fixed before the runs) |
|---|---|---|
| chrome-devtools-mcp | `92250bc` | #3604 CLI daemon's fixed 60 s deadline; #3605 heap-snapshot queries materialise every match before paging; #3607 extension install races a 30 s timer that is never cleared, and the operation is abandoned |
| agentscope | `b76f2726` | #4362 the Jev classifier sends no instructions; #4364 a resumed verifier judges the plain message; #4366 a step that files no verdict is re-dispatched forever; #4368 a second SubmitVerdict consumes another attempt |
| mobile-agent-testers | `3e4c979` | the 6 high findings fixed by the maintainer-merged PR #32 (unscoped agent tools; a rewritable encrypt script; APK-name shell injection; the template public key; an unvalidated untar; `framework` interpolated into `run:`) |
| last30days-skill | `f2bc576` | #1602 the planner-stage provider call has no deadline and a 5-attempt retry budget |

**Arms:**
- **Panel:** the original mini-ork run.
- **Plain:** a Claude Code session on GLM-5.3, given the kickoff only.
  - It uses mini-ork's own anthropic-compat transport.
  - Isolation: `--setting-sources ""` and an empty `--strict-mcp-config`; no web, Edit or Write
    tools; a read-only Bash allowlist; a 45-minute limit.
  - Code: a clean clone at the audited commit, with only its ancestors and no refs.
  - Prompt: the original kickoff verbatim. The only change is an absolute clone path where the
    kickoff named one.
- **Seeds:** k = 2 per repo; chrome-devtools-mcp has 3.
- **Concurrency:** at most 2 sessions at once, because z.ai rate-limits a third.

**Scoring:**
- A seed hits a bug when its final report has a finding (not a rejected candidate) that names
  the location and states the confirmed mechanism.
- Report the recall of one seed and of the two-seed union, beside the panel, together with the
  tokens used.
- **Known bias:** the ground truth is bugs the panel found, so the panel scores 100% by
  construction. H1 here asks whether a plain session reproduces them. The pooled study below
  is the unbiased version.

## Pooled ground truth (chrome-devtools-mcp)

1. Every distinct finding from the panel's 40 candidates and from the plain sessions is pooled:
   57 distinct findings after merging duplicates by hand.
2. Each finding is stripped of consensus tags, severity labels and lens markers, shuffled, and
   judged against the code at `92250bc` by independent judges (Opus). The judges are not told
   that the claims come from different sources.
3. Verdicts are REAL, REAL_OVERSTATED, NOT_A_BUG or UNVERIFIABLE, with file:line evidence.
4. **Calibration:**
   - a second judge on a different model (Sonnet) re-judges a stratified sample, and Cohen's κ
     is reported;
   - claims about pure logic are checked by running the extracted code.
5. **Reported:** per arm, the number of real findings and the precision (real ÷ reported).
   Relative recall is each arm's real findings divided by the union's real findings.

## What would count as evidence

- **Detection value (H1):** the panel's real-finding count and recall clearly exceed the
  two-seed plain union at about equal tokens, in the pooled study and on most repos.
- **No detection value:** a tie, or the plain union matching the panel.
- **Gate value (H2):** comes only from filing outcomes, and is reported with the human-review
  confound stated.

Sample sizes are small (4 repos, 2–3 seeds each), so results are reported as a case series with
exact counts, not significance tests.

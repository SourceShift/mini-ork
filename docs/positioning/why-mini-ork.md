# Why mini-ork — heterogeneous-family multi-agent, by construction

Most agentic frameworks ship multi-agent review and call it a day. mini-ork is
designed around a narrower prior: **multi-agent review needs low-correlation
evidence channels, executable checks, and information boundaries.** Same-family
coalitions are a common way to lose that independence. mini-ork therefore uses
model-family diversity as an enforceable proxy, then relies on deterministic
verifiers where the task allows it.

This document records the design shapes behind that prior and the research
they rest on. It was written in June 2026; the numbers and sample output below are
from that time.

## Research signals behind the design

| Paper | Finding and design implication |
|---|---|
| Nasser 2026 ([arxiv:2601.05114](https://arxiv.org/abs/2601.05114)) | 9-judge eval, 3240 ratings, Krippendorff α = 0.042. Claude-Opus harshness −0.429, Gemini-3-Pro +0.262. LLM judges are stable instruments with distinct evaluative dispositions, so judge choice is a methodological decision. |
| Rajan 2025 ([arxiv:2511.16708](https://arxiv.org/abs/2511.16708)) | **Reversed by its author.** Versions 1-3 argued for specialized detectors with low redundancy (ρ = 0.05-0.25, diminishing returns across 1-4 agents), which is what motivated low correlation as a target here. Version 4 (December 2026) re-tested the same system on labels that come from running tests: it is at chance, its four specialists are redundant, and splitting a single model judge into four role-prompted specialists did not measurably help. mini-ork's lenses differ by model family rather than by role, which v4 did not test, so the paper no longer supports family diversity and does not refute it. |
| Karanam 2025 ([arxiv:2512.21352](https://arxiv.org/abs/2512.21352)) | GPT-4o + Gemini 2.5 Pro + Grok 2 Vision committees improve beta-testing task success and bug-detection F1 over single-agent baselines. Persona-diversity analysis reports only roughly 12% of bugs found by more than one persona. |
| Zietsman 2026 ([arxiv:2603.25773](https://arxiv.org/abs/2603.25773)) | Argues that AI-reviewing-AI without executable specifications is structurally circular. This supports verifier-first architecture and bounded model review. |
| Shehata 2026 ([arxiv:2604.27274](https://arxiv.org/abs/2604.27274)) | Reports the Consensus Paradox: kinship-dominant swarms can prioritize internal agreement over external truth. Useful warning signal for same-family panels, not a universal theorem. |
| Song 2026 ([arxiv:2603.21454](https://arxiv.org/abs/2603.21454)) | Supports session isolation and information restriction. Shared-context verifier chains can produce sycophantic confirmation; independent analytical contexts are the useful mechanism. |

If you read one, read Nasser. The harshness table is the receipts.

## The detection fingerprint

> "List the model families behind every hunter and every validator. If the
> list reads 'Sonnet, Sonnet, Sonnet, Sonnet, Opus' you have an evaluative
> coalition, not an audit." — [sourceshift.ai](https://blog.sourceshift.ai/p/we-ran-a-3-source-bug-hunt-then-we-realised-our-validators-were-all-claude)

This is the test we built mini-ork to pass.

## What mini-ork adds on top of a per-session agent framework

Claude Code's dynamic-workflow agents work well inside one session: a model
decomposes its own task, spawns sub-agents, integrates results, and writes a
final report. mini-ork works one level up. It drives several agent engines (the
Claude CLI, the Codex CLI, opencode and direct API lanes), and one run may use
more than one of them. The table compares a Claude Code session on its own with
what mini-ork adds around it.

| Axis | Claude Code dynamic workflow | mini-ork |
|---|---|---|
| **Agent diversity** | Sub-agents are Anthropic models by default. Another family needs a gateway, and nothing asks for a second one. | The shipped lane map is mostly Anthropic too: `sonnet` or `opus` for planning, implementing, reviewing and publishing. What mini-ork adds is that a recipe pins other families to single nodes (`model_lane`), and a gate can check that a panel did not collapse to one family. |
| **State persistence** | Session transcripts and free-form memory notes. No structured record of runs, verdicts or lessons. | `state.db` (SQLite) persists `task_runs`, `execution_traces`, `gradient_records`, `pattern_records`, `workflow_candidates`, `benchmark_results`, `version_registry`, `promotion_records` across sessions. |
| **Trajectory measurement** | Transcripts and usage telemetry. Comparing runs of the same workflow is left to you. | `mini-ork metrics --recipe X --since EPOCH` queries the substrate and emits cross-cycle trajectory: cost trend, wall-time trend, trace density, gradient yield. |
| **Executable specification** | The model decides what counts as "good", unless you write hooks that enforce a check. | Recipes ship `verifiers/*.py` deterministic gates. `artifact_contract.yaml` declares `success_verifiers` + `outputs[]`. The verifier IS the executable spec. |
| **Self-publishing** | The session edits files, and commits when you ask it to. | A publisher node runs only after the gates pass. For audit recipes it copies `synthesis.md` to a fixed path in the repo and commits it as `mini-ork@local`. |
| **Cross-cycle improvement** | Memory files and skills that a person or the model writes. | `mini-ork reflect` extracts gradients and patterns from `execution_traces`. `mini-ork apply` turns one into a `workflow_candidates` row, scores it on frozen probes, and promotes or quarantines it; `version_registry` keeps the rollback pointer. Promoting is off by default. |
| **Process model** | One session starts its sub-agents and collects their results. | The Python runtime starts each node's agent CLI as its own OS process, with a scoped environment and a real timeout. |
| **Run history** | Sessions are kept and can be resumed, but two runs of the same prompt are not linked or compared. | `state.db` captures the full run lineage. A second run of the same kickoff can still differ: models sample, and routing explores. |

The Claude Code column describes its defaults as of December 2026; check its own
documentation for the current state.

The two compose: Claude Code is one of the engines. mini-ork is the operating
system that schedules engines from several families, persists their work,
compares runs, and gates changes to itself.

## The five claims you can verify

### 1. Heterogeneous-family by design

```yaml
# config/agents.yaml — lane assignment
lanes:
  researcher: sonnet
  reviewer: opus               # final verdict
  decomposer: deepseek         # different family
  # recipe-specific lanes:
  glm_lens: glm                # Zhipu
  kimi_lens: deepseek_flash    # DeepSeek; Moonshot's lane is paused
  codex_lens: codex            # OpenAI Codex
  opus_lens: opus              # Anthropic
  minimax_lens: minimax        # MiniMax
```

`recipes/refactor-audit/workflow.yaml` dispatches 5 named lenses to 5 distinct
families, then passes only an anonymous panel bundle to synthesis. As configured,
that avoids a same-family coalition. It does not prove that the lenses'
errors are uncorrelated; that has to be measured.

Providers are declared in `config/providers.yaml` and dispatched by
`mini_ork/dispatch/`. A lane can be repointed when its provider is unavailable, as
`kimi_lens` was, so check `config/agents.yaml` for what each lens runs on today.

### 2. Persistent learning substrate

```bash
mini-ork metrics --recipe refactor-audit | head
# # mini-ork trajectory
# **Cycles:** 12
# **Total cost:** $17.10
# **Total traces:** 6+ per recent cycle
# **Total gradients:** N (extracted via reflect)
```

`state.db` is the substrate. The framework can answer: "what did the audit
cycle from 3 days ago find that today's didn't?" A tool that keeps no record across
sessions has nothing to answer that from.

### 3. Executable specification gate

```bash
# verifiers are plain scripts next to the recipe
recipes/refactor-audit/
  artifact_contract.yaml      # outputs + success_verifiers
  verifiers/lens-completeness.py  # deterministic check
```

`mini-ork verify` runs the recipe's verifier scripts. Pass/fail is mechanical,
not LLM-judged. This is the executable check that Zietsman 2026 says model-on-model
review lacks.

### 4. Self-publishing under mini-ork@local identity

```
$ git log --author=mini-ork@local --oneline -3 -- docs/refactor/synthesis-refactor-audit.md
18bb3186 audit(refactor-audit): publish synthesis from review-t1-certificate-20261029-110750
2a7e2a9f audit(refactor-audit): publish synthesis from review-t1-kernel-hole-3-20261029-110750
15e37622 audit(refactor-audit): publish synthesis from review-t1-collapse-floor-breaker-20261029-110750
```

These are commits mini-ork made itself (October 2026); the file they wrote is
[`docs/refactor/synthesis-refactor-audit.md`](../refactor/synthesis-refactor-audit.md).

### 5. Cross-DF metric trajectory

```bash
mini-ork metrics --recipe refactor-audit --format json | jq '.totals'
# {"cycle_count": 12, "total_cost_usd": 17.10, "trace_count": 6, "gradient_count": N}
```

The default Markdown output also shows the change in cost and wall time between the
first and the last run in the window.

## Self-evolution is class-restricted (don't oversell)

mini-ork's learning chain (`reflect`, then `apply`, recorded in
`version_registry`) is a real durable substrate for cross-cycle learning.
But the *self-improving* claim has a class-restricted truth — and pretending
otherwise is the failure mode this section exists to prevent.

The framework supports two task-class families with **fundamentally
different promotion contracts**:

| Task class | Oracle | Can `mini-ork apply` promote a change? |
|---|---|---|
| Deterministic | External ground truth (typecheck, test suite, schema validator, migration replay). The verifier returns rc=0/1; the oracle is not the framework. | **Yes, and off by default.** The write needs `MO_APPLY_ENABLED=1`, a score on frozen probes and a per-task non-regression gate; a green verifier alone promotes nothing. It works only for recipes that ship probes: `code-fix`, `framework-edit` and `obs-smoke` today, not `db-migration`. |
| LLM-judged only | No external oracle. The promotion gate is the same family distribution that produced the candidate. | **No — operator review required.** `research_synthesis`, `refactor_audit`, `blog-post`, `ui-audit`, `ops-runbook` are **manual-promote-only**: the operator reads the synthesis and decides. |

The reason for the split is mathematical, not stylistic:

- **Zenil 2026** ([arxiv:2601.05280](https://arxiv.org/abs/2601.05280))
  formally proves that recursive self-evolution without an external
  grounding signal `α_t` yields degenerative dynamics in the limit
  (entropy decay + distributional drift). For deterministic task classes
  the verifier *is* the `α_t`. For synthesis classes, no such signal
  exists in the loop — promotion driven by LLM rubric scoring is the
  closed system Zenil's theorem applies to.
- **Setlur 2025** ([arxiv:2502.12118](https://arxiv.org/abs/2502.12118),
  ICML, 82 citations) demonstrates empirically that test-time-compute
  scaling without external verification is suboptimal at every compute
  budget tested.
- **DeVilling 2025** ([arxiv:2510.21861](https://arxiv.org/abs/2510.21861))
  studies 144 recursive self-evaluation sequences and finds that "model
  reviewing its own output" is reformulation, not progress — no
  monotonic quality gain across iterations.

Synthesis-class recipes still get the full mini-ork substrate (state.db
trajectory, gradient extraction, candidate scoring, panel verdicts) — what
they don't get is auto-promotion. The operator stays in the loop because
the framework refuses to fabricate an oracle it doesn't have.

The v0.3 oracle-hardening epic ([`kickoffs/oracle-hardening-v03.md`](../../kickoffs/oracle-hardening-v03.md))
introduces three diagnostics that make this contract enforceable rather
than documentary: a ρ hard-block gate (Bertalanič 2026 family-diversity
precondition becomes load-bearing), a CW-POR authority-capture detector
(Agarwal & Khanna 2025), and a selective-feedback conjunction in
`mini_ork/gates/promotion_gate.py` (Adapala 2025 Anti-Ouroboros).

## Citation-honesty audit trail (2026-06-01)

The DF14 dogfood cycle of `research-synthesis` ran 4 distinct-family lenses
against this positioning doc's argument. **The synthesis flagged the
Rajan 2025 and Nasser 2026 citations as unverifiable by any lens** — all
4 lenses' web-search tools failed to surface the papers.

WebFetch verification against arxiv.org confirmed both citations are
**real and accurate**:

- [arxiv:2511.16708](https://arxiv.org/abs/2511.16708) "Multi-Agent Code Verification via Information Theory" by Shreshth Rajan — exact-match on title, submodularity claim, 4 specialists, ρ=0.05-0.25, 39.7-pp gain. (True of versions 1-3. Version 4, December 2026, withdraws these results; see the table above.)
- [arxiv:2601.05114](https://arxiv.org/abs/2601.05114) "Evaluative Fingerprints" by Wajid Nasser — exact-match on Krippendorff α=0.042, evaluative-fingerprints concept, harshness/leniency axis.

The lens false-negatives are a known limitation: training-cutoffs and
web-search indexing predate Nov 2025+ papers. The lens prompts forbid
fabricating citations (must emit `[lookup: <query>]` placeholder), so the
panel honestly flagged the gap rather than hallucinate. External
WebFetch then closes the loop.

Full audit trail: [`docs/research/citation-verification-2026-06-01.md`](../research/citation-verification-2026-06-01.md)

## Where mini-ork is honest about what it isn't (yet)

- **Whether family diversity pays for itself.** mini-ork enforces different model
  families on a panel. It has not published a measurement showing that this finds more
  real bugs than several passes of the best single model.
- **Four gates exist, and that is all this page claims for them:** the Krippendorff α
  gate, fabricated-bug injection, the citation check and the confidence-interval gate
  (`mini_ork/gates/`, listed in [ROADMAP.md](../../ROADMAP.md)). They shipped in June
  2026, after this page first listed them as missing.

## The one-line summary

mini-ork treats low-correlation evidence and executable verification as
structural requirements rather than conventions.

---

*See also: [README.md](../../README.md) · [ROADMAP.md](../../ROADMAP.md) ·
[docs/refactor/SCALABILITY-AUDIT.md](../refactor/SCALABILITY-AUDIT.md) for the
22-commit dogfood arc where the framework audited itself with 4-family lenses.*

# Kickoff — blog post: who is behind every reviewer?

## Topic

Why "multi-agent review" can be circular when all agents share the same
model family. Drawing from Nasser 2026 (arxiv:2601.05114), where nine LLM
judges hardly agreed (Krippendorff α = 0.042), and Shehata 2026
(arxiv:2604.27274), where swarms of related models put agreement above truth.

## Audience

Senior eng leaders evaluating LLM-agent frameworks for production use.
Already familiar with multi-agent / RAG concepts; not yet familiar with
information-theory framing of agent panels.

## Distribution channel

blog.sourceshift.ai

## Length target

1200 words (±20%)

## Key takeaways

1. Which model judges matters: nine judges, near-zero agreement (Nasser 2026).
2. A panel of related models can converge on agreement instead of truth
   (Shehata 2026). Mixing families is a sensible precaution; nobody has
   shown yet that it finds more bugs, and the post should say so.
3. mini-ork's `config/agents.yaml` lens lanes route to 5 distinct families
   by construction.
4. Detection test: list the model families behind every hunter + every
   validator. If they're all the same vendor, you have a coalition not
   an audit.

## Scope boundaries

- WILL NOT cover: prompt-engineering tricks for individual lenses.
- WILL NOT cover: mini-ork installation / API surface.

## Tone

Sharp, evidence-led, mildly provocative. Second person, contractions OK.
Cite the receipts (Krippendorff α value, the ρ threshold) — don't hand-wave.

## CTA

End with a one-line invitation to inspect mini-ork's lens lanes config
(linked) and run the detection test on the reader's current framework.

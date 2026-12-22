# mini-ork Examples

Start with a dry run of `01-hello-world` to check your install. Additional multi-agent
examples should be added to this index only when their directories exist.

---

## Index

| # | Name | Description | Expected Cost | Expected Runtime | Features |
|---|---|---|---|---|---|
| 01 | [hello-world](./01-hello-world/) | Dry run of `code-fix` on a one-line changelog kickoff | free | a few seconds | install check, no model call |
| — | [certify-demo](./certify-demo/) | A correct fix and a special-cased cheat for the same bug: `mini-ork certify` returns PROVEN vs REFUTED | a few cents per certificate at list price | 1–3 min per certificate | Docker sandbox, adversarial invariants, certificate JSON |

---

## Choosing an Example

**See verification work** → `certify-demo` (`bash examples/certify-demo/demo.sh`). Needs Docker and one model lane.

**Check the install only** → `01-hello-world`, with `MINI_ORK_DRY_RUN=1`. Needs any git
repository and no provider key.

**Multi-agent fan-out** examples are not checked into this repository yet.
Add them as real `examples/NN-<slug>/` directories before linking them from
the index.

---

## Running your own kickoff

1. Write a `kickoff.md` that says what is wrong, which files may change, and, under
   `## Verification commands`, the command that proves the change.
2. `MINI_ORK_DRY_RUN=1 mini-ork run <recipe> kickoff.md` lists the nodes without a model call.
3. `mini-ork run <recipe> kickoff.md` starts the real run.
4. `mini-ork inbox` shows anything that waits for you. Evidence is in `.mini-ork/runs/<run_id>/`.

---

## Adding Your Own Example

1. Create `examples/NN-<slug>/`.
2. Write `kickoff.md`, `expected-output.md`, `README.md`.
3. Add a row to this file's index table.

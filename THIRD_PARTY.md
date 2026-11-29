# Third-party components

mini-ork depends on open-source work. We use it as an engine, keep it upstream, and
contribute fixes back rather than forking. This file records what we use and why.

---

## verifiers (Prime Intellect) — MIT

- **Upstream:** https://github.com/PrimeIntellect-ai/verifiers
- **License:** MIT
- **Version:** `>=0.2.0,<0.4.1` — the `verifiers.v1` namespace, which upstream ships as a
  *preview*. We pin deliberately and bump on purpose. The floor is the first release with
  the `v1.runtimes` shape Crucible calls; the ceiling was raised from `<0.3` to `<0.5` by
  dependabot (PR #230, 2026-10-27). Before accepting that, `mini_ork/runtime/engine.py`'s
  entire surface — `make_runtime`, the four `*Config` classes, and the Runtime protocol
  methods — was checked against **both ends**, `0.2.0` and `0.4.0`, and is unchanged.
  **`0.4.1` is where that stopped being true:** it ships `verifiers.v1.runtimes` with
  `make_runtime` and `ModalConfig` removed (provisioning moved to `make_backend` /
  `provision_runtime`, and `Runtime` lost `start`/`cleanup`), so the ceiling is now the
  exact version that was measured, `<0.4.1`. The check is a test
  (`tests/unit/test_crucible_runtime.py::test_the_engine_api_surface_survives_the_pinned_range`)
  and a CI job (`verifiers-pin`) that installs the floor (`0.2.0`, py3.11) and the ceiling
  (`0.4.0`, py3.12) — both by exact version, because a range re-resolves: `>=0.4,<0.5`
  silently became 0.4.1 the day 0.4.1 shipped, while this file recorded the check as
  having passed against 0.4.0. The test is `skipif`-guarded, so the job also asserts it
  *ran* — a skipped guard would otherwise report success while verifying nothing. The
  next automated bump is therefore verified rather than merely merged. The runtime
  guard `engine._have_verifiers` is narrower than the pin: it asks for `make_runtime`
  rather than for the import, so a version that drops *that entry point* is reported as
  "runtime not installed" instead of raising from inside `_start_verifiers`. It does not
  check the `*Config` classes or the protocol methods — those are the pin test's job, and
  because 0.4.1 dropped them together they are checked together.
- **Used by:** `mini_ork/runtime/` (Crucible — our verified-execution seam). This is the
  **only** import site; nothing else in mini-ork may import `verifiers`, so an upstream API
  change touches exactly one file.
- **What we use it for:** the `verifiers.v1.runtimes` **Runtime protocol** — one interface
  (`start`/`run`/`read`/`stop`/`teardown`) over four interchangeable backends: `docker` and
  `subprocess` locally, `prime` and `modal` in the cloud. That is genuinely better than
  anything we would hand-roll, and it makes cloud execution a config field rather than a
  rewrite. (Their v1 message-DAG trace and interception server are on our roadmap for the
  same reason; not wired yet.)
- **Where we deliberately do not use it: node providers.** `mini_ork/remote/providers/`
  (static, daytona, e2b, modal) is a different layer and does not route through
  `v1.runtimes`, even where the vendor is the same. A node provider answers "where does
  this run's machine come from", then boots a node-agent inside it; the protocol that
  matters — sync, run-dir mirror, reattach, secret scoping — is ours. It also needs verbs
  `Runtime` does not offer at any version through 0.4.0: `attach` by the cloud's handle
  (a later process must find the same node), and `reap(max_age_s)` — a TTL sweep over
  every labelled sandbox the account owns. `Runtime` has `start`/`stop`/`teardown` for a
  runtime you already hold, and no list-by-label API. Routing providers through it would
  trade two thin vendor adapters for losing the reaper. See
  `docs/architecture/cloud-sandbox-providers.md`, "Why this is not `verifiers.v1.runtimes`".
- **Why we depend rather than fork:** upstream ships daily and v1 is explicitly a preview.
  A fork would rot within a month. We depend, pin, and wrap behind our own seam — and when
  `verifiers` is absent, Crucible drives the `docker` CLI directly and behaves identically,
  so mini-ork stays zero-dependency by default.
- **Where we diverge — and where we do not.** It would be wrong to say `verifiers` "scores
  with an LLM judge." In v1 a task's `@vf.reward` is arbitrary Python, and their SWE
  tasksets score on test execution exactly as we do. They also defend against reward hacks,
  but at a **different boundary**. Their interception server sits between the harness and
  the model API, so it can cut egress or rewrite a tool or search result that would let a
  rollout cheat (`docs/v1/architecture.md`: "Intercepting and rewriting tool responses or
  server-side web search results to block reward hacks"). That is a *tool-boundary*
  defence, and it is real. mini-ork's is an *oracle-boundary* defence: a reward function
  returning `1.0` because the test went green still says nothing about whether the
  **passing** patch is **actually correct** — a patch can special-case the test, and a
  tool-boundary proxy cannot see that (~73.6% shortcut rate under compute pressure). The
  two are complementary, not competing. mini-ork adds two layers on top of theirs:
    - **Crucible** (`mini_ork/runtime/`) — execution-anchored outcome. Its `failed` vs
      `error` split is ours: an *error* is a broken environment, not a failed patch, and
      blaming the patch for it is a false-reject (PR #170). A judge may **veto**, never
      **approve** (PR #168, `reward_from_status`).
    - **Assay** — the solve-time oracle (PoC+ extraction, metamorphic amplification, delta
      gating, explicit abstention). This has no counterpart upstream and is the component we
      claim as differentiating.

  See `docs/architecture/verification-stack.md` for where each of these runs, and
  `mini_ork/certify/` for Assay's implementation.

```
MIT License

Copyright (c) Prime Intellect

Permission is hereby granted, free of charge, to any person obtaining a copy
of this software and associated documentation files (the "Software"), to deal
in the Software without restriction, including without limitation the rights
to use, copy, modify, merge, publish, distribute, sublicense, and/or sell
copies of the Software, and to permit persons to whom the Software is
furnished to do so, subject to the following conditions:

The above copyright notice and this permission notice shall be included in all
copies or substantial portions of the Software.

THE SOFTWARE IS PROVIDED "AS IS", WITHOUT WARRANTY OF ANY KIND, EXPRESS OR
IMPLIED, INCLUDING BUT NOT LIMITED TO THE WARRANTIES OF MERCHANTABILITY,
FITNESS FOR A PARTICULAR PURPOSE AND NONINFRINGEMENT. IN NO EVENT SHALL THE
AUTHORS OR COPYRIGHT HOLDERS BE LIABLE FOR ANY CLAIM, DAMAGES OR OTHER
LIABILITY, WHETHER IN AN ACTION OF CONTRACT, TORT OR OTHERWISE, ARISING FROM,
OUT OF OR IN CONNECTION WITH THE SOFTWARE OR THE USE OR OTHER DEALINGS IN THE
SOFTWARE.
```

---

## GEPA — reflective prompt evolution

- **Upstream:** https://github.com/gepa-ai/gepa (paper: arXiv 2507.19457)
- **Used by:** `mini_ork/gepa/` (`MiniOrkGEPAAdapter`)
- **Where we diverge:** upstream GEPA integrations (including the one shipped inside
  `verifiers`) optimize a **single `system_prompt`** against a rubric score. mini-ork
  evolves a **multi-component candidate** — `{planner, implementer, reviewer}` — for an
  orchestrated delivery loop, scored on **real downstream execution outcomes**. Different
  optimization target, different fitness signal.

---

## BoxLite (boxlite-ai) — Apache-2.0

- **Upstream:** https://github.com/boxlite-ai/boxlite
- **License:** Apache-2.0
- **Version:** `boxlite>=0.15,<1` — the `boxlite` **optional** extra
  (`pip install 'mini-ork[boxlite]'`); imported only when `MO_SANDBOX_BACKEND=boxlite`
  is selected, so mini-ork stays zero-dependency by default.
- **Used by:** `mini_ork/runtime/backends/boxlite.py` (the `boxlite` workspace backend).
  This is the **only** import site; nothing else in mini-ork may import `boxlite`.
- **What we use it for:** an embeddable, daemonless micro-VM runtime — each agent runs
  in a hardware-isolated box (Hypervisor.framework on macOS, KVM on Linux) running any
  OCI image, with no root and no background service. It adds two things mini-ork's
  existing `microvm` and `docker` workspace backends lack: a **list API** (so leaked
  boxes can actually be reaped by age) and **per-box egress control** (`allow_net`).

---

## AIO Sandbox (agent-infra)

- **Upstream:** https://github.com/agent-infra/sandbox (the `ghcr.io/agent-infra/sandbox`
  OCI image)
- **License:** as stated in its repository
- **Used by:** `mini_ork/runtime/backends/aio.py` (the `aio` workspace backend). It is
  used as a docker image only — pulled at runtime by the image reference
  `ghcr.io/agent-infra/sandbox:1.11.0`, never vendored into this repository.

---

## deer-flow (ByteDance) — MIT

- **Upstream:** https://github.com/bytedance/deer-flow (vendor
  `backend/packages/harness/deerflow/community/boxlite/`)
- **License:** MIT
- **Used by:** the BoxLite backend's event-loop bridge (`_LoopThread` in
  `mini_ork/runtime/backends/boxlite.py`) is adapted from deer-flow's
  `community/boxlite/provider.py` at commit
  `8e5a1202c32c960d29c47df92198f6ceacc6f8f8`: one private asyncio loop on a daemon
  thread with `asyncio.run_coroutine_threadsafe(...).result(timeout)`, so the async SDK
  is driven from mini-ork's sync `Workspace` seam without the thread-affine greenlet
  `Sync*` API. The AIO backend's run flags and readiness probe are likewise read from
  deer-flow's `community/aio_sandbox/` (the `DISABLE_*` env vars, `SANDBOX_API_KEY`
  auth and `GET /v1/sandbox` probe).
- **Provider vendor knowledge (same commit `8e5a1202c32c960d29c47df92198f6ceacc6f8f8`):**
  the boxd provider ports deer-flow's `community/boxd_sandbox/`, the Tenki
  provider ports `community/tenki/`, the OpenSandbox provider ports
  `community/opensandbox/`, and the veFaaS provider ports
  `community/vefaas_sandbox/` (its BytePlus SigV4 signer is a standard-library
  port of `client.py::sign_v4_headers`).

```
MIT License

Copyright (c) 2025 Bytedance Ltd. and/or its affiliates

Permission is hereby granted, free of charge, to any person obtaining a copy
of this software and associated documentation files (the "Software"), to deal
in the Software without restriction, including without limitation the rights
to use, copy, modify, merge, publish, distribute, sublicense, and/or sell
copies of the Software, and to permit persons to whom the Software is
furnished to do so, subject to the following conditions:

The above copyright notice and this permission notice shall be included in all
copies or substantial portions of the Software.

THE SOFTWARE IS PROVIDED "AS IS", WITHOUT WARRANTY OF ANY KIND, EXPRESS OR
IMPLIED, INCLUDING BUT NOT LIMITED TO THE WARRANTIES OF MERCHANTABILITY,
FITNESS FOR A PARTICULAR PURPOSE AND NONINFRINGEMENT. IN NO EVENT SHALL THE
AUTHORS OR COPYRIGHT HOLDERS BE LIABLE FOR ANY CLAIM, DAMAGES OR OTHER
LIABILITY, WHETHER IN AN ACTION OF CONTRACT, TORT OR OTHERWISE, ARISING FROM,
OUT OF OR IN CONNECTION WITH THE SOFTWARE OR THE USE OR OTHER DEALINGS IN THE
SOFTWARE.
```

---

## boxd — optional extra

- **Package:** `boxd` on PyPI (https://boxd.sh).
- **License:** MIT, as declared in the package metadata (checked on `boxd` 0.3.7).
- **Version:** `boxd>=0.3.7,<1` — the `boxd` **optional** extra
  (`pip install 'mini-ork[boxd]'`); imported only when `provider: boxd` is
  selected.
- **Used by:** `mini_ork/remote/providers/boxd.py` (the `boxd` node provider).
- **What we use it for:** creating, listing and deleting a boxd Ubuntu microVM
  per run and running commands and file transfers in it through the SDK's API;
  the node-agent inside the VM is then reached through boxd's HTTPS edge proxy.

---

## Tenki (Luxor) — optional extra

- **Package:** `tenki` on PyPI (https://luxor.ai).
- **License:** MIT, as declared in the package metadata (checked on `tenki` 1.6.0).
- **Version:** `tenki>=1.6,<2` — the `tenki` **optional** extra
  (`pip install 'mini-ork[tenki]'`); imported only when `provider: tenki` is
  selected.
- **Used by:** `mini_ork/remote/providers/tenki.py` (the Tenki node provider).
- **What we use it for:** creating, listing and deleting a Tenki Ubuntu
  microVM per run and running commands and file transfers in it through the
  SDK's API; the node-agent inside the VM is then reached through the generated
  `…sb.tenki.sh` preview host.

---

## OpenSandbox — optional extra

- **Package:** `opensandbox` on PyPI (https://open-sandbox.ai).
- **License:** Apache-2.0, as declared in the package metadata (license text and the
  OSI classifier; checked on `opensandbox` 1.2.1).
- **Version:** `opensandbox>=1.2,<2` — the `opensandbox` **optional** extra
  (`pip install 'mini-ork[opensandbox]'`); imported only when
  `provider: opensandbox` is selected.
- **Used by:** `mini_ork/remote/providers/opensandbox.py` (the OpenSandbox
  node provider).
- **What we use it for:** creating, listing and deleting a self-hosted
  OpenSandbox container per run and driving exec through its execd proxy.

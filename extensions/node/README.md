# @mini-ork/client

mini-ork from Node and TypeScript. Two surfaces, both thin adapters over
contracts the engine already publishes:

| Surface | Talks to | Use when |
|---|---|---|
| `createMiniOrkRest` | a running `mini-ork serve` (REST, typed from its OpenAPI schema) | a service or UI drives a shared mini-ork |
| `runMiniOrk` | the `mini-ork` CLI and its `--json` result line | a Node process has the engine installed but runs no server |

Nothing here reimplements orchestration. The VS Code extension set the rule
("a thin client"); this package follows it.

## Install

```bash
npm install @mini-ork/client
```

The engine itself is separate: `mini-ork` on `PATH` for the CLI surface
(`curl -fsSL https://raw.githubusercontent.com/SourceShift/mini-ork/main/install.sh | sh`),
or a reachable `mini-ork serve` for the REST surface.

## REST

```ts
import { createMiniOrkRest } from "@mini-ork/client";

const api = createMiniOrkRest({
  baseUrl: "http://127.0.0.1:7090",
  token: process.env.MINI_ORK_TOKEN,       // from <home>/auth-tokens.txt; writes fail closed without it
  home: "/srv/project/.mini-ork",          // optional: X-Mini-Ork-Home
});

const active = await api.GET("/api/v1/runs/active");
const launched = await api.POST("/api/v1/runs", {
  body: { recipe: "code-fix", kickoff_markdown: "# Fix the flaky retry\n…" },
});
```

Every path, method, body and response is typed from `openapi.json`, so a route
the engine renames fails at compile time here.

## CLI (no server)

```ts
import { runMiniOrk } from "@mini-ork/client";

const result = await runMiniOrk({
  kickoff: "/repo/kickoffs/fix-retry.md",
  recipe: "code-fix",
  targetCwd: "/repo",                       // MO_TARGET_CWD: the lanes operate here
  home: "/repo/.mini-ork",                  // MINI_ORK_HOME
  mode: "live",
});
if (!result.ok) console.error(result.stderr);
console.log(result.run_id, result.verdict, result.plan_path);
```

`runMiniOrk` mirrors `mini_ork/client.py`: it reads the **last**
`mini_ork_result={…}` line, falls back to the legacy `run_id=` / `plan_path=`
lines when the contract line is absent, never throws on a failed run (`ok`
is false), and throws only when the binary cannot be started, naming it.

## Regenerating the types

```bash
npm run gen:openapi   # python3 scripts/dump-openapi.py openapi.json — from the engine checkout
npm run gen:types     # openapi-typescript openapi.json -o src/types.ts
npm test
```

Commit `openapi.json` and `src/types.ts` together; the version of this package
tracks the engine's (`mini_ork/version.py`).

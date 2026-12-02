/**
 * @mini-ork/client — mini-ork from Node and TypeScript.
 *
 * Two surfaces, both thin:
 *
 * - `createMiniOrkRest` talks to a running `mini-ork serve` over its REST API,
 *   typed from the server's OpenAPI schema.
 * - `runMiniOrk` runs the `mini-ork` CLI and reads its `--json` result
 *   contract, for a consumer that has the engine installed but no server.
 *
 * Neither reimplements orchestration; both are adapters over contracts the
 * engine already publishes (docs/plans/2026-12-02-ecosystem-host-plugins.md).
 */
export { createMiniOrkRest, buildHeaders } from "./rest.js";
export type { MiniOrkRest, MiniOrkRestOptions, LaunchRunBody } from "./rest.js";
export {
  runMiniOrk,
  interpretRunOutput,
  parseResultJson,
  lastValue,
  buildRunArgv,
  buildRunEnv,
} from "./cli.js";
export type { RunRequest, RunResult, MiniOrkCliOptions } from "./cli.js";
export type { paths, components } from "./types.js";

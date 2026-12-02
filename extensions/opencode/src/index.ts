/**
 * opencode-mini-ork — mini-ork inside OpenCode.
 *
 * A thin adapter: it registers the mini-ork MCP server (`mini-ork mcp-context`,
 * read-only: runs, learnings, cost, lanes, recipes, drafts) with OpenCode's MCP
 * registry at startup. It reimplements no orchestration and reads no secret;
 * `mini-ork` must be on PATH (the engine's installer puts it there).
 *
 * Run control (`start_run`, `stop_run`, `certify`) is a second, separately
 * named server, `mini-ork-control`, added only when the operator sets
 * `MINI_ORK_OPENCODE_CONTROL=1` — the same opt-in posture as the Claude Code /
 * Codex / Gemini plugins (docs/operator/host-plugins.md).
 *
 * A server the user already configured under the same name is left alone:
 * the plugin fills gaps, it never overwrites.
 */
import { Plugin } from "@opencode/plugin";

export const SERVER_NAME = "mini-ork";
export const CONTROL_SERVER_NAME = "mini-ork-control";
export const CONTROL_ENV = "MINI_ORK_OPENCODE_CONTROL";

/** The shape of a local (stdio) MCP server as OpenCode's schema spells it. */
export interface LocalServer {
  readonly type: "local";
  readonly command: readonly string[];
}

/** The subset of OpenCode's `MCPEditor` this plugin uses; structural on purpose. */
export interface EditorLike {
  get(name: string): unknown;
  set(name: string, config: never): void;
}

/** The servers to register for a given environment. Pure; exported for tests. */
export function serverConfigs(env: Readonly<Record<string, string | undefined>>): ReadonlyArray<readonly [string, LocalServer]> {
  const servers: Array<readonly [string, LocalServer]> = [
    [SERVER_NAME, { type: "local", command: ["mini-ork", "mcp-context"] }],
  ];
  if (env[CONTROL_ENV] === "1") {
    servers.push([CONTROL_SERVER_NAME, { type: "local", command: ["mini-ork", "mcp-context", "--control"] }]);
  }
  return servers;
}

/**
 * Register the servers that are not already configured. Returns the names it
 * added, so a caller (or a test) can see what changed.
 */
export function applyServers(editor: EditorLike, env: Readonly<Record<string, string | undefined>>): string[] {
  const added: string[] = [];
  for (const [name, config] of serverConfigs(env)) {
    if (editor.get(name) !== undefined) continue;
    editor.set(name, config as never);
    added.push(name);
  }
  return added;
}

export default Plugin.define({
  id: "mini-ork",
  async setup(ctx) {
    await ctx.mcp.transform((editor) => {
      applyServers(editor as unknown as EditorLike, process.env);
    });
  },
});

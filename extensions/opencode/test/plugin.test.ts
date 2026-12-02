import assert from "node:assert/strict";
import { test } from "node:test";

import plugin, { CONTROL_ENV, CONTROL_SERVER_NAME, SERVER_NAME, applyServers, serverConfigs } from "../src/index.js";

function fakeEditor(existing: Record<string, unknown> = {}) {
  const store: Record<string, unknown> = { ...existing };
  return {
    store,
    get(name: string) {
      return store[name];
    },
    set(name: string, config: never) {
      store[name] = config;
    },
  };
}

test("by default exactly one read-only server is registered", () => {
  const configs = serverConfigs({});
  assert.deepEqual(configs, [[SERVER_NAME, { type: "local", command: ["mini-ork", "mcp-context"] }]]);
  assert.ok(!JSON.stringify(configs).includes("--control"));
});

test("control is a second named server, added only by the env opt-in", () => {
  const configs = serverConfigs({ [CONTROL_ENV]: "1" });
  assert.equal(configs.length, 2);
  assert.deepEqual(configs[1], [
    CONTROL_SERVER_NAME,
    { type: "local", command: ["mini-ork", "mcp-context", "--control"] },
  ]);
  assert.equal(serverConfigs({ [CONTROL_ENV]: "yes" }).length, 1, "only the literal 1 opts in");
});

test("an existing user-configured server is never overwritten", () => {
  const mine = { type: "local", command: ["/opt/mini-ork/bin/mini-ork", "mcp-context"] };
  const editor = fakeEditor({ [SERVER_NAME]: mine });
  const added = applyServers(editor, { [CONTROL_ENV]: "1" });
  assert.deepEqual(added, [CONTROL_SERVER_NAME]);
  assert.equal(editor.store[SERVER_NAME], mine);
});

test("the plugin registers through ctx.mcp.transform and has a stable id", async () => {
  assert.equal(plugin.id, "mini-ork");
  const editor = fakeEditor();
  let transforms = 0;
  const ctx = {
    mcp: {
      transform: async (cb: (e: typeof editor) => void) => {
        transforms += 1;
        cb(editor);
        return {};
      },
    },
  };
  const prior = process.env[CONTROL_ENV];
  delete process.env[CONTROL_ENV];
  try {
    await plugin.setup(ctx as unknown as Parameters<typeof plugin.setup>[0]);
  } finally {
    if (prior !== undefined) process.env[CONTROL_ENV] = prior;
  }
  assert.equal(transforms, 1);
  assert.deepEqual(Object.keys(editor.store), [SERVER_NAME]);
});

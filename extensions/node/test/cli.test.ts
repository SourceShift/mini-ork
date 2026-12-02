import assert from "node:assert/strict";
import { test } from "node:test";

import {
  buildRunArgv,
  buildRunEnv,
  interpretRunOutput,
  lastValue,
  parseResultJson,
  runMiniOrk,
} from "../src/cli.js";

const CONTRACT_OUTPUT = [
  "classifying…",
  "run_id=run-1",
  'mini_ork_result={"run_id":"run-1781509524-39638","task_class":"code_fix","plan_path":"/tmp/plan.json","verdict":"pass"}',
  "",
].join("\n");

test("the last mini_ork_result line wins and is parsed as the contract", () => {
  const out = `${CONTRACT_OUTPUT}\nmini_ork_result={"run_id":"run-2","task_class":"docs","plan_path":"","verdict":"fail"}\n`;
  const result = interpretRunOutput(["mini-ork", "run", "k.md", "--json"], 1, out, "");
  assert.equal(result.run_id, "run-2");
  assert.equal(result.task_class, "docs");
  assert.equal(result.plan_path, null);
  assert.equal(result.verdict, "fail");
  assert.equal(result.ok, false);
  assert.deepEqual(result.result, { run_id: "run-2", task_class: "docs", plan_path: "", verdict: "fail" });
});

test("a contract line that is not an object is treated as absent", () => {
  assert.equal(parseResultJson("mini_ork_result=[1,2]"), null);
  assert.equal(parseResultJson("mini_ork_result=not json"), null);
  assert.equal(parseResultJson("nothing here"), null);
});

test("without the contract line the legacy key=value lines are read", () => {
  const out = 'run_id=run-9\ntask_class=code_fix\nplan_path=/p/plan.json\n{"verdict": "pass"}\n';
  const result = interpretRunOutput(["mini-ork", "run", "k.md", "--json"], 0, out, "");
  assert.equal(result.run_id, "run-9");
  assert.equal(result.task_class, "code_fix");
  assert.equal(result.plan_path, "/p/plan.json");
  assert.equal(result.verdict, "pass");
  assert.equal(result.result, null);
  assert.equal(result.ok, true);
});

test("lastValue takes the last matching line, trimmed", () => {
  assert.equal(lastValue("run_id=a\nrun_id= b \n", "run_id="), "b");
  assert.equal(lastValue("x=1", "run_id="), "");
});

test("argv forces the recipe only when given and always asks for --json", () => {
  assert.deepEqual(buildRunArgv("mini-ork", { kickoff: "k.md" }), ["mini-ork", "run", "k.md", "--json"]);
  assert.deepEqual(buildRunArgv("/x/bin/mini-ork", { kickoff: "k.md", recipe: "code-fix" }), [
    "/x/bin/mini-ork",
    "run",
    "code-fix",
    "k.md",
    "--json",
  ]);
});

test("env pins MO_TARGET_CWD and honours mode and home", () => {
  const base = { PATH: "/usr/bin", MINI_ORK_DRY_RUN: "1" };
  const live = buildRunEnv({ kickoff: "k.md", mode: "live", targetCwd: "/repo", home: "/repo/.mini-ork" }, base);
  assert.equal(live.MO_TARGET_CWD, "/repo");
  assert.equal(live.MINI_ORK_HOME, "/repo/.mini-ork");
  assert.equal(live.MINI_ORK_DRY_RUN, undefined);
  const dry = buildRunEnv({ kickoff: "k.md", mode: "dry-run", cwd: "/work" }, { PATH: "/usr/bin" });
  assert.equal(dry.MINI_ORK_DRY_RUN, "1");
  assert.equal(dry.MO_TARGET_CWD, "/work");
  assert.equal(dry.PATH, "/usr/bin");
});

test("a missing binary rejects with a message naming it, never a bare ENOENT", async () => {
  await assert.rejects(
    runMiniOrk({ kickoff: "k.md" }, { binary: "/definitely/not/here/mini-ork" }),
    (error: Error) => /could not start \/definitely\/not\/here\/mini-ork: ENOENT/.test(error.message),
  );
});

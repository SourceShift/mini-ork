/**
 * The no-server path: run the `mini-ork` CLI and read its machine-readable
 * result.
 *
 * `mini-ork run … --json` ends with one line `mini_ork_result={…}`; everything
 * else on stdout is human progress. This module mirrors `mini_ork/client.py`
 * (`_parse_result_json`, `_last_value`): the LAST such line wins, a line that
 * is not valid JSON is treated as absent, and when the contract line is
 * missing the legacy `run_id=` / `task_class=` / `plan_path=` lines are read
 * instead so an early exit still yields what it printed.
 */
import { spawn } from "node:child_process";

export interface RunRequest {
  /** Path to the kickoff markdown file (one deliverable per kickoff). */
  kickoff: string;
  /** Force a recipe (`code-fix`, `framework-edit`, …); omit to classify. */
  recipe?: string;
  /** `dry-run` sets `MINI_ORK_DRY_RUN=1`; `live` unsets it. Default: the environment as is. */
  mode?: "dry-run" | "live";
  /** Directory the lanes operate on (`MO_TARGET_CWD`). Default: `cwd`. */
  targetCwd?: string;
  /** `MINI_ORK_HOME`: where state lives (default `<cwd>/.mini-ork`). */
  home?: string;
  /** Extra environment for the child; never put secrets in argv. */
  env?: Record<string, string>;
  /** Working directory for the CLI process. Default: `process.cwd()`. */
  cwd?: string;
}

export interface RunResult {
  ok: boolean;
  returncode: number;
  run_id: string;
  task_class: string;
  plan_path: string | null;
  verdict: string;
  /** The parsed `mini_ork_result` payload, or null when the line was absent. */
  result: Record<string, unknown> | null;
  /** The argv that ran, for logs. */
  command: string[];
  stdout: string;
  stderr: string;
}

export interface MiniOrkCliOptions {
  /**
   * The launcher to run. Default: `mini-ork` on PATH (what `install.sh`
   * puts in `~/.local/bin`). A checkout's `bin/mini-ork` also works.
   */
  binary?: string;
}

const RESULT_PREFIX = "mini_ork_result=";

/** Last value of a `prefix…` line, as `mini_ork.client._last_value` does. */
export function lastValue(output: string, prefix: string): string {
  let value = "";
  for (const line of output.split(/\r?\n/)) {
    if (line.startsWith(prefix)) value = line.slice(prefix.length).trim();
  }
  return value;
}

/** The payload of the last `mini_ork_result={…}` line, or null. */
export function parseResultJson(output: string): Record<string, unknown> | null {
  const line = lastValue(output, RESULT_PREFIX);
  if (!line) return null;
  try {
    const parsed: unknown = JSON.parse(line);
    return parsed !== null && typeof parsed === "object" && !Array.isArray(parsed)
      ? (parsed as Record<string, unknown>)
      : null;
  } catch {
    return null;
  }
}

function jsonishVerdict(output: string): string {
  const matches = [...output.matchAll(/"verdict"\s*:\s*"([^"]+)"/g)];
  return matches.length ? matches[matches.length - 1]![1]! : "";
}

/** Turn CLI output + exit code into a `RunResult`. Pure; exported for tests. */
export function interpretRunOutput(command: string[], returncode: number, stdout: string, stderr: string): RunResult {
  const result = parseResultJson(stdout);
  const str = (v: unknown): string => (typeof v === "string" ? v : "");
  if (result) {
    const planRaw = str(result.plan_path);
    return {
      ok: returncode === 0,
      returncode,
      run_id: str(result.run_id),
      task_class: str(result.task_class),
      plan_path: planRaw || null,
      verdict: str(result.verdict),
      result,
      command,
      stdout,
      stderr,
    };
  }
  const planRaw = lastValue(stdout, "plan_path=");
  return {
    ok: returncode === 0,
    returncode,
    run_id: lastValue(stdout, "run_id="),
    task_class: lastValue(stdout, "task_class="),
    plan_path: planRaw || null,
    verdict: jsonishVerdict(stdout),
    result: null,
    command,
    stdout,
    stderr,
  };
}

/** The argv for a run request. Pure; exported for tests. */
export function buildRunArgv(binary: string, request: RunRequest): string[] {
  const argv = [binary, "run"];
  if (request.recipe) argv.push(request.recipe);
  argv.push(request.kickoff, "--json");
  return argv;
}

/** The environment for a run request. Pure; exported for tests. */
export function buildRunEnv(request: RunRequest, base: NodeJS.ProcessEnv = process.env): NodeJS.ProcessEnv {
  const env: NodeJS.ProcessEnv = { ...base, ...(request.env ?? {}) };
  env.MO_TARGET_CWD = request.targetCwd ?? request.cwd ?? process.cwd();
  if (request.home) env.MINI_ORK_HOME = request.home;
  if (request.mode === "dry-run") env.MINI_ORK_DRY_RUN = "1";
  if (request.mode === "live") delete env.MINI_ORK_DRY_RUN;
  return env;
}

/**
 * Run `mini-ork run` and return its result. Never throws on a failed run:
 * `ok` is false and `stderr` says why. Throws only when the binary cannot be
 * spawned at all (not installed), naming it.
 */
export async function runMiniOrk(request: RunRequest, options: MiniOrkCliOptions = {}): Promise<RunResult> {
  const binary = options.binary ?? "mini-ork";
  const argv = buildRunArgv(binary, request);
  const env = buildRunEnv(request);
  return new Promise<RunResult>((resolve, reject) => {
    const child = spawn(argv[0]!, argv.slice(1), {
      cwd: request.cwd ?? process.cwd(),
      env,
      stdio: ["ignore", "pipe", "pipe"],
    });
    let stdout = "";
    let stderr = "";
    child.stdout.on("data", (chunk: Buffer) => (stdout += chunk.toString("utf8")));
    child.stderr.on("data", (chunk: Buffer) => (stderr += chunk.toString("utf8")));
    child.on("error", (error: NodeJS.ErrnoException) => {
      reject(
        new Error(
          `could not start ${binary}: ${error.code ?? error.message}. ` +
            "Install mini-ork (install.sh puts `mini-ork` on PATH) or pass { binary }.",
        ),
      );
    });
    child.on("close", (code) => resolve(interpretRunOutput(argv, code ?? 1, stdout, stderr)));
  });
}

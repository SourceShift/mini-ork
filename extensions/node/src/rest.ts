/**
 * Typed client for the `mini-ork serve` REST API.
 *
 * The types come from the server's own OpenAPI schema (`openapi.json`,
 * regenerated with `npm run gen:openapi && npm run gen:types`), so a route
 * the engine renames fails at compile time here instead of at runtime in
 * the consumer. The client itself is `openapi-fetch`: no orchestration is
 * reimplemented, every call is one HTTP request the server already serves.
 */
import createClient, { type Client } from "openapi-fetch";

import type { paths } from "./types.js";

export interface MiniOrkRestOptions {
  /** Where `mini-ork serve` listens, e.g. `http://127.0.0.1:7090`. */
  baseUrl: string;
  /**
   * Operator token from `<home>/auth-tokens.txt`. Sent as `Authorization:
   * Bearer …`. Write endpoints fail closed without it; read endpoints on a
   * loopback server need none.
   */
  token?: string;
  /**
   * The `.mini-ork` home this client scopes requests to, sent as the
   * `X-Mini-Ork-Home` header. Omit to use the server's default home.
   */
  home?: string;
  /** Replace the global `fetch` (tests, custom agents). */
  fetch?: typeof fetch;
}

export type MiniOrkRest = Client<paths>;

/** Build the headers every request carries. Exported for the tests. */
export function buildHeaders(options: Pick<MiniOrkRestOptions, "token" | "home">): Record<string, string> {
  const headers: Record<string, string> = {};
  if (options.token) {
    if (/[\r\n]/.test(options.token)) {
      throw new Error("mini-ork token contains a line break; a header value cannot");
    }
    headers.Authorization = `Bearer ${options.token}`;
  }
  if (options.home) headers["X-Mini-Ork-Home"] = options.home;
  return headers;
}

/**
 * A client whose methods are typed by route:
 *
 * ```ts
 * const api = createMiniOrkRest({ baseUrl: "http://127.0.0.1:7090" });
 * const { data } = await api.GET("/api/v1/runs/active");
 * const launch = await api.POST("/api/v1/runs", {
 *   body: { recipe: "code-fix", kickoff_markdown: "# Fix …" },
 * });
 * ```
 */
export function createMiniOrkRest(options: MiniOrkRestOptions): MiniOrkRest {
  const baseUrl = options.baseUrl.replace(/\/+$/, "");
  return createClient<paths>({
    baseUrl,
    headers: buildHeaders(options),
    ...(options.fetch ? { fetch: options.fetch } : {}),
  });
}

/** The request body `POST /api/v1/runs` accepts, lifted from the schema. */
export type LaunchRunBody =
  paths["/api/v1/runs"]["post"]["requestBody"] extends { content: { "application/json": infer B } } ? B : never;

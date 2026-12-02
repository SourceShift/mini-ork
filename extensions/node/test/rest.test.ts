import assert from "node:assert/strict";
import { test } from "node:test";

import { buildHeaders, createMiniOrkRest } from "../src/rest.js";

test("headers carry the bearer token and the home, and nothing else", () => {
  assert.deepEqual(buildHeaders({}), {});
  assert.deepEqual(buildHeaders({ token: "abc", home: "/p/.mini-ork" }), {
    Authorization: "Bearer abc",
    "X-Mini-Ork-Home": "/p/.mini-ork",
  });
  assert.throws(() => buildHeaders({ token: "a\nb" }), /line break/);
});

test("a typed GET hits the server's route with the configured headers", async () => {
  const seen: { url: string; headers: Record<string, string> }[] = [];
  // openapi-fetch builds a Request and calls fetch(request): headers and
  // body live on the Request, not on an init object.
  const fakeFetch: typeof fetch = async (input, init) => {
    const request = input instanceof Request ? input : new Request(input, init);
    const headers: Record<string, string> = {};
    request.headers.forEach((v, k) => (headers[k] = v));
    seen.push({ url: request.url, headers });
    return new Response(JSON.stringify({ ok: true }), {
      status: 200,
      headers: { "content-type": "application/json" },
    });
  };
  const api = createMiniOrkRest({ baseUrl: "http://127.0.0.1:7090/", token: "t0k", fetch: fakeFetch });
  const { data, response } = await api.GET("/api/v1/health");
  assert.equal(response.status, 200);
  assert.deepEqual(data, { ok: true });
  assert.equal(seen.length, 1);
  assert.equal(seen[0]!.url, "http://127.0.0.1:7090/api/v1/health");
  assert.equal(seen[0]!.headers.authorization, "Bearer t0k");
});

test("a typed POST sends the launch body as JSON", async () => {
  let body: unknown;
  const fakeFetch: typeof fetch = async (input, init) => {
    const request = input instanceof Request ? input : new Request(input, init);
    body = JSON.parse(await request.text());
    assert.equal(request.url, "http://h:1/api/v1/runs");
    assert.equal(request.method, "POST");
    assert.equal(request.headers.get("content-type"), "application/json");
    return new Response(JSON.stringify({ ok: true, run_id: "run-1" }), {
      status: 200,
      headers: { "content-type": "application/json" },
    });
  };
  const api = createMiniOrkRest({ baseUrl: "http://h:1", fetch: fakeFetch });
  const { data } = await api.POST("/api/v1/runs", {
    body: { recipe: "code-fix", kickoff_markdown: "# Fix the thing" },
  });
  assert.deepEqual(body, { recipe: "code-fix", kickoff_markdown: "# Fix the thing" });
  assert.deepEqual(data, { ok: true, run_id: "run-1" });
});

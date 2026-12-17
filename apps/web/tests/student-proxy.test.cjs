const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const test = require("node:test");
const vm = require("node:vm");
const ts = require("typescript");

const compiled = ts.transpileModule(
  fs.readFileSync(path.join(__dirname, "../src/app/api/student/[...path]/route.ts"), "utf8"),
  { compilerOptions: { module: ts.ModuleKind.CommonJS, target: ts.ScriptTarget.ES2022 } },
).outputText;

const syntheticTma = "auth_date=1700000000&hash=SYNTHETIC_HASH&user=%7B%22id%22%3A1%7D";
const syntheticInjected = "PRIVATE_SYNTHETIC_TMA_VALUE";

function route(fetch) {
  const exports = {};
  vm.runInNewContext(compiled, {
    exports,
    require,
    fetch,
    process: { env: { INTERNAL_API_URL: "http://synthetic-backend:8000/" } },
    AbortSignal,
    URL,
  });
  return exports;
}

function request(method = "GET", { tma = syntheticTma, origin = "https://kunkor.example", body = {}, idem } = {}) {
  const headers = {};
  if (tma) headers.Authorization = `TMA ${tma}`;
  if (origin) headers.origin = origin;
  if (idem) headers["Idempotency-Key"] = idem;
  return new Request("https://kunkor.example/api/student/identity/me", {
    method,
    headers,
    ...(method !== "GET" ? { body: JSON.stringify(body) } : {}),
  });
}

const context = (...path) => ({ params: Promise.resolve({ path }) });

test("allowlisted student endpoints are proxied with the TMA header and no-store", async () => {
  let upstream;
  const handlers = route(async (url, options) => {
    upstream = { url, options };
    return Response.json({ id: "student-1" });
  });
  for (const segments of [["identity", "me"], ["identity", "context"], ["consultation", "me"], ["consultation", "active-plan"], ["consultation", "history"]]) {
    const response = await handlers.GET(request(), context(...segments));
    assert.equal(response.status, 200);
    assert.equal(response.headers.get("Cache-Control"), "no-store");
    assert.equal(upstream.url, `http://synthetic-backend:8000/api/v1/${segments.join("/")}`);
    assert.equal(upstream.options.headers.Authorization, `TMA ${syntheticTma}`);
    assert.equal(upstream.options.cache, "no-store");
    assert.equal(upstream.options.redirect, "error");
    assert.ok(upstream.options.signal instanceof AbortSignal);
  }
});

test("missing or malformed TMA credentials are rejected before contacting the backend", async () => {
  const handlers = route(() => {
    throw new Error("must not fetch");
  });
  for (const tma of [null, "", "not-a-tma-header", "auth_date=1700000000", "hash=only"]) {
    const response = await handlers.GET(request("GET", { tma }), context("identity", "me"));
    assert.equal(response.status, 401);
  }
});

test("admin and unlisted paths are denied, so the proxy cannot tunnel to the backend", async () => {
  const handlers = route(() => {
    throw new Error("must not fetch");
  });
  const denied = [
    ["admin", "content", "books"],
    ["content", "books"],
    ["identity", "me", "extra"],
    ["operations", "students"],
    ["telegram", "webhook"],
    ["..", "identity", "me"],
  ];
  for (const segments of denied) {
    const response = await handlers.GET(request(), context(...segments));
    assert.equal(response.status, 404);
  }
});

test("PATCH is allowed only on identity/me", async () => {
  let captured;
  const handlers = route(async (url, options) => {
    captured = options;
    return Response.json({ ok: true });
  });
  const allowed = await handlers.PATCH(request("PATCH", { body: { grade: "G12" } }), context("identity", "me"));
  assert.equal(allowed.status, 200);
  assert.equal(captured.method, "PATCH");

  const blocked = route(() => {
    throw new Error("must not fetch");
  });
  const denied = await blocked.PATCH(request("PATCH"), context("consultation", "progress"));
  assert.equal(denied.status, 404);
});

test("cross origin and missing origin mutations are rejected", async () => {
  const handlers = route(() => {
    throw new Error("must not fetch");
  });
  for (const origin of ["https://attacker.example", ""]) {
    const response = await handlers.POST(request("POST", { origin }), context("consultation", "progress"));
    assert.equal(response.status, 403);
  }
});

test("Idempotency-Key is forwarded on POST and never required on GET", async () => {
  let captured;
  const handlers = route(async (url, options) => {
    captured = options;
    return Response.json({ status: "ok" });
  });
  await handlers.POST(request("POST", { idem: "progress-key-1" }), context("consultation", "progress"));
  assert.equal(captured.headers["Idempotency-Key"], "progress-key-1");
  const get = await handlers.GET(request(), context("identity", "me"));
  assert.equal(get.status, 200);
  assert.equal(captured.headers["Idempotency-Key"], undefined);
});

test("oversized bodies are rejected before forwarding", async () => {
  const handlers = route(() => {
    throw new Error("must not fetch");
  });
  const big = { student_notes: "x".repeat(70000) };
  const response = await handlers.POST(request("POST", { body: big }), context("consultation", "progress"));
  assert.equal(response.status, 413);
});

test("malformed JSON bodies are rejected with 400", async () => {
  const handlers = route(() => {
    throw new Error("must not fetch");
  });
  const raw = new Request("https://kunkor.example/api/student/consultation/progress", {
    method: "POST",
    headers: { Authorization: `TMA ${syntheticTma}`, origin: "https://kunkor.example", "Content-Type": "application/json" },
    body: "{not json",
  });
  const response = await handlers.POST(raw, context("consultation", "progress"));
  assert.equal(response.status, 400);
});

test("upstream 5xx and transport failures become 502 without leaking diagnostics", async () => {
  for (const fetch of [
    async () => new Response(syntheticInjected, { status: 500 }),
    async () => {
      throw new Error(syntheticInjected);
    },
  ]) {
    const response = await route(fetch).GET(request(), context("identity", "me"));
    assert.equal(response.status, 502);
    assert.ok(!(await response.text()).includes(syntheticInjected));
  }
});

test("upstream validation errors never reflect the TMA header or raw payloads", async () => {
  const handlers = route(async () =>
    Response.json({ detail: [{ msg: "invalid", input: syntheticInjected }] }, { status: 422 }),
  );
  const response = await handlers.POST(request("POST", { idem: "k" }), context("consultation", "progress"));
  assert.equal(response.status, 422);
  const text = await response.text();
  assert.ok(!text.includes(syntheticInjected));
  assert.ok(!text.includes("hash="));
});

test("the admin credential is never forwarded by the student proxy", async () => {
  let captured;
  const handlers = route(async (url, options) => {
    captured = options;
    return Response.json({ ok: true });
  });
  await handlers.GET(request(), context("identity", "me"));
  assert.equal(captured.headers["X-Admin-Api-Key"], undefined);
  assert.equal(captured.headers.cookie, undefined);
});

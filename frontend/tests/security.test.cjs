const assert = require("node:assert/strict");
const { readFileSync } = require("node:fs");
const { join } = require("node:path");
const { test } = require("node:test");
const vm = require("node:vm");
const ts = require("typescript");

function source(file) {
  return readFileSync(join(__dirname, "..", file), "utf8");
}

test("browser requests use first-party cookies and erase legacy tokens", async () => {
  const stored = new Map([["px_auth_token", "old"], ["px_theme", "dark"]]);
  const cookies = [];
  const calls = [];
  const context = {
    exports: {},
    process: { env: { NEXT_PUBLIC_API_BASE: "https://api.example.org" } },
    window: { location: new URL("https://market.example.com") },
    document: { set cookie(value) { cookies.push(value); } },
    localStorage: {
      removeItem: (key) => stored.delete(key),
      setItem: (key, value) => stored.set(key, value),
      getItem: (key) => stored.get(key),
    },
    fetch: async (url, options) => {
      calls.push({ url, options });
      return Response.json({ ticket: "single-use" });
    },
    URL,
  };
  const js = ts.transpileModule(source("src/lib/api.ts"), {
    compilerOptions: { module: ts.ModuleKind.CommonJS, target: ts.ScriptTarget.ES2022 },
  });
  vm.runInNewContext(js.outputText, context);
  const client = context.exports;
  client.setToken("must-not-be-stored");
  assert.deepEqual([...stored], [["px_theme", "dark"]]);
  assert.ok(cookies.some((cookie) => cookie.startsWith("px_session=1;")));
  assert.ok(!cookies.join("").includes("must-not-be-stored"));
  await client.api("/auth/me");
  assert.equal(await client.getWebSocketUrl("/chat/ws/1"), "wss://api.example.org/chat/ws/1?ticket=single-use");
  await client.logout();
  assert.deepEqual(calls.map(({ url }) => url), ["/api/auth/me", "/api/auth/ws-ticket", "/api/auth/logout"]);
  for (const { options } of calls) {
    assert.equal(options.credentials, "include");
    assert.equal(options.headers?.Authorization, undefined);
  }
  context.fetch = async () => new Response("", { status: 503 });
  await assert.rejects(client.logout(), /Sign-out/);
});

test("only public static files are cached and old private caches are purged", async () => {
  const events = {};
  const writes = [];
  const deleted = [];
  const origin = "https://market.example.com";
  const cache = {
    match: async () => undefined,
    put: async (request) => writes.push(request.url),
    addAll: async (paths) => assert.ok(paths.includes("/offline.html") && !paths.includes("/")),
  };
  const context = {
    URL, Response,
    self: {
      location: { origin },
      addEventListener: (name, cb) => { events[name] = cb; },
      skipWaiting() {},
      clients: { claim() {} },
    },
    caches: {
      open: async () => cache,
      keys: async () => ["px-pwa-v4", "px-pwa-v5", "another-app"],
      delete: async (name) => deleted.push(name),
      match: async (path) => new Response(path),
    },
    fetch: async () => new Response("OK"),
  };
  vm.runInNewContext(source("public/sw.js"), context);
  for (const event of ["install", "activate"]) {
    let work;
    events[event]({ waitUntil: (promise) => { work = promise; } });
    await work;
  }
  assert.deepEqual(deleted, ["px-pwa-v4"]);
  function request(path, mode = "cors") {
    let response;
    events.fetch({
      request: { url: origin + path, method: "GET", headers: new Headers(), mode },
      respondWith: (promise) => { response = promise; },
    });
    return response;
  }
  for (const path of ["/api/auth/me", "/auth/me/export", "/admin/users", "/chat/inbox",
    "/transactions/mine", "/uploads/user.png", "/icons/a.png?token=secret"]) {
    assert.equal(request(path), undefined);
  }
  await request("/profile", "navigate");
  await request("/_next/static/chunk.js");
  context.fetch = async () => new Response("private", { headers: { "Cache-Control": "private, no-store" } });
  await request("/icons/private.png");
  assert.deepEqual(writes, [origin + "/_next/static/chunk.js"]);
  context.fetch = async () => { throw new Error("offline"); };
  assert.equal(await (await request("/profile", "navigate")).text(), "/offline.html");
});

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

test("logout unsubscribes active browser push subscription and forwards push_endpoint", async () => {
  let unsubscribed = false;
  const calls = [];
  const endpoint = "https://fcm.googleapis.com/fcm/send/shared-device-sub";
  const context = {
    exports: {},
    process: { env: { NEXT_PUBLIC_API_BASE: "https://api.example.org" } },
    window: { location: new URL("https://market.example.com") },
    document: { cookie: "" },
    localStorage: { removeItem() {}, get length() { return 0; }, key() { return null; } },
    navigator: {
      serviceWorker: {
        getRegistration: async () => ({
          pushManager: {
            getSubscription: async () => ({
              endpoint,
              unsubscribe: async () => { unsubscribed = true; return true; },
            }),
          },
        }),
      },
    },
    setTimeout,
    fetch: async (url, options) => {
      calls.push({ url, options });
      return new Response(JSON.stringify({ message: "Logged out successfully" }), { status: 200 });
    },
    URL,
  };
  const js = ts.transpileModule(source("src/lib/api.ts"), {
    compilerOptions: { module: ts.ModuleKind.CommonJS, target: ts.ScriptTarget.ES2022 },
  });
  vm.runInNewContext(js.outputText, context);
  await context.exports.logout();
  assert.equal(unsubscribed, true);
  assert.equal(calls.length, 1);
  assert.equal(calls[0].url, "/api/auth/logout");
  assert.deepEqual(JSON.parse(calls[0].options.body), { push_endpoint: endpoint });
});

test("resolveImageUrl blocks arbitrary relative routes, S3 wildcards, and logout scrubs shared-device state", () => {
  const stored = new Map([
    ["px_auth_token", "old"],
    ["px_theme", "dark"],
    ["px_new_listing_draft_v2", "{\"pickup_area\":\"Hostel B Room 204\"}"],
    ["px_pending_signup", "{\"email\":\"student@college.edu\"}"],
    ["px_upi_seller_42", "attacker@upi"],
  ]);
  const cookies = [];
  const context = {
    exports: {},
    process: {
      env: {
        NEXT_PUBLIC_API_BASE: "https://api.example.org",
        NEXT_PUBLIC_SUPABASE_URL: "https://myproj.supabase.co",
      },
    },
    window: { location: new URL("https://market.example.com") },
    document: { set cookie(value) { cookies.push(value); } },
    localStorage: {
      get length() { return stored.size; },
      key: (i) => Array.from(stored.keys())[i] ?? null,
      removeItem: (key) => stored.delete(key),
      setItem: (key, value) => stored.set(key, value),
      getItem: (key) => stored.get(key),
    },
    URL,
  };
  const js = ts.transpileModule(source("src/lib/api.ts"), {
    compilerOptions: { module: ts.ModuleKind.CommonJS, target: ts.ScriptTarget.ES2022 },
  });
  vm.runInNewContext(js.outputText, context);
  const client = context.exports;

  // Image URL allowlist checks
  assert.equal(client.resolveImageUrl("/uploads/item_1.jpg"), "/api/uploads/item_1.jpg");
  assert.equal(client.resolveImageUrl("/chat/conversations/1/messages"), "");
  assert.equal(client.resolveImageUrl("/admin/export/users"), "");
  assert.equal(client.resolveImageUrl("https://evil-bucket.s3.amazonaws.com/pixel.jpg"), "");
  assert.equal(client.resolveImageUrl("https://other-tenant.supabase.co/storage/v1/object/public/products/a.jpg"), "");
  assert.equal(
    client.resolveImageUrl("https://myproj.supabase.co/storage/v1/object/public/products/a.jpg"),
    "https://myproj.supabase.co/storage/v1/object/public/products/a.jpg"
  );
  assert.equal(
    client.resolveImageUrl("https://lh3.googleusercontent.com/a/avatar-photo"),
    "https://lh3.googleusercontent.com/a/avatar-photo"
  );

  // removeToken scrubs sensitive shared-device localStorage keys while preserving theme preference
  client.removeToken();
  assert.deepEqual([...stored], [["px_theme", "dark"]]);
});

test("next.config.js CSP removes unsafe-inline scripts, wildcard https img-src, and X-Powered-By", async () => {
  const nextConfig = require("../next.config.js");
  assert.equal(nextConfig.poweredByHeader, false);
  const headerEntries = await nextConfig.headers();
  const csp = headerEntries[0].headers.find((h) => h.key === "Content-Security-Policy").value;
  assert.ok(!csp.includes("script-src 'self' 'unsafe-inline'"), "script-src must not allow unsafe-inline");
  assert.ok(!/img-src[^;]*\shttps:(?:\s|;|$)/.test(csp), "img-src must not allow wildcard https:");
});

test("UPI validation matches backend 64/120 caps and redirect/notification guards block control chars", () => {
  const upiMod = {};
  vm.runInNewContext(
    ts.transpileModule(source("src/lib/upi.ts"), {
      compilerOptions: { module: ts.ModuleKind.CommonJS, target: ts.ScriptTarget.ES2020 },
    }).outputText,
    { exports: upiMod, module: { exports: upiMod }, Intl }
  );
  assert.equal(upiMod.isValidUpiId("student@okhdfcbank"), true);
  assert.equal(upiMod.isValidUpiId("a".repeat(65) + "@okhdfcbank"), false);
  assert.equal(upiMod.isValidUpiId("a".repeat(64) + "@" + "b".repeat(60)), false);

  const loginSrc = source("src/app/login/page.tsx");
  assert.ok(loginSrc.includes("type") && loginSrc.includes('"recovery"'), "login page must handle Supabase recovery links");
  assert.ok(loginSrc.includes("/auth/supabase/reset-password"));
  assert.ok(loginSrc.includes("\\u0000-\\u001f"), "login redirect guard must block control chars");

  const bellSrc = source("src/components/NotificationBell.tsx");
  assert.ok(bellSrc.includes("\\u0000-\\u001f"), "notification link guard must block control chars");

  const proxySrc = source("src/proxy.ts");
  assert.ok(proxySrc.includes('searchParams.has("reset")'), "proxy.ts must allow signed-in users on ?reset=1");

  const listingSrc = source("src/app/listings/[id]/page.tsx");
  assert.ok(listingSrc.includes("other_user_id") && listingSrc.includes("convo.conversation_id"));

  const dealsSrc = source("src/app/deals/page.tsx");
  assert.ok(dealsSrc.includes("compressImage(file"), "deals condition photo upload must compress images");
});

test("Modal.tsx keeps focus inside inputs when parent re-renders with a new onClose handler", () => {
  const modalSrc = source("src/components/ui/Modal.tsx");
  assert.ok(modalSrc.includes("onCloseRef"), "Modal must store onClose in a ref");
  assert.ok(modalSrc.includes("}, [isOpen]);"), "Modal focus effect must depend only on [isOpen]");
  assert.ok(!modalSrc.includes("}, [isOpen, onClose]);"), "Modal focus effect must not re-run on onClose identity changes");
});

test("Chat keeps VoiceCallModal intact and adds private WhatsApp-style voice messages", () => {
  const chatSrc = source("src/app/chat/[id]/page.tsx");
  assert.ok(chatSrc.includes("VoiceCallModal"), "existing live voice calling must remain wired");
  assert.ok(chatSrc.includes("VoiceNotePlayer"), "voice message player must be wired");
  assert.ok(chatSrc.includes("uploadVoiceNote"), "voice upload helper must be wired");
  assert.ok(chatSrc.includes("stopRecordingTracks"), "mic tracks must always be cleaned up");

  const playerSrc = source("src/components/VoiceNotePlayer.tsx");
  assert.ok(playerSrc.includes('preload="metadata"'), "voice player must avoid eager audio downloads");
  assert.ok(playerSrc.includes('controlsList="nodownload"'));
  assert.ok(playerSrc.includes("${API_BASE}/chat/conversations/${conversationId}/voice/${voiceNote.id}"));
});

test("Lightweight AI, smart search, swap suggestions, and chat safety tips render safely without raw HTML", () => {
  const newListingSrc = source("src/app/listings/new/page.tsx");
  assert.ok(newListingSrc.includes("suggested_price_range"), "listing wizard must show fair price range");
  assert.ok(newListingSrc.includes("condition_notes"), "listing wizard must show photo condition notes");
  assert.ok(newListingSrc.includes("aiSafetyWarning"), "listing wizard must show advisory review notice");
  assert.ok(!newListingSrc.includes("dangerouslySetInnerHTML"));

  const homeSrc = source("src/app/page.tsx");
  assert.ok(homeSrc.includes("parseSearchAI"), "home search bar must wire smart filter parser");
  assert.ok(!homeSrc.includes("dangerouslySetInnerHTML"));

  const detailSrc = source("src/app/listings/[id]/page.tsx");
  assert.ok(detailSrc.includes("getSwapSuggestions"), "exchange listing page must load swap suggestions");

  const chatSrc = source("src/app/chat/[id]/page.tsx");
  assert.ok(chatSrc.includes("msg.safety_warning"), "chat page must display advisory safety tips");
  assert.ok(!chatSrc.includes("dangerouslySetInnerHTML"));

  const botSrc = source("src/components/MarketplaceChatbot.tsx");
  assert.ok(botSrc.includes("SAFE_LISTING_URL_RE"), "chatbot must validate internal listing links");
  assert.ok(botSrc.includes("askMarketplaceAssistant"), "chatbot must use authenticated /assistant/chat helper");
  assert.ok(botSrc.includes("No GPS sent to AI"), "chatbot must state privacy rule clearly");
  assert.ok(!botSrc.includes("dangerouslySetInnerHTML"), "chatbot must render plain React text only");
  assert.ok(!botSrc.includes("localStorage"), "chatbot must keep chat turns in memory only");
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

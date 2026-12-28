const assert = require("node:assert/strict");
const { readFileSync } = require("node:fs");
const { join } = require("node:path");
const { test } = require("node:test");
const vm = require("node:vm");
const ts = require("typescript");

function loadMapboxModule(env = {}, fetchImpl) {
  const src = readFileSync(join(__dirname, "..", "src/lib/mapbox.ts"), "utf8");
  const js = ts.transpileModule(src, {
    compilerOptions: { module: ts.ModuleKind.CommonJS, target: ts.ScriptTarget.ES2022 },
  });
  const context = {
    exports: {},
    process: { env },
    fetch: fetchImpl,
    URLSearchParams,
  };
  vm.runInNewContext(js.outputText, context);
  return context.exports;
}

test("mapbox token validation and tile configs work with clean OSM fallback", () => {
  const emptyMod = loadMapboxModule({});
  assert.equal(emptyMod.getMapboxAccessToken(), "");
  assert.equal(emptyMod.isMapboxPublicToken(""), false);
  const fallbackLight = emptyMod.getMapTileConfig({ dark: false });
  assert.equal(fallbackLight.provider, "osm");
  assert.match(fallbackLight.url, /tile\.openstreetmap\.org/);

  const secretMod = loadMapboxModule({ NEXT_PUBLIC_MAPBOX_ACCESS_TOKEN: "sk.secret_token_should_not_be_used" });
  assert.equal(secretMod.isMapboxSecretToken(secretMod.getMapboxAccessToken()), true);
  assert.equal(secretMod.isMapboxPublicToken(secretMod.getMapboxAccessToken()), false);
  assert.equal(secretMod.getMapTileConfig().provider, "osm");

  const token = "pk.eyJ1IjoiZGVtb3VzZXIiLCJhIjoiY2x0ZXN0MTIzNCJ9.signature";
  const quotedMod = loadMapboxModule({ NEXT_PUBLIC_MAPBOX_ACCESS_TOKEN: ` "${token}" ` });
  assert.equal(quotedMod.getMapboxAccessToken(), token);
  assert.equal(quotedMod.isMapboxPublicToken(`${token} badspace`), false);

  const mod = loadMapboxModule({ NEXT_PUBLIC_MAPBOX_ACCESS_TOKEN: `  ${token}  ` });
  assert.equal(mod.getMapboxAccessToken(), token);
  assert.equal(mod.isMapboxPublicToken(token), true);

  const streets = mod.getMapTileConfig({ dark: false, style: "streets" });
  assert.equal(streets.provider, "mapbox");
  assert.equal(streets.options.tileSize, 512);
  assert.equal(streets.options.zoomOffset, -1);
  assert.match(streets.url, /streets-v12\/tiles\/512\/\{z\}\/\{x\}\/\{y\}@2x/);

  const dark = mod.getMapTileConfig({ dark: true, style: "streets" });
  assert.match(dark.url, /dark-v11/);

  const satellite = mod.getMapTileConfig({ dark: true, style: "satellite" });
  assert.match(satellite.url, /satellite-streets-v12/);

  const forcedFallback = mod.getMapTileConfig({ forceFallback: true });
  assert.equal(forcedFallback.provider, "osm");
});

test("searchMapboxPlaces sanitizes queries, bounds coordinates, and flags auth errors", async () => {
  const calls = [];
  const token = "pk.eyJ1IjoiZGVtb3VzZXIiLCJhIjoiY2x0ZXN0MTIzNCJ9.signature";
  const mod = loadMapboxModule(
    { NEXT_PUBLIC_MAPBOX_ACCESS_TOKEN: token },
    async (url) => {
      calls.push(url);
      if (url.includes("UnauthorizedTest")) {
        return { ok: false, status: 401, json: async () => ({}) };
      }
      return {
        ok: true,
        status: 200,
        json: async () => ({
          features: [
            {
              id: "poi.1",
              text: "Central Library",
              place_name: "Central Library, Campus Road, Bengaluru",
              center: [77.5946, 12.9716],
            },
            {
              id: "poi.invalid",
              text: "OutOfBounds",
              place_name: "Invalid",
              center: [999, 12.9716],
            },
          ],
        }),
      };
    }
  );

  assert.equal((await mod.searchMapboxPlaces("a")).length, 0);
  const results = await mod.searchMapboxPlaces("Central;Library", {
    proximity: { lat: 12.9716, lng: 77.5946 },
  });

  assert.equal(calls.length, 1);
  assert.match(calls[0], /api\.mapbox\.com\/geocoding\/v5\/mapbox\.places\/Central%20Library\.json/);
  assert.match(calls[0], /proximity=77\.5946%2C12\.9716/);
  assert.deepEqual(JSON.parse(JSON.stringify(results)), [
    {
      id: "poi.1",
      name: "Central Library",
      fullName: "Central Library, Campus Road, Bengaluru",
      lng: 77.5946,
      lat: 12.9716,
    },
  ]);

  await assert.rejects(mod.searchMapboxPlaces("UnauthorizedTest"), /Mapbox rejected token \(401\)/);
});

test("next.config.js CSP permits required Mapbox endpoints without telemetry host", async () => {
  const nextConfig = require("../next.config.js");
  const headerEntries = await nextConfig.headers();
  const cspHeader = headerEntries[0].headers.find((h) => h.key === "Content-Security-Policy");
  assert.ok(cspHeader, "Expected Content-Security-Policy header");
  assert.match(cspHeader.value, /https:\/\/api\.mapbox\.com/);
  assert.match(cspHeader.value, /https:\/\/\*\.tiles\.mapbox\.com/);
  assert.equal(cspHeader.value.includes("events.mapbox.com"), false);
});

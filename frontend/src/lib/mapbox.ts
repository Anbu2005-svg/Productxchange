export type MapStyleMode = "streets" | "satellite";

export interface MapTileConfig {
  provider: "mapbox" | "carto";
  url: string;
  options: {
    attribution: string;
    maxZoom: number;
    minZoom?: number;
    tileSize?: number;
    zoomOffset?: number;
  };
}

export interface MapboxPlaceResult {
  id: string;
  name: string;
  fullName: string;
  lng: number;
  lat: number;
}

export class MapboxTokenError extends Error {
  status: number;
  constructor(status: number) {
    super(`Mapbox rejected token (${status})`);
    this.status = status;
  }
}

/**
 * Reads the Next.js public Mapbox access token with static property access
 * so Next.js/Turbopack reliably inlines it into client bundles.
 */
export function getMapboxAccessToken(): string {
  const primary = process.env.NEXT_PUBLIC_MAPBOX_ACCESS_TOKEN || "";
  const alias = process.env.NEXT_PUBLIC_MAPBOX_TOKEN || "";
  const raw = (primary || alias).trim();
  // Strip matching surrounding quotes if entered via a dashboard env UI
  if (
    raw.length >= 2 &&
    ((raw.startsWith('"') && raw.endsWith('"')) || (raw.startsWith("'") && raw.endsWith("'")))
  ) {
    return raw.slice(1, -1).trim();
  }
  return raw;
}

/** Returns true when the token looks like a public Mapbox token (`pk.*`). */
export function isMapboxPublicToken(token: string): boolean {
  const cleaned = token.trim();
  return cleaned.startsWith("pk.") && cleaned.length >= 20 && !/\s/.test(cleaned);
}

/** Returns true when someone accidentally configured a secret Mapbox token (`sk.*`). */
export function isMapboxSecretToken(token: string): boolean {
  return token.trim().startsWith("sk.");
}

/**
 * Builds the Leaflet tile URL and options for Mapbox Styles Static Tiles (512px @2x)
 * with an automatic OpenStreetMap/CARTO fallback when no valid token is configured
 * or when fallback mode is active.
 */
export function getMapTileConfig({
  dark = false,
  style = "streets",
  token = getMapboxAccessToken(),
  forceFallback = false,
}: {
  dark?: boolean;
  style?: MapStyleMode;
  token?: string;
  forceFallback?: boolean;
} = {}): MapTileConfig {
  if (!forceFallback && isMapboxPublicToken(token)) {
    const styleId =
      style === "satellite"
        ? "satellite-streets-v12"
        : dark
        ? "dark-v11"
        : "streets-v12";

    return {
      provider: "mapbox",
      url: `https://api.mapbox.com/styles/v1/mapbox/${styleId}/tiles/512/{z}/{x}/{y}@2x?access_token=${encodeURIComponent(token.trim())}`,
      options: {
        attribution:
          '&copy; <a href="https://www.mapbox.com/about/maps/" target="_blank" rel="noopener noreferrer">Mapbox</a> &copy; <a href="https://www.openstreetmap.org/copyright" target="_blank" rel="noopener noreferrer">OpenStreetMap</a>',
        tileSize: 512,
        zoomOffset: -1,
        minZoom: 0,
        maxZoom: 20,
      },
    };
  }

  const cartoVariant = dark ? "dark_all" : "voyager";
  return {
    provider: "carto",
    url: `https://{s}.basemaps.cartocdn.com/rastertiles/${cartoVariant}/{z}/{x}/{y}{r}.png`,
    options: {
      attribution:
        '&copy; <a href="https://carto.com/" target="_blank" rel="noopener noreferrer">CARTO</a> &copy; <a href="https://www.openstreetmap.org/copyright" target="_blank" rel="noopener noreferrer">OpenStreetMap</a>',
      maxZoom: 19,
    },
  };
}

function isValidLatLng(lat: unknown, lng: unknown): lat is number {
  return (
    typeof lat === "number" &&
    typeof lng === "number" &&
    Number.isFinite(lat) &&
    Number.isFinite(lng) &&
    lat >= -90 &&
    lat <= 90 &&
    lng >= -180 &&
    lng <= 180
  );
}

/**
 * Forward-geocodes a campus, neighborhood, or landmark query via Mapbox Geocoding v5.
 */
export async function searchMapboxPlaces(
  query: string,
  opts?: {
    proximity?: { lat: number; lng: number } | null;
    limit?: number;
    signal?: AbortSignal;
    token?: string;
  }
): Promise<MapboxPlaceResult[]> {
  const token = (opts?.token ?? getMapboxAccessToken()).trim();
  if (!isMapboxPublicToken(token)) return [];

  // Mapbox Geocoding v5 rejects semicolons and queries over 256 characters.
  const sanitized = query.replace(/;/g, " ").trim().slice(0, 256);
  if (sanitized.length < 2) return [];

  const params = new URLSearchParams({
    access_token: token,
    autocomplete: "true",
    limit: String(Math.min(Math.max(opts?.limit ?? 5, 1), 10)),
    types: "poi,neighborhood,locality,place,address",
  });

  if (opts?.proximity && isValidLatLng(opts.proximity.lat, opts.proximity.lng)) {
    params.set("proximity", `${opts.proximity.lng},${opts.proximity.lat}`);
  }

  const url = `https://api.mapbox.com/geocoding/v5/mapbox.places/${encodeURIComponent(sanitized)}.json?${params.toString()}`;
  const res = await fetch(url, { signal: opts?.signal });
  if (res.status === 401 || res.status === 403) {
    throw new MapboxTokenError(res.status);
  }
  if (!res.ok) {
    throw new Error(`Mapbox geocoding failed (${res.status})`);
  }

  const data = (await res.json()) as {
    features?: Array<{
      id?: string;
      text?: string;
      place_name?: string;
      center?: [number, number];
    }>;
  };

  if (!Array.isArray(data.features)) return [];

  return data.features
    .filter(
      (f): f is { id: string; text?: string; place_name?: string; center: [number, number] } =>
        Boolean(f.id && Array.isArray(f.center) && f.center.length >= 2 && isValidLatLng(f.center[1], f.center[0]))
    )
    .map((f) => ({
      id: f.id,
      name: f.text || f.place_name || "Location",
      fullName: f.place_name || f.text || "Location",
      lng: f.center[0],
      lat: f.center[1],
    }));
}

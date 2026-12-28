"use client";

import { useEffect, useRef, useState } from "react";
import Link from "next/link";
import { Product, resolveImageUrl } from "@/lib/api";
import {
  getMapboxAccessToken,
  getMapTileConfig,
  isMapboxPublicToken,
  isMapboxSecretToken,
  MapboxPlaceResult,
  MapboxTokenError,
  MapStyleMode,
  searchMapboxPlaces,
} from "@/lib/mapbox";
import "leaflet/dist/leaflet.css";

interface CampusMapProps {
  products: Product[];
  userCoords: { lat: number; lng: number } | null;
  radiusKm?: number;
  selectedProductId?: number | null;
  onSelectProduct?: (product: Product) => void;
  height?: string;
}

function escapeHtml(raw: string): string {
  return String(raw)
    .replace(/&/g, "&amp;")
    .replace(/</g, "&lt;")
    .replace(/>/g, "&gt;")
    .replace(/"/g, "&quot;")
    .replace(/'/g, "&#39;");
}

function isValidCoord(value: unknown): value is number {
  return typeof value === "number" && Number.isFinite(value);
}

export default function CampusMap({
  products,
  userCoords,
  radiusKm = 15,
  selectedProductId,
  onSelectProduct,
  height = "520px",
}: CampusMapProps) {
  const mapContainerRef = useRef<HTMLDivElement>(null);
  const searchWrapperRef = useRef<HTMLDivElement>(null);
  const leafletRef = useRef<any>(null);
  const mapInstanceRef = useRef<any>(null);
  const tileLayerRef = useRef<any>(null);
  const markersLayerRef = useRef<any>(null);
  const circleLayerRef = useRef<any>(null);
  const tileErrorCountRef = useRef(0);
  const hasCenteredOnUserRef = useRef(false);
  const suppressNextSearchRef = useRef(false);

  const [activeProduct, setActiveProduct] = useState<Product | null>(null);
  const [mapReady, setMapReady] = useState(false);
  const [isDark, setIsDark] = useState(false);
  const [mapStyle, setMapStyle] = useState<MapStyleMode>("streets");
  const [tileFallback, setTileFallback] = useState(false);

  const [placeQuery, setPlaceQuery] = useState("");
  const [placeResults, setPlaceResults] = useState<MapboxPlaceResult[]>([]);
  const [searchingPlace, setSearchingPlace] = useState(false);

  const mapboxToken = getMapboxAccessToken();
  const hasPublicToken = isMapboxPublicToken(mapboxToken);
  const hasSecretTokenWarning = isMapboxSecretToken(mapboxToken);
  const mapboxActive = hasPublicToken && !tileFallback;

  const defaultCenter = userCoords || { lat: 12.9716, lng: 77.5946 };

  // Keep map theme synchronized with the app's light/dark class on <html>
  useEffect(() => {
    if (typeof document === "undefined") return;
    const root = document.documentElement;
    const syncTheme = () => setIsDark(root.classList.contains("dark"));
    syncTheme();

    const observer = new MutationObserver(syncTheme);
    observer.observe(root, { attributes: true, attributeFilter: ["class"] });
    return () => observer.disconnect();
  }, []);

  // Dismiss geocoding suggestions on outside click
  useEffect(() => {
    if (placeResults.length === 0) return;
    const handleOutside = (e: MouseEvent) => {
      if (searchWrapperRef.current && !searchWrapperRef.current.contains(e.target as Node)) {
        setPlaceResults([]);
      }
    };
    document.addEventListener("mousedown", handleOutside);
    return () => document.removeEventListener("mousedown", handleOutside);
  }, [placeResults.length]);

  // Clear popover if the active product is filtered out of view
  useEffect(() => {
    if (activeProduct && !products.some((p) => p.id === activeProduct.id)) {
      setActiveProduct(null);
    }
  }, [products, activeProduct]);

  // Initialize Leaflet map once and tear down cleanly on unmount
  useEffect(() => {
    if (!mapContainerRef.current || typeof window === "undefined") return;
    let cancelled = false;

    import("leaflet").then((leafletModule) => {
      if (cancelled || !mapContainerRef.current) return;
      const L = leafletModule.default || leafletModule;
      leafletRef.current = L;

      if (!mapInstanceRef.current) {
        const map = L.map(mapContainerRef.current, {
          center: [defaultCenter.lat, defaultCenter.lng],
          zoom: 13,
          zoomControl: false,
        });

        markersLayerRef.current = L.layerGroup().addTo(map);
        mapInstanceRef.current = map;
        hasCenteredOnUserRef.current = Boolean(userCoords);
        setMapReady(true);
      }
    });

    return () => {
      cancelled = true;
      if (mapInstanceRef.current) {
        mapInstanceRef.current.remove();
        mapInstanceRef.current = null;
        tileLayerRef.current = null;
        markersLayerRef.current = null;
        circleLayerRef.current = null;
        hasCenteredOnUserRef.current = false;
        setMapReady(false);
      }
    };
  }, []);

  // Attach/swap the active tile layer (Mapbox Streets/Dark/Satellite with CARTO fallback)
  useEffect(() => {
    const L = leafletRef.current;
    const map = mapInstanceRef.current;
    if (!mapReady || !L || !map) return;

    if (tileLayerRef.current) {
      map.removeLayer(tileLayerRef.current);
      tileLayerRef.current = null;
    }

    tileErrorCountRef.current = 0;
    const tileConfig = getMapTileConfig({
      dark: isDark,
      style: mapStyle,
      token: mapboxToken,
      forceFallback: tileFallback,
    });

    const layer = L.tileLayer(tileConfig.url, tileConfig.options);
    if (tileConfig.provider === "mapbox") {
      layer.on("tileload", () => {
        tileErrorCountRef.current = 0;
      });
      layer.on("tileerror", () => {
        tileErrorCountRef.current += 1;
        if (tileErrorCountRef.current >= 3) {
          setTileFallback(true);
        }
      });
    }

    layer.addTo(map);
    tileLayerRef.current = layer;
  }, [mapReady, isDark, mapStyle, mapboxToken, tileFallback]);

  // Center once when real geolocation arrives after mount, and update markers/circles
  useEffect(() => {
    const L = leafletRef.current;
    const map = mapInstanceRef.current;
    if (!mapReady || !L || !map) return;

    if (userCoords && !hasCenteredOnUserRef.current) {
      hasCenteredOnUserRef.current = true;
      map.setView([userCoords.lat, userCoords.lng], 13);
    }

    if (circleLayerRef.current) {
      circleLayerRef.current.remove();
      circleLayerRef.current = null;
    }

    if (userCoords && isValidCoord(userCoords.lat) && isValidCoord(userCoords.lng)) {
      const userGroup = L.layerGroup();
      const userIcon = L.divIcon({
        className: "user-loc-marker",
        html: `<div style="position:relative; width:22px; height:22px;">
          <div style="position:absolute; inset:0; border-radius:50%; background:rgba(42, 122, 90, 0.25);" class="animate-ping"></div>
          <div style="position:absolute; top:4px; left:4px; width:14px; height:14px; border-radius:50%; background:#2A7A5A; border:2.5px solid #ffffff; box-shadow:0 2px 6px rgba(0,0,0,0.3);"></div>
        </div>`,
        iconSize: [22, 22],
        iconAnchor: [11, 11],
      });

      L.marker([userCoords.lat, userCoords.lng], { icon: userIcon })
        .bindTooltip("Current location", { direction: "top", offset: [0, -10] })
        .addTo(userGroup);

      if (radiusKm) {
        L.circle([userCoords.lat, userCoords.lng], {
          radius: radiusKm * 1000,
          color: "#2A7A5A",
          weight: 1.5,
          dashArray: "6, 8",
          fillColor: "#2A7A5A",
          fillOpacity: 0.04,
        }).addTo(userGroup);
      }

      userGroup.addTo(map);
      circleLayerRef.current = userGroup;
    }

    if (markersLayerRef.current) {
      markersLayerRef.current.clearLayers();

      products.forEach((product) => {
        if (!isValidCoord(product.latitude) || !isValidCoord(product.longitude)) return;

        const isSelected = selectedProductId === product.id;
        const rawPriceDisplay =
          product.transaction_type === "DONATE"
            ? "FREE"
            : product.price != null
            ? `₹${product.price}`
            : product.transaction_type;
        const priceDisplay = escapeHtml(rawPriceDisplay);

        const markerHtml = `
          <div style="
            background:${isSelected ? "#1B4332" : "#2A7A5A"};
            color:white;
            padding:3px 8px;
            border-radius:14px;
            font-size:11px;
            font-weight:700;
            box-shadow:0 3px 8px rgba(0,0,0,0.25);
            white-space:nowrap;
            border:2px solid white;
            cursor:pointer;
            display:inline-flex;
            align-items:center;
            gap:4px;
            transition:transform 0.15s ease;
          ">
            <span>${priceDisplay}</span>
          </div>
        `;

        const customIcon = L.divIcon({
          className: "product-map-pin",
          html: markerHtml,
          iconSize: [60, 24],
          iconAnchor: [30, 12],
        });

        const marker = L.marker([product.latitude, product.longitude], {
          icon: customIcon,
        });

        L.circle([product.latitude, product.longitude], {
          radius: 200,
          color: "#E28743",
          weight: 1,
          fillColor: "#E28743",
          fillOpacity: 0.06,
        }).addTo(markersLayerRef.current);

        marker.on("click", () => {
          setActiveProduct(product);
          if (onSelectProduct) onSelectProduct(product);
        });

        marker.addTo(markersLayerRef.current);
      });
    }
  }, [mapReady, products, userCoords, radiusKm, selectedProductId, onSelectProduct]);

  // Debounced Mapbox Geocoding lookup for quick campus/area jump
  useEffect(() => {
    if (suppressNextSearchRef.current) {
      suppressNextSearchRef.current = false;
      return;
    }

    if (!mapboxActive || placeQuery.trim().length < 2) {
      setPlaceResults([]);
      setSearchingPlace(false);
      return;
    }

    const controller = new AbortController();
    const timer = setTimeout(async () => {
      setSearchingPlace(true);
      try {
        const results = await searchMapboxPlaces(placeQuery, {
          proximity: userCoords,
          limit: 5,
          signal: controller.signal,
          token: mapboxToken,
        });
        setPlaceResults(results);
      } catch (err) {
        if (!controller.signal.aborted) {
          setPlaceResults([]);
          if (err instanceof MapboxTokenError) {
            setTileFallback(true);
          }
        }
      } finally {
        if (!controller.signal.aborted) {
          setSearchingPlace(false);
        }
      }
    }, 300);

    return () => {
      clearTimeout(timer);
      controller.abort();
    };
  }, [placeQuery, mapboxActive, mapboxToken, userCoords]);

  function handleRecenter() {
    if (mapInstanceRef.current && defaultCenter) {
      mapInstanceRef.current.flyTo([defaultCenter.lat, defaultCenter.lng], 13);
    }
  }

  function handleSelectPlace(place: MapboxPlaceResult) {
    if (mapInstanceRef.current) {
      mapInstanceRef.current.flyTo([place.lat, place.lng], 15);
    }
    suppressNextSearchRef.current = true;
    setPlaceQuery(place.name);
    setPlaceResults([]);
  }

  return (
    <div className={`relative rounded-lg overflow-hidden border border-border bg-surface-muted ${isDark && !mapboxActive ? "px-osm-dark" : ""}`}>
      {/* Map Element */}
      <div ref={mapContainerRef} style={{ height, width: "100%", zIndex: 1 }} />

      {/* Top-Left Legend + Optional Mapbox Campus/Area Search */}
      <div className="absolute top-3 left-3 z-10 flex flex-col gap-2 max-w-[calc(100%-8.5rem)]">
        <div className="bg-surface px-3 py-1.5 rounded-md text-xs font-medium text-text-secondary border border-border shadow-xs flex items-center gap-3 w-fit">
          <span className="flex items-center gap-1.5">
            <span className="w-2 h-2 rounded-full bg-primary inline-block" /> Listings
          </span>
          <span className="flex items-center gap-1.5">
            <span className="w-2 h-2 rounded-full bg-warning inline-block" /> ~200m Privacy zone
          </span>
        </div>

        {mapboxActive && (
          <div ref={searchWrapperRef} className="relative w-56 sm:w-64">
            <input
              type="search"
              value={placeQuery}
              onChange={(e) => setPlaceQuery(e.target.value)}
              onKeyDown={(e) => {
                if (e.key === "Escape") {
                  setPlaceResults([]);
                }
              }}
              placeholder="Jump to campus or area..."
              aria-label="Search campus or area on map"
              className="w-full bg-surface text-text placeholder:text-text-tertiary text-xs px-3 py-1.5 rounded-md border border-border shadow-xs focus:outline-none focus:border-primary"
            />
            {(searchingPlace || placeResults.length > 0) && (
              <div className="mt-1 bg-surface border border-border rounded-md shadow-md overflow-hidden">
                {searchingPlace && placeResults.length === 0 ? (
                  <div className="px-3 py-2 text-[11px] text-text-tertiary">Searching Mapbox…</div>
                ) : (
                  placeResults.map((place) => (
                    <button
                      key={place.id}
                      type="button"
                      onClick={() => handleSelectPlace(place)}
                      className="w-full text-left px-3 py-2 text-xs hover:bg-surface-muted border-b last:border-b-0 border-border transition-colors"
                    >
                      <div className="font-medium text-text truncate">{place.name}</div>
                      <div className="text-[11px] text-text-tertiary truncate">{place.fullName}</div>
                    </button>
                  ))
                )}
              </div>
            )}
          </div>
        )}
      </div>

      {/* Top-Right Controls */}
      <div className="absolute top-3 right-3 z-10 flex flex-col items-end gap-1.5">
        <div className="flex items-center gap-1.5">
          {mapboxActive && (
            <button
              type="button"
              onClick={() => setMapStyle((s) => (s === "streets" ? "satellite" : "streets"))}
              className="bg-surface px-2.5 py-1.5 rounded-md text-xs font-medium text-text border border-border shadow-xs hover:border-border-strong transition-colors"
              title="Toggle Streets and Satellite view"
            >
              {mapStyle === "satellite" ? "Streets" : "Satellite"}
            </button>
          )}
          <button
            type="button"
            onClick={handleRecenter}
            className="bg-surface px-3 py-1.5 rounded-md text-xs font-medium text-text border border-border shadow-xs hover:border-border-strong transition-colors flex items-center gap-1.5"
            title="Recenter map to campus"
          >
            <span>Recenter</span>
          </button>
        </div>

        <div className="flex flex-col bg-surface border border-border rounded-md shadow-xs overflow-hidden">
          <button
            type="button"
            onClick={() => mapInstanceRef.current?.zoomIn()}
            className="w-8 h-7 text-sm font-semibold text-text hover:bg-surface-muted border-b border-border transition-colors"
            aria-label="Zoom in"
            title="Zoom in"
          >
            +
          </button>
          <button
            type="button"
            onClick={() => mapInstanceRef.current?.zoomOut()}
            className="w-8 h-7 text-sm font-semibold text-text hover:bg-surface-muted transition-colors"
            aria-label="Zoom out"
            title="Zoom out"
          >
            −
          </button>
        </div>
      </div>

      {/* Non-intrusive token/fallback notice */}
      {(hasSecretTokenWarning || tileFallback) && !activeProduct && (
        <div className="absolute bottom-3 left-3 z-10 bg-surface/95 px-2.5 py-1 rounded-md text-[11px] text-warning border border-border shadow-xs max-w-xs">
          {hasSecretTokenWarning
            ? "Secret Mapbox key (sk.*) detected — paste a public pk.* token in frontend/.env.local. Using OpenStreetMap fallback."
            : "Mapbox tiles unavailable — using OpenStreetMap fallback."}
        </div>
      )}

      {/* Active Product Popover Card */}
      {activeProduct && (
        <div className="absolute bottom-3 left-3 right-3 sm:bottom-4 sm:left-4 sm:right-4 md:left-auto md:right-4 md:w-80 z-20 bg-surface rounded-lg p-3.5 shadow-md border border-border">
          <div className="flex items-start justify-between gap-2 mb-2">
            <div className="flex-1 min-w-0">
              <span className="text-[10px] font-semibold uppercase tracking-wider text-primary bg-primary-subtle px-1.5 py-0.5 rounded inline-block mb-1">
                {activeProduct.category}
              </span>
              <h4 className="text-xs font-semibold text-text truncate">{activeProduct.title}</h4>
            </div>
            <button
              type="button"
              onClick={() => setActiveProduct(null)}
              className="text-text-tertiary hover:text-text text-xs p-1 rounded"
              aria-label="Close"
            >
              ✕
            </button>
          </div>

          <div className="flex items-center gap-3 mb-3">
            {activeProduct.image_urls?.[0] ? (
              <img
                src={resolveImageUrl(activeProduct.image_urls[0])}
                alt={activeProduct.title}
                className="w-14 h-14 rounded-md object-cover border border-border shrink-0"
              />
            ) : (
              <div className="w-14 h-14 rounded-md bg-surface-muted border border-border flex items-center justify-center text-text-tertiary text-xs shrink-0 font-medium">
                No photo
              </div>
            )}
            <div className="text-xs space-y-0.5 min-w-0">
              <div className="font-semibold text-text text-sm font-mono tabular-nums">
                {activeProduct.transaction_type === "DONATE"
                  ? "Free"
                  : activeProduct.price != null
                  ? `₹${new Intl.NumberFormat("en-IN").format(activeProduct.price)}`
                  : activeProduct.transaction_type}
              </div>
              <div className="text-text-secondary text-xs truncate">
                {activeProduct.condition || "Used"} • {activeProduct.pickup_area || "Campus hub"}
              </div>
              {activeProduct.distance_m != null && (
                <div className="text-xs text-text-tertiary font-mono tabular-nums">
                  ~{(activeProduct.distance_m / 1000).toFixed(1)} km away
                </div>
              )}
            </div>
          </div>

          <Link
            href={`/listings/${activeProduct.id}`}
            className="block text-center w-full bg-primary text-on-primary text-xs font-medium py-2 rounded-md hover:bg-primary-hover transition-colors"
          >
            View listing
          </Link>
        </div>
      )}
    </div>
  );
}

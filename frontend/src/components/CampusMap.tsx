"use client";

import { useEffect, useRef, useState } from "react";
import Link from "next/link";
import { Product, resolveImageUrl } from "@/lib/api";
import "leaflet/dist/leaflet.css";

interface CampusMapProps {
  products: Product[];
  userCoords: { lat: number; lng: number } | null;
  radiusKm?: number;
  selectedProductId?: number | null;
  onSelectProduct?: (product: Product) => void;
  height?: string;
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
  const mapInstanceRef = useRef<any>(null);
  const markersLayerRef = useRef<any>(null);
  const circleLayerRef = useRef<any>(null);
  const [activeProduct, setActiveProduct] = useState<Product | null>(null);

  const defaultCenter = userCoords || { lat: 12.9716, lng: 77.5946 }; // Default Bangalore campus center

  useEffect(() => {
    if (!mapContainerRef.current || typeof window === "undefined") return;

    // Dynamically import Leaflet to prevent Next.js SSR errors
    let L: any;
    let map: any;

    import("leaflet").then((leafletModule) => {
      L = leafletModule.default || leafletModule;

      // Fix Leaflet's default icon path issue with Webpack/Next.js
      delete (L.Icon.Default.prototype as any)._getIconUrl;
      L.Icon.Default.mergeOptions({
        iconRetinaUrl: "https://unpkg.com/leaflet@1.9.4/dist/images/marker-icon-2x.png",
        iconUrl: "https://unpkg.com/leaflet@1.9.4/dist/images/marker-icon.png",
        shadowUrl: "https://unpkg.com/leaflet@1.9.4/dist/images/marker-shadow.png",
      });

      if (!mapInstanceRef.current && mapContainerRef.current) {
        map = L.map(mapContainerRef.current, {
          center: [defaultCenter.lat, defaultCenter.lng],
          zoom: 13,
          zoomControl: true,
        });

        // OpenStreetMap clean carto tiles
        L.tileLayer("https://{s}.basemaps.cartocdn.com/rastertiles/voyager/{z}/{x}/{y}{r}.png", {
          attribution: '&copy; <a href="https://carto.com/">CARTO</a> & OpenStreetMap',
          maxZoom: 19,
        }).addTo(map);

        const markersLayer = L.layerGroup().addTo(map);
        markersLayerRef.current = markersLayer;
        mapInstanceRef.current = map;
      } else {
        map = mapInstanceRef.current;
      }

      // Draw user position marker and search radius circle
      if (circleLayerRef.current) {
        circleLayerRef.current.remove();
      }

      if (userCoords && map) {
        const userGroup = L.layerGroup();

        // User location pulsing blue dot
        const userIcon = L.divIcon({
          className: "user-loc-marker",
          html: `<div style="position:relative; width:22px; height:22px;">
            <div style="position:absolute; width:22px; height:22px; border-radius:50%; background:rgba(42, 122, 90, 0.25); animation:ping 1.8s infinite;"></div>
            <div style="position:absolute; top:4px; left:4px; width:14px; height:14px; border-radius:50%; background:#2A7A5A; border:2.5px solid #ffffff; box-shadow:0 2px 6px rgba(0,0,0,0.3);"></div>
          </div>`,
          iconSize: [22, 22],
          iconAnchor: [11, 11],
        });

        L.marker([userCoords.lat, userCoords.lng], { icon: userIcon })
          .bindTooltip("Current location", { direction: "top", offset: [0, -10] })
          .addTo(userGroup);

        // Subtle radius zone circle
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

      // Populate product markers
      if (markersLayerRef.current && map) {
        markersLayerRef.current.clearLayers();

        products.forEach((product) => {
          if (!product.latitude || !product.longitude) return;

          const isSelected = selectedProductId === product.id;
          const rawPriceDisplay =
            product.transaction_type === "DONATE"
              ? "FREE"
              : product.price != null
              ? `₹${product.price}`
              : product.transaction_type;
          const priceDisplay = String(rawPriceDisplay)
            .replace(/&/g, "&amp;")
            .replace(/</g, "&lt;")
            .replace(/>/g, "&gt;")
            .replace(/"/g, "&quot;")
            .replace(/'/g, "&#39;");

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

          // Also add a subtle 250m privacy zone ring around each product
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
    });

    return () => {
      // Map cleanup if container is unmounted
    };
  }, [products, userCoords, radiusKm, selectedProductId]);

  function handleRecenter() {
    if (mapInstanceRef.current && defaultCenter) {
      mapInstanceRef.current.flyTo([defaultCenter.lat, defaultCenter.lng], 13);
    }
  }

  return (
    <div className="relative rounded-lg overflow-hidden border border-border bg-surface-muted">
      {/* Map Element */}
      <div ref={mapContainerRef} style={{ height, width: "100%", zIndex: 1 }} />

      {/* Map Overlay Controls */}
      <div className="absolute top-3 right-3 z-10 flex flex-col gap-2">
        <button
          onClick={handleRecenter}
          className="bg-surface px-3 py-1.5 rounded-md text-xs font-medium text-text border border-border shadow-xs hover:border-border-strong transition-colors flex items-center gap-1.5"
          title="Recenter map to campus"
        >
          <span>Recenter</span>
        </button>
      </div>

      {/* Legend Badge */}
      <div className="absolute top-3 left-3 z-10 bg-surface px-3 py-1.5 rounded-md text-xs font-medium text-text-secondary border border-border shadow-xs flex items-center gap-3">
        <span className="flex items-center gap-1.5">
          <span className="w-2 h-2 rounded-full bg-primary inline-block" /> Listings
        </span>
        <span className="flex items-center gap-1.5">
          <span className="w-2 h-2 rounded-full bg-warning inline-block" /> ~200m Privacy zone
        </span>
      </div>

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

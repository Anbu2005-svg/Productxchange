export const API_BASE = "/api";
const PUBLIC_API_BASE = process.env.NEXT_PUBLIC_API_BASE || "http://localhost:8000";

const TOKEN_KEY = "px_session";
const TOKEN_EXPIRY_DAYS = 7;

function setCookie(name: string, value: string, days: number) {
  const expires = new Date(Date.now() + days * 864e5).toUTCString();
  const isSecure = typeof window !== "undefined" && window.location.protocol === "https:";
  document.cookie = `${name}=${encodeURIComponent(value)}; expires=${expires}; path=/; SameSite=Strict${isSecure ? "; Secure" : ""}`;
}

function getCookie(name: string): string | null {
  const match = document.cookie.match(new RegExp("(?:^|; )" + name + "=([^;]*)"));
  return match ? decodeURIComponent(match[1]) : null;
}

function deleteCookie(name: string) {
  const isSecure = typeof window !== "undefined" && window.location.protocol === "https:";
  const secureFlag = isSecure ? "; Secure" : "";
  document.cookie = `${name}=; Max-Age=0; expires=Thu, 01 Jan 1970 00:00:00 GMT; path=/; SameSite=Strict${secureFlag}`;
  document.cookie = `${name}=; Max-Age=0; expires=Thu, 01 Jan 1970 00:00:00 GMT; path=/${secureFlag}`;
}

export function getToken(): string | null {
  if (typeof window === "undefined") return null;
  return getCookie(TOKEN_KEY);
}

export function clearLegacyTokens() {
  if (typeof window === "undefined") return;
  deleteCookie("px_token");
  try {
    localStorage.removeItem(TOKEN_KEY);
    localStorage.removeItem("px_auth_token");
  } catch {}
}

export function clearUserLocalStorage() {
  if (typeof window === "undefined") return;
  try {
    localStorage.removeItem("px_new_listing_draft_v2");
    localStorage.removeItem("px_pending_signup");
    if (typeof localStorage.length === "number" && typeof localStorage.key === "function") {
      const keysToRemove: string[] = [];
      for (let i = 0; i < localStorage.length; i++) {
        const k = localStorage.key(i);
        if (k && k.startsWith("px_upi_seller_")) {
          keysToRemove.push(k);
        }
      }
      for (const k of keysToRemove) {
        localStorage.removeItem(k);
      }
    }
  } catch {}
}

export function setToken() {
  if (typeof window === "undefined") return;
  invalidateClientCaches();
  clearLegacyTokens();
  // A routing hint only. Authentication uses the API's HttpOnly cookie.
  setCookie(TOKEN_KEY, "1", TOKEN_EXPIRY_DAYS);
}

export async function getWebSocketUrl(path: string): Promise<string> {
  const wsProto = PUBLIC_API_BASE.startsWith("https") ? "wss" : "ws";
  const wsHost = PUBLIC_API_BASE.replace(/^https?:\/\//, "").replace(/\/+$/, "");
  const cleanPath = path.startsWith("/") ? path : `/${path}`;
  try {
    const res = await api("/auth/ws-ticket", { method: "POST" });
    if (res?.ticket) {
      return `${wsProto}://${wsHost}${cleanPath}?ticket=${encodeURIComponent(res.ticket)}`;
    }
  } catch {}
  // Fallback to cookie-authenticated WebSocket upgrade (no JWT in URL query string)
  return `${wsProto}://${wsHost}${cleanPath}`;
}

export function removeToken() {
  if (typeof window === "undefined") return;
  invalidateClientCaches();
  deleteCookie(TOKEN_KEY);
  clearLegacyTokens();
  clearUserLocalStorage();
}

export async function logout() {
  let pushEndpoint: string | undefined;
  if (typeof navigator !== "undefined" && "serviceWorker" in navigator) {
    try {
      const reg = await Promise.race([
        navigator.serviceWorker.getRegistration(),
        new Promise<undefined>((resolve) => setTimeout(() => resolve(undefined), 1000)),
      ]);
      const sub = await reg?.pushManager?.getSubscription();
      if (sub) {
        pushEndpoint = sub.endpoint;
        await sub.unsubscribe().catch(() => {});
      }
    } catch {}
  }

  const headers: Record<string, string> = { "X-Requested-With": "XMLHttpRequest" };
  const init: RequestInit = {
    method: "POST",
    headers,
    credentials: "include",
    keepalive: true,
  };
  if (pushEndpoint) {
    headers["Content-Type"] = "application/json";
    init.body = JSON.stringify({ push_endpoint: pushEndpoint });
  }

  const response = await fetch(`${API_BASE}/auth/logout`, init);
  if (!response.ok) throw new Error("Sign-out could not be confirmed");
  removeToken();
}

const SAFE_UPLOAD_PATH_RE = /^\/uploads\/[a-zA-Z0-9_-]+\.(jpg|jpeg|png|webp)$/i;

export function resolveImageUrl(url?: string | null): string {
  if (!url) return "";
  const trimmed = url.trim();
  if (!trimmed || /[\r\n\x00\\]/.test(trimmed)) return "";
  if (trimmed.startsWith("blob:")) return trimmed;
  // Strictly allow only safe /uploads/<filename> paths (never arbitrary /api/... routes)
  if (SAFE_UPLOAD_PATH_RE.test(trimmed)) {
    return `${API_BASE}${trimmed}`;
  }
  if (trimmed.startsWith("https://") || trimmed.startsWith("http://")) {
    try {
      const parsed = new URL(trimmed);
      if (parsed.username || parsed.password) return "";
      const host = parsed.hostname.toLowerCase();
      const apiHost = new URL(PUBLIC_API_BASE).hostname.toLowerCase();
      const configuredSupabaseUrl = process.env.NEXT_PUBLIC_SUPABASE_URL || "";
      const configuredSupabaseHost = configuredSupabaseUrl
        ? new URL(configuredSupabaseUrl).hostname.toLowerCase()
        : "";

      if (host === apiHost && SAFE_UPLOAD_PATH_RE.test(parsed.pathname)) {
        return trimmed;
      }
      if (parsed.protocol !== "https:") return "";
      if (configuredSupabaseHost) {
        if (host === configuredSupabaseHost && parsed.pathname.startsWith("/storage/v1/object/public/")) {
          return trimmed;
        }
      } else if (
        host.endsWith(".supabase.co") &&
        parsed.pathname.startsWith("/storage/v1/object/public/")
      ) {
        return trimmed;
      }
      const allowedExternalHosts = [
        "images.unsplash.com",
        "lh3.googleusercontent.com",
        "lh4.googleusercontent.com",
        "lh5.googleusercontent.com",
        "lh6.googleusercontent.com",
        "avatars.githubusercontent.com",
      ];
      if (allowedExternalHosts.includes(host)) {
        return trimmed;
      }
    } catch {}
    return ""; // Block unknown external or cross-tenant URLs
  }
  return ""; // Block data:, javascript:, and arbitrary relative paths
}

function escapeXml(unsafe: string): string {
  return unsafe
    .replace(/&/g, "&amp;")
    .replace(/</g, "&lt;")
    .replace(/>/g, "&gt;")
    .replace(/"/g, "&quot;")
    .replace(/'/g, "&apos;");
}

export function getCategoryEmoji(category?: string | null): string {
  return "";
}

export function getCategoryFallbackImage(category?: string | null): string {
  const label = escapeXml(category || "Listing");
  const svg = `<svg xmlns="http://www.w3.org/2000/svg" width="600" height="450" viewBox="0 0 600 450">
    <rect width="600" height="450" fill="#F3F3F0"/>
    <rect x="250" y="165" width="100" height="75" rx="6" fill="#D2D1CA"/>
    <text x="300" y="280" font-family="-apple-system, BlinkMacSystemFont, Segoe UI, Roboto, sans-serif" font-weight="500" font-size="16" fill="#4D5551" text-anchor="middle">${label}</text>
  </svg>`;
  return `data:image/svg+xml;charset=utf-8,${encodeURIComponent(svg)}`;
}

export async function api(path: string, options: RequestInit = {}) {
  const isFormData = typeof FormData !== "undefined" && options.body instanceof FormData;

  const headers: Record<string, string> = {
    "X-Requested-With": "XMLHttpRequest",
    ...(isFormData ? {} : { "Content-Type": "application/json" }),
    ...(options.headers as Record<string, string> | undefined),
  };


  const res = await fetch(`${API_BASE}${path}`, {
    ...options,
    headers,
    cache: "no-store",
    credentials: "include", // Ensures httpOnly cookies are sent automatically
  });

  if (!res.ok) {
    if (res.status === 401 && typeof window !== "undefined" && !["/login", "/register"].includes(window.location.pathname)) {
      removeToken();
      const redirect = window.location.pathname + window.location.search;
      window.location.replace("/login?redirect=" + encodeURIComponent(redirect));
    }
    const body = await res.json().catch(() => ({}));
    const detail = Array.isArray(body.detail)
      ? body.detail.map((issue: { msg?: string }) => issue.msg).filter(Boolean).join(". ")
      : body.detail;
    throw new Error(detail || `Request failed: ${res.status}`);
  }
  return res.json();
}

export async function uploadProductImage(productId: number, file: File): Promise<{ url: string }> {
  const formData = new FormData();
  formData.append("file", file);
  return api(`/products/${productId}/images`, {
    method: "POST",
    body: formData,
  });
}

export async function uploadProductImageWithAngle(
  productId: number,
  file: File,
  angle?: string
): Promise<{ url: string; angle?: string; has_3d?: boolean }> {
  const formData = new FormData();
  formData.append("file", file);
  const query = angle ? `?angle=${encodeURIComponent(angle)}` : "";
  return api(`/products/${productId}/images${query}`, {
    method: "POST",
    body: formData,
  });
}

export async function convertProductTo3D(
  productId: number,
  angles?: Record<string, string>
): Promise<{
  success: boolean;
  has_3d: boolean;
  angles: Record<string, string>;
  turntable_frames: string[];
  message: string;
}> {
  return api(`/products/${productId}/3d-convert`, {
    method: "POST",
    body: JSON.stringify({ angles: angles || null }),
  });
}

type CacheEntry<T> = {
  value?: T;
  expiresAt: number;
  promise?: Promise<T>;
};

const _meCache: CacheEntry<User> = { expiresAt: 0 };
const _unreadChatCache: CacheEntry<{ unread_count: number }> = { expiresAt: 0 };
const _campusesCache: CacheEntry<{ college: string; count: number }[]> = { expiresAt: 0 };

export function invalidateClientCaches() {
  _meCache.value = undefined;
  _meCache.expiresAt = 0;
  _meCache.promise = undefined;
  _unreadChatCache.value = undefined;
  _unreadChatCache.expiresAt = 0;
  _unreadChatCache.promise = undefined;
  _campusesCache.value = undefined;
  _campusesCache.expiresAt = 0;
  _campusesCache.promise = undefined;
}

export function invalidateUnreadChatCache() {
  _unreadChatCache.value = undefined;
  _unreadChatCache.expiresAt = 0;
  _unreadChatCache.promise = undefined;
}

export async function getCurrentUserCached(forceRefresh = false): Promise<User> {
  const now = Date.now();
  if (!forceRefresh && _meCache.value && now < _meCache.expiresAt) {
    return _meCache.value;
  }
  if (!forceRefresh && _meCache.promise) {
    return _meCache.promise;
  }
  const req = api("/auth/me")
    .then((u: User) => {
      _meCache.value = u;
      _meCache.expiresAt = Date.now() + 15_000;
      _meCache.promise = undefined;
      return u;
    })
    .catch((err) => {
      _meCache.promise = undefined;
      throw err;
    });
  _meCache.promise = req;
  return req;
}

export async function getCampuses(forceRefresh = false): Promise<{ college: string; count: number }[]> {
  const now = Date.now();
  if (!forceRefresh && _campusesCache.value && now < _campusesCache.expiresAt) {
    return _campusesCache.value;
  }
  if (!forceRefresh && _campusesCache.promise) {
    return _campusesCache.promise;
  }
  const req = api("/products/campuses")
    .then((list: { college: string; count: number }[]) => {
      _campusesCache.value = list;
      _campusesCache.expiresAt = Date.now() + 60_000;
      _campusesCache.promise = undefined;
      return list;
    })
    .catch((err) => {
      _campusesCache.promise = undefined;
      throw err;
    });
  _campusesCache.promise = req;
  return req;
}

export async function getPushConfig(): Promise<{ enabled: boolean; publicKey: string }> {
  return api("/notifications/push-config");
}

export async function subscribePush(subscription: {
  endpoint: string;
  p256dh?: string;
  auth?: string;
}): Promise<{ status: string }> {
  return api("/notifications/push-subscription", {
    method: "POST",
    body: JSON.stringify(subscription),
  });
}

export async function triggerTestPush(): Promise<{ success: boolean; title: string; message: string }> {
  return api("/notifications/test-push", {
    method: "POST",
  });
}

export type PriceRangeSuggestion = {
  min: number;
  max: number;
  suggested: number;
  source: "completed_deals" | "market_active" | "ai_estimate";
  sample_size: number;
};

export type ChatSafetyWarning = {
  level: "caution" | "high";
  code: string;
  message: string;
};

export type ParsedSearchFilters = {
  q: string | null;
  category: string | null;
  condition: string | null;
  transaction_type: "BUY" | "EXCHANGE" | "RENT" | "DONATE" | null;
  min_price: number | null;
  max_price: number | null;
  has_3d: boolean | null;
  source: "local" | "ai";
};

export async function suggestListingAI(file: File): Promise<{
  attributes?: Record<string, any>;
  title?: string;
  description?: string;
  suggested_price?: number | null;
  suggested_price_range?: PriceRangeSuggestion | null;
  condition_notes?: string[];
  safety_flag?: "ok" | "review";
  safety_reason?: string | null;
}> {
  const formData = new FormData();
  formData.append("file", file);
  return api("/ai/suggest-listing", {
    method: "POST",
    body: formData,
  });
}

export async function parseSearchAI(query: string): Promise<ParsedSearchFilters> {
  return api("/ai/parse-search", {
    method: "POST",
    body: JSON.stringify({ query }),
  });
}

export async function getSwapSuggestions(productId: number, limit = 4): Promise<Product[]> {
  return api(`/products/${productId}/swap-suggestions?limit=${encodeURIComponent(String(limit))}`);
}

export type AssistantListing = {
  id: number;
  title: string;
  category: string;
  condition: string | null;
  price: number | null;
  transaction_type: "BUY" | "EXCHANGE" | "RENT" | "DONATE";
  distance_label?: string | null;
  url: string;
};

export type AssistantChatResponse = {
  reply: string;
  listings: AssistantListing[];
  price_range?: PriceRangeSuggestion | null;
  off_topic: boolean;
  model_used: string | null;
  source: "groq_primary" | "gemma" | "gemini_fallback" | "groq_fallback" | "local_fallback" | "prompt_guard" | "guard";
};

export async function askMarketplaceAssistant(payload: {
  message: string;
  history: Array<{ role: "user" | "assistant"; content: string }>;
  lat?: number;
  lng?: number;
  radius_km?: number;
}): Promise<AssistantChatResponse> {
  return api("/assistant/chat", {
    method: "POST",
    body: JSON.stringify(payload),
  });
}

export type Product = {
  id: number;
  seller_id: number;
  title: string;
  description: string | null;
  category: string;
  condition: string | null;
  price: number | null;
  transaction_type: "BUY" | "EXCHANGE" | "RENT" | "DONATE";
  pickup_area: string | null;
  latitude?: number | null;
  longitude?: number | null;
  image_urls: string[];
  has_3d?: boolean;
  image_angles?: Record<string, string> | null;
  college?: string | null;
  status: string;
  created_at: string;
  distance_m?: number | null;
  days_remaining?: number | null;
  is_expired?: boolean;
  can_bump?: boolean;
  is_saved?: boolean;
  seller?: {
    id: number;
    full_name?: string | null;
    email?: string | null;
    college?: string | null;
    avatar_url?: string | null;
    is_verified?: boolean;
    avg_rating?: number | null;
    trust_score?: number | null;
  } | null;
};

export type Offer = {
  id: number;
  proposed_by_id: number;
  amount: number;
  message?: string | null;
  created_at: string;
};

export type Transaction = {
  id: number;
  product_id: number;
  buyer_id: number;
  seller_id: number;
  state: "PENDING" | "ACCEPTED" | "REJECTED" | "COUNTERED" | "CONFIRMED" | "COMPLETED" | "CANCELLED";
  agreed_price?: number | null;
  rental_period_days?: number | null;
  buyer_completed: boolean;
  seller_completed: boolean;
  rental_returned?: boolean;
  rental_return_date?: string | null;
  rental_due_date?: string | null;
  rental_extension_days?: number | null;
  handshake_pin?: string | null;
  seller_upi_id?: string | null;
  created_at: string;
  updated_at: string;
  product?: Product | null;
  buyer?: { id: number; full_name?: string | null; email: string } | null;
  seller?: { id: number; full_name?: string | null; email: string } | null;
  offers?: Offer[];
};

export type User = {
  id: number;
  email: string;
  full_name?: string | null;
  avatar_url?: string | null;
  phone?: string | null;
  upi_id?: string | null;
  college?: string | null;
  is_verified: boolean;
  is_admin: boolean;
  avg_rating: number;
  rating_count: number;
};

export async function uploadAvatar(file: File): Promise<{ avatar_url: string }> {
  const formData = new FormData();
  formData.append("file", file);
  const res = await api("/auth/me/avatar", {
    method: "POST",
    body: formData,
  });
  _meCache.expiresAt = 0;
  return res;
}

export async function updateProfile(data: { full_name?: string; college?: string; upi_id?: string }): Promise<User> {
  const updated = await api("/auth/me", {
    method: "PATCH",
    body: JSON.stringify(data),
  });
  _meCache.value = updated;
  _meCache.expiresAt = Date.now() + 15_000;
  return updated;
}

export async function reportListing(productId: number, reason: string, details?: string): Promise<{ message: string }> {
  return api("/reports", {
    method: "POST",
    body: JSON.stringify({
      reported_product_id: productId,
      reason,
      details: details || null,
    }),
  });
}

export async function getUnreadChatCount(forceRefresh = false): Promise<{ unread_count: number }> {
  const now = Date.now();
  if (!forceRefresh && _unreadChatCache.value && now < _unreadChatCache.expiresAt) {
    return _unreadChatCache.value;
  }
  if (!forceRefresh && _unreadChatCache.promise) {
    return _unreadChatCache.promise;
  }
  const req = api("/chat/unread-count")
    .then((res: { unread_count: number }) => {
      _unreadChatCache.value = res;
      _unreadChatCache.expiresAt = Date.now() + 5_000;
      _unreadChatCache.promise = undefined;
      return res;
    })
    .catch((err) => {
      _unreadChatCache.promise = undefined;
      throw err;
    });
  _unreadChatCache.promise = req;
  return req;
}

/**
 * Client-side image compression using HTML5 Canvas.
 * Automatically downsizes images larger than maxWidth/maxHeight and encodes as JPEG with quality factor.
 * Non-image files or failed compressions return the original file as fallback.
 */
export async function compressImage(
  file: File,
  maxWidth = 1600,
  maxHeight = 1600,
  quality = 0.82
): Promise<File> {
  if (!file.type.startsWith("image/") || file.type === "image/svg+xml" || file.type === "image/gif") {
    return file;
  }

  return new Promise((resolve) => {
    const reader = new FileReader();
    reader.onload = (e) => {
      const img = new Image();
      img.onload = () => {
        let width = img.width;
        let height = img.height;

        if (width > maxWidth || height > maxHeight) {
          if (width > height) {
            height = Math.round((height * maxWidth) / width);
            width = maxWidth;
          } else {
            width = Math.round((width * maxHeight) / height);
            height = maxHeight;
          }
        }

        const canvas = document.createElement("canvas");
        canvas.width = width;
        canvas.height = height;

        const ctx = canvas.getContext("2d");
        if (!ctx) {
          resolve(file);
          return;
        }

        ctx.drawImage(img, 0, 0, width, height);
        canvas.toBlob(
          (blob) => {
            if (!blob || blob.size > 5 * 1024 * 1024) {
              resolve(file);
              return;
            }
            // Always return the canvas-reencoded JPEG so client-side EXIF GPS metadata is stripped
            const compressedFile = new File([blob], file.name.replace(/\.[^.]+$/, ".jpg"), {
              type: "image/jpeg",
              lastModified: Date.now(),
            });
            resolve(compressedFile);
          },
          "image/jpeg",
          quality
        );
      };
      img.onerror = () => resolve(file);
      img.src = e.target?.result as string;
    };
    reader.onerror = () => resolve(file);
    reader.readAsDataURL(file);
  });
}

export async function saveProduct(productId: number): Promise<{ saved: boolean; message: string }> {
  return api(`/products/${productId}/save`, { method: "POST" });
}

export async function unsaveProduct(productId: number): Promise<{ saved: boolean; message: string }> {
  return api(`/products/${productId}/save`, { method: "DELETE" });
}

export async function getSavedProducts(): Promise<Product[]> {
  return api("/products/saved");
}

export type VoiceNoteMeta = {
  id: number;
  duration_seconds: number | null;
  content_type: string;
  size_bytes: number;
};

export async function uploadVoiceNote(
  conversationId: number | string,
  blob: Blob,
  filename: string,
  durationSeconds?: number
) {
  const formData = new FormData();
  formData.append("file", blob, filename);
  if (typeof durationSeconds === "number" && Number.isFinite(durationSeconds)) {
    formData.append("duration_seconds", String(Math.max(0, Math.min(120, Math.round(durationSeconds)))));
  }
  return api(`/chat/conversations/${conversationId}/voice`, {
    method: "POST",
    body: formData,
  });
}

export async function returnRentalItem(transactionId: number): Promise<Transaction> {
  return api(`/transactions/${transactionId}/return`, { method: "POST" });
}

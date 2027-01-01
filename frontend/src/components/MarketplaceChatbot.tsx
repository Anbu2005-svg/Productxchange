"use client";

import { useEffect, useRef, useState } from "react";
import Link from "next/link";
import { usePathname } from "next/navigation";
import {
  askMarketplaceAssistant,
  AssistantListing,
  getToken,
  PriceRangeSuggestion,
} from "@/lib/api";
import {
  Bot,
  X,
  Send,
  Loader2,
  MapPin,
  ShieldCheck,
  ExternalLink,
} from "lucide-react";

type ChatTurn = {
  id: number;
  role: "user" | "assistant";
  content: string;
  listings?: AssistantListing[];
  priceRange?: PriceRangeSuggestion | null;
  offTopic?: boolean;
};

const MAX_MESSAGE_LEN = 500;
const MAX_HISTORY_TURNS = 6;
const SAFE_LISTING_URL_RE = /^\/listings\/\d+$/;

const STARTER_PROMPTS = [
  "How does Handshake PIN work?",
  "Find books under 500",
  "Is my location private?",
  "How to swap items?",
];

function formatInr(value: number | null, txType: string): string {
  if (txType === "DONATE" || value == null || value === 0) return "Free";
  return `₹${new Intl.NumberFormat("en-IN", { maximumFractionDigits: 0 }).format(value)}`;
}

export default function MarketplaceChatbot() {
  const pathname = usePathname();
  const [hasSession, setHasSession] = useState(false);
  const [isOpen, setIsOpen] = useState(false);
  const [input, setInput] = useState("");
  const [sending, setSending] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [useNearby, setUseNearby] = useState(false);
  const [locating, setLocating] = useState(false);
  const [coords, setCoords] = useState<{ lat: number; lng: number } | null>(null);
  const [turns, setTurns] = useState<ChatTurn[]>([
    {
      id: 0,
      role: "assistant",
      content:
        "Hi! I'm the ProductXchange assistant (powered by Qwen, GPT-OSS & Gemma). Ask me about this website—finding listings, price ranges, swaps, deals, Handshake PINs, rentals, voice chat, or privacy.",
    },
  ]);

  const endRef = useRef<HTMLDivElement>(null);
  const nextIdRef = useRef(1);
  const inputRef = useRef<HTMLInputElement>(null);

  useEffect(() => {
    setHasSession(Boolean(getToken()));
  }, [pathname]);

  useEffect(() => {
    if (isOpen) {
      endRef.current?.scrollIntoView({ behavior: "smooth" });
      inputRef.current?.focus();
    }
  }, [isOpen, turns]);

  // Hide on auth screens and active peer-to-peer chat composer so we never crowd controls.
  const isHiddenRoute =
    pathname === "/login" ||
    pathname === "/register" ||
    pathname.startsWith("/chat/");

  if (!hasSession || isHiddenRoute) {
    return null;
  }

  function handleToggleNearby() {
    if (useNearby) {
      setUseNearby(false);
      setCoords(null);
      return;
    }
    if (typeof navigator === "undefined" || !navigator.geolocation) {
      setError("Location access is unavailable in this browser.");
      return;
    }
    setLocating(true);
    setError(null);
    navigator.geolocation.getCurrentPosition(
      (pos) => {
        setCoords({ lat: pos.coords.latitude, lng: pos.coords.longitude });
        setUseNearby(true);
        setLocating(false);
      },
      () => {
        setError("Location permission denied. You can still search without location.");
        setUseNearby(false);
        setLocating(false);
      },
      { timeout: 8000 }
    );
  }

  async function submitQuestion(rawText: string) {
    const cleaned = rawText.trim().slice(0, MAX_MESSAGE_LEN);
    if (!cleaned || sending) return;

    setError(null);
    setInput("");
    const userTurnId = nextIdRef.current++;
    const historyPayload = turns
      .filter((t) => t.id > 0)
      .slice(-MAX_HISTORY_TURNS)
      .map((t) => ({ role: t.role, content: t.content.slice(0, MAX_MESSAGE_LEN) }));

    setTurns((prev) => [...prev, { id: userTurnId, role: "user", content: cleaned }]);
    setSending(true);

    try {
      const res = await askMarketplaceAssistant({
        message: cleaned,
        history: historyPayload,
        ...(useNearby && coords ? { lat: coords.lat, lng: coords.lng, radius_km: 15 } : {}),
      });
      const safeListings = (res.listings || []).filter(
        (item) => item && typeof item.url === "string" && SAFE_LISTING_URL_RE.test(item.url)
      );
      setTurns((prev) => [
        ...prev,
        {
          id: nextIdRef.current++,
          role: "assistant",
          content: res.reply,
          listings: safeListings,
          priceRange: res.price_range || null,
          offTopic: Boolean(res.off_topic),
        },
      ]);
    } catch (err) {
      setError(
        err instanceof Error ? err.message : "Could not reach the assistant right now."
      );
    } finally {
      setSending(false);
    }
  }

  function handleFormSubmit(e: React.FormEvent) {
    e.preventDefault();
    void submitQuestion(input);
  }

  return (
    <>
      {/* Floating launcher button */}
      {!isOpen && (
        <button
          type="button"
          onClick={() => setIsOpen(true)}
          aria-label="Open ProductXchange assistant"
          className="fixed bottom-20 right-4 z-40 inline-flex items-center gap-2 rounded-full bg-primary px-3.5 py-2.5 text-xs font-semibold text-on-primary shadow-lg transition-transform hover:scale-105 hover:bg-primary-hover md:bottom-6 md:right-6"
        >
          <Bot className="h-4 w-4" strokeWidth={2} />
          <span>Help AI</span>
        </button>
      )}

      {/* Drawer / Popover panel */}
      {isOpen && (
        <section
          role="dialog"
          aria-label="ProductXchange Website Assistant"
          className="fixed bottom-20 left-3 right-3 z-50 flex h-[min(520px,calc(100dvh-140px))] flex-col overflow-hidden rounded-lg border border-border bg-surface shadow-xl sm:left-auto sm:right-6 sm:w-[360px] md:bottom-6"
        >
          {/* Header */}
          <div className="flex items-center justify-between gap-2 border-b border-border bg-surface-muted px-3.5 py-2.5">
            <div className="flex items-center gap-2 min-w-0">
              <div className="flex h-7 w-7 shrink-0 items-center justify-center rounded-full bg-primary text-on-primary">
                <Bot className="h-4 w-4" strokeWidth={2} />
              </div>
              <div className="min-w-0">
                <p className="truncate text-xs font-semibold text-text">
                  ProductXchange Assistant
                </p>
                <p className="flex items-center gap-1 truncate text-[10px] text-text-tertiary">
                  <ShieldCheck className="h-3 w-3 text-primary shrink-0" />
                  <span>Qwen / GPT-OSS / Gemma • No GPS sent to AI</span>
                </p>
              </div>
            </div>
            <button
              type="button"
              onClick={() => setIsOpen(false)}
              aria-label="Close assistant"
              className="inline-flex h-7 w-7 shrink-0 items-center justify-center rounded text-text-secondary hover:bg-surface hover:text-text"
            >
              <X className="h-4 w-4" />
            </button>
          </div>

          {/* Messages */}
          <div className="flex-1 space-y-3 overflow-y-auto px-3 py-3 text-xs">
            {turns.map((turn) => (
              <div
                key={turn.id}
                className={`flex flex-col ${
                  turn.role === "user" ? "items-end" : "items-start"
                }`}
              >
                <div
                  className={`max-w-[88%] whitespace-pre-wrap rounded-md border px-3 py-2 leading-relaxed ${
                    turn.role === "user"
                      ? "border-primary/25 bg-primary-subtle text-text"
                      : turn.offTopic
                      ? "border-warning/30 bg-warning-subtle text-warning"
                      : "border-border bg-surface-muted text-text"
                  }`}
                >
                  {turn.content}
                </div>

                {turn.priceRange && (
                  <div className="mt-1.5 w-[88%] rounded-md border border-primary/20 bg-primary-subtle px-2.5 py-1.5 text-[11px] text-text">
                    <span className="font-medium">Fair price range: </span>
                    <span className="font-mono font-semibold tabular-nums">
                      ₹{new Intl.NumberFormat("en-IN").format(turn.priceRange.min)} – ₹
                      {new Intl.NumberFormat("en-IN").format(turn.priceRange.max)}
                    </span>
                  </div>
                )}

                {turn.listings && turn.listings.length > 0 && (
                  <div className="mt-1.5 w-[88%] space-y-1.5">
                    {turn.listings.map((item) => (
                      <Link
                        key={item.id}
                        href={item.url}
                        onClick={() => setIsOpen(false)}
                        className="flex items-center justify-between gap-2 rounded-md border border-border bg-surface px-2.5 py-2 transition-colors hover:border-primary"
                      >
                        <div className="min-w-0">
                          <div className="truncate font-medium text-text">
                            {item.title}
                          </div>
                          <div className="truncate text-[10px] text-text-tertiary">
                            {formatInr(item.price, item.transaction_type)}
                            {item.condition ? ` • ${item.condition}` : ""}
                            {item.distance_label ? ` • ${item.distance_label}` : ""}
                          </div>
                        </div>
                        <ExternalLink className="h-3.5 w-3.5 shrink-0 text-primary" />
                      </Link>
                    ))}
                  </div>
                )}
              </div>
            ))}

            {turns.length === 1 && (
              <div className="flex flex-wrap gap-1.5 pt-1">
                {STARTER_PROMPTS.map((prompt) => (
                  <button
                    key={prompt}
                    type="button"
                    onClick={() => void submitQuestion(prompt)}
                    className="rounded-full border border-border bg-surface px-2.5 py-1 text-[11px] text-text-secondary transition-colors hover:border-primary hover:text-primary"
                  >
                    {prompt}
                  </button>
                ))}
              </div>
            )}

            {sending && (
              <div className="flex items-center gap-1.5 text-[11px] text-text-tertiary">
                <Loader2 className="h-3.5 w-3.5 animate-spin text-primary" />
                <span>Thinking…</span>
              </div>
            )}

            {error && (
              <div className="rounded-md border border-danger/25 bg-danger-subtle px-2.5 py-1.5 text-[11px] text-danger">
                {error}
              </div>
            )}
            <div ref={endRef} />
          </div>

          {/* Privacy-safe nearby filter toggle */}
          <div className="flex items-center justify-between border-t border-border bg-surface-muted px-3 py-1.5 text-[10px]">
            <button
              type="button"
              onClick={handleToggleNearby}
              disabled={locating}
              className={`inline-flex items-center gap-1 rounded px-1.5 py-0.5 font-medium transition-colors ${
                useNearby
                  ? "bg-primary-subtle text-primary"
                  : "text-text-secondary hover:text-text"
              }`}
            >
              <MapPin className="h-3 w-3" />
              <span>
                {locating
                  ? "Getting location…"
                  : useNearby
                  ? "Nearby filter ON (15 km, local only)"
                  : "Use nearby filter (stays on server)"}
              </span>
            </button>
            <span className="font-mono text-text-tertiary tabular-nums">
              {input.length}/{MAX_MESSAGE_LEN}
            </span>
          </div>

          {/* Composer */}
          <form
            onSubmit={handleFormSubmit}
            className="flex items-center gap-2 border-t border-border bg-surface p-2.5"
          >
            <input
              ref={inputRef}
              type="text"
              maxLength={MAX_MESSAGE_LEN}
              value={input}
              onChange={(e) => setInput(e.target.value)}
              placeholder="Ask about ProductXchange…"
              className="flex-1 rounded-md border border-border bg-surface px-2.5 py-2 text-xs text-text placeholder:text-text-tertiary focus:border-primary focus:outline-none"
            />
            <button
              type="submit"
              disabled={!input.trim() || sending}
              aria-label="Send question"
              className="inline-flex h-8 w-8 shrink-0 items-center justify-center rounded-md bg-primary text-on-primary transition-colors hover:bg-primary-hover disabled:bg-surface-muted disabled:text-text-tertiary"
            >
              {sending ? (
                <Loader2 className="h-3.5 w-3.5 animate-spin" />
              ) : (
                <Send className="h-3.5 w-3.5" />
              )}
            </button>
          </form>
        </section>
      )}
    </>
  );
}

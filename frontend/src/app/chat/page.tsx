"use client";

import { useEffect, useState } from "react";
import Link from "next/link";
import { useRouter } from "next/navigation";
import { api, getCurrentUserCached, User, getToken } from "@/lib/api";
import EmptyState from "@/components/ui/EmptyState";
import { MessageSquare, ChevronRight } from "lucide-react";

type LastMessage = {
  content: string;
  sender_id: number;
  created_at: string;
};

type InboxConversation = {
  id: number;
  product_id: number | null;
  product_title?: string | null;
  user_a_id: number;
  user_b_id: number;
  created_at: string;
  other_user: {
    id: number;
    name: string;
    avatar_url?: string | null;
    college?: string | null;
  };
  last_message?: LastMessage | null;
  unread_count?: number;
};

export default function ChatListPage() {
  const router = useRouter();
  const [currentUser, setCurrentUser] = useState<User | null>(null);
  const [conversations, setConversations] = useState<InboxConversation[]>([]);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState<string | null>(null);

  useEffect(() => {
    async function load() {
      const token = getToken();
      if (!token) {
        router.replace("/login?redirect=/chat");
        return;
      }
      try {
        const [user, inbox] = await Promise.all([
          getCurrentUserCached().catch(() => null),
          api("/chat/inbox"),
        ]);
        if (!user) {
          router.replace("/login?redirect=/chat");
          return;
        }
        setCurrentUser(user);
        setConversations(Array.isArray(inbox) ? inbox : []);
      } catch (e: any) {
        setError(e.message);
      } finally {
        setLoading(false);
      }
    }
    load();
  }, [router]);

  if (loading) {
    return (
      <div className="mx-auto max-w-2xl py-12 text-center text-xs text-text-secondary">
        Loading conversations...
      </div>
    );
  }

  if (error) {
    return (
      <div className="mx-auto max-w-2xl py-12 text-center">
        <MessageSquare className="mx-auto mb-3 h-8 w-8 text-text-tertiary" strokeWidth={1.5} />
        <h1 className="text-base font-semibold text-text">Messages</h1>
        <p className="mt-1 text-xs text-danger">{error}</p>
        <Link href="/login" className="mt-4 inline-block text-xs font-medium text-primary hover:underline">
          Log in to continue
        </Link>
      </div>
    );
  }

  return (
    <div className="mx-auto max-w-2xl py-4 sm:py-6">
      <div className="mb-6 flex items-center justify-between">
        <div>
          <h1 className="text-xl font-semibold text-text">Messages</h1>
          <p className="text-xs text-text-secondary">
            Direct communication with campus buyers and sellers
          </p>
        </div>
      </div>

      {conversations.length === 0 ? (
        <EmptyState
          icon={MessageSquare}
          title="No conversations yet"
          description="Browse campus listings and message a seller to start negotiating."
          actionLabel="Browse nearby items"
          actionHref="/"
        />
      ) : (
        <div className="divide-y divide-border rounded-lg border border-border bg-surface overflow-hidden">
          {conversations.map((c) => {
            const hasLastMsg = Boolean(c.last_message);
            const isMe = c.last_message?.sender_id === currentUser?.id;
            const dateStr = new Date(c.last_message?.created_at || c.created_at).toLocaleDateString(
              "en-IN",
              { month: "short", day: "numeric" }
            );
            const unread = c.unread_count || 0;

            return (
              <Link
                key={c.id}
                href={`/chat/${c.id}`}
                className="flex items-center gap-3.5 p-4 transition-colors hover:bg-surface-muted"
              >
                <div className="flex h-10 w-10 shrink-0 items-center justify-center rounded-full border border-border bg-surface-muted font-medium text-xs text-text">
                  {c.other_user.name.charAt(0).toUpperCase()}
                </div>

                <div className="flex-1 min-w-0">
                  <div className="flex items-center justify-between mb-0.5">
                    <span className="truncate text-xs font-semibold text-text">
                      {c.other_user.name}
                      {c.product_title ? (
                        <span className="font-normal text-text-tertiary"> • {c.product_title}</span>
                      ) : null}
                    </span>
                    <div className="flex items-center gap-2 shrink-0 ml-2">
                      {unread > 0 && (
                        <span className="inline-flex h-4 min-w-[16px] items-center justify-center rounded-full bg-primary px-1 text-[10px] font-semibold text-primary-fg tabular-nums">
                          {unread > 99 ? "99+" : unread}
                        </span>
                      )}
                      <span className="font-mono text-[11px] tabular-nums text-text-tertiary">
                        {dateStr}
                      </span>
                    </div>
                  </div>
                  <p className={`truncate text-xs ${unread > 0 ? "font-medium text-text" : "text-text-secondary"}`}>
                    {hasLastMsg
                      ? `${isMe ? "You: " : ""}${c.last_message?.content}`
                      : "No messages yet"}
                  </p>
                </div>

                <ChevronRight className="h-4 w-4 shrink-0 text-text-tertiary" strokeWidth={1.75} />
              </Link>
            );
          })}
        </div>
      )}
    </div>
  );
}

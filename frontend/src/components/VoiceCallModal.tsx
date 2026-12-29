"use client";

import { useCallback, useEffect, useRef, useState } from "react";
import { Phone, PhoneOff, Mic, MicOff, X } from "lucide-react";
import Button from "@/components/ui/Button";

type CallState = "idle" | "preparing" | "ringing" | "connecting" | "connected" | "ended";

interface ActiveCall {
  id: string;
  incomingOffer?: RTCSessionDescriptionInit;
  peer?: RTCPeerConnection;
  stream?: MediaStream;
  candidates: RTCIceCandidateInit[];
  ringsUntil: number;
  timeout?: ReturnType<typeof setTimeout>;
}

interface VoiceCallModalProps {
  socket: WebSocket | null;
  currentUserId: number;
  otherUserName: string;
}

const RING_MS = 60_000;

function getRtcConfig(): { config: RTCConfiguration; relayed: boolean } {
  const turnUrls = (process.env.NEXT_PUBLIC_TURN_URLS || "")
    .split(",")
    .map((u) => u.trim())
    .filter(Boolean);
  if (turnUrls.length > 0) {
    const turnServer: RTCIceServer = { urls: turnUrls };
    if (process.env.NEXT_PUBLIC_TURN_USERNAME) {
      turnServer.username = process.env.NEXT_PUBLIC_TURN_USERNAME;
    }
    if (process.env.NEXT_PUBLIC_TURN_CREDENTIAL) {
      turnServer.credential = process.env.NEXT_PUBLIC_TURN_CREDENTIAL;
    }
    // Enforce TURN relay-only transport when configured so peers never expose real IP addresses
    return {
      config: { iceServers: [turnServer], iceTransportPolicy: "relay" },
      relayed: true,
    };
  }
  return {
    config: {
      iceServers: [
        { urls: "stun:stun.l.google.com:19302" },
        { urls: "stun:stun1.l.google.com:19302" },
        { urls: "stun:stun2.l.google.com:19302" },
      ],
    },
    relayed: false,
  };
}

export default function VoiceCallModal({ socket, currentUserId, otherUserName }: VoiceCallModalProps) {
  const [callState, setCallState] = useState<CallState>("idle");
  const [muted, setMuted] = useState(false);
  const [duration, setDuration] = useState(0);
  const [error, setError] = useState<string | null>(null);
  const active = useRef<ActiveCall | null>(null);
  const remoteAudioRef = useRef<HTMLAudioElement | null>(null);

  const send = useCallback((signal: string, call?: ActiveCall, details: object = {}) => {
    if (socket?.readyState === WebSocket.OPEN) {
      socket.send(JSON.stringify({ type: "webrtc_signal", signal, call_id: call?.id, ...details }));
    }
  }, [socket]);

  const release = useCallback(() => {
    const call = active.current;
    active.current = null;
    if (!call) return;
    clearTimeout(call.timeout);
    call.peer?.close();
    call.stream?.getTracks().forEach(track => track.stop());
    if (remoteAudioRef.current) remoteAudioRef.current.srcObject = null;
  }, []);

  const finish = useCallback((message?: string) => {
    release();
    setError(message ?? null);
    setCallState(message ? "ended" : "idle");
    setDuration(0);
    setMuted(false);
  }, [release]);

  const endCall = (signal: "hangup" | "decline") => {
    if (active.current) send(signal, active.current);
    finish();
  };
  const hangUp = () => endCall("hangup");
  const declineCall = () => endCall("decline");
  const onClose = () => finish();

  const ring = useCallback((call: ActiveCall, remaining: number) => {
    call.ringsUntil = Date.now() + remaining;
    call.timeout = setTimeout(() => {
      if (active.current === call) {
        send("hangup", call);
        finish("Call timed out.");
      }
    }, remaining);
    setError(null);
    setCallState("ringing");
  }, [finish, send]);

  async function preparePeer(call: ActiveCall) {
    const stream = await navigator.mediaDevices.getUserMedia({ audio: true, video: false });
    if (active.current !== call) {
      stream.getTracks().forEach(track => track.stop());
      return;
    }
    call.stream = stream;
    const { config } = getRtcConfig();
    const peer = new RTCPeerConnection(config);
    call.peer = peer;
    stream.getTracks().forEach(track => peer.addTrack(track, stream));
    peer.onicecandidate = ({ candidate }) => {
      if (active.current === call && candidate) send("ice-candidate", call, { candidate });
    };
    peer.ontrack = ({ streams }) => {
      if (active.current === call && remoteAudioRef.current) remoteAudioRef.current.srcObject = streams[0];
    };
    peer.onconnectionstatechange = () => {
      if (active.current !== call) return;
      if (peer.connectionState === "connected") setCallState("connected");
      if (peer.connectionState === "failed") {
        send("hangup", call);
        finish("The audio connection failed.");
      }
    };
    return peer;
  }

  async function applyDescription(call: ActiveCall, description: RTCSessionDescriptionInit) {
    const peer = call.peer!;
    await peer.setRemoteDescription(description);
    for (const candidate of call.candidates.splice(0)) await peer.addIceCandidate(candidate);
  }

  async function startCall() {
    if (active.current || socket?.readyState !== WebSocket.OPEN) return;
    const call: ActiveCall = { id: crypto.randomUUID(), candidates: [], ringsUntil: 0 };
    active.current = call;
    setError(null);
    setCallState("preparing");
    try {
      const peer = await preparePeer(call);
      if (!peer) return;
      await peer.setLocalDescription(await peer.createOffer());
      if (active.current !== call) return;
      ring(call, RING_MS);
      send("offer", call, { sdp: peer.localDescription, remaining_ms: RING_MS });
    } catch (err) {
      if (active.current === call) finish(err instanceof Error ? err.message : "Could not start the call.");
    }
  }

  async function acceptCall() {
    const call = active.current;
    if (!call?.incomingOffer || call.peer) return;
    setCallState("connecting");
    try {
      const peer = await preparePeer(call);
      if (!peer) return;
      await applyDescription(call, call.incomingOffer);
      await peer.setLocalDescription(await peer.createAnswer());
      if (active.current !== call) return;
      clearTimeout(call.timeout);
      send("answer", call, { sdp: peer.localDescription });
    } catch (err) {
      if (active.current === call) {
        send("decline", call);
        finish(err instanceof Error ? err.message : "Could not answer the call.");
      }
    }
  }

  useEffect(() => {
    if (!socket) return;
    const handleSignal = async (event: MessageEvent) => {
      let data;
      try { data = JSON.parse(event.data); } catch { return; }
      if (data.type !== "webrtc_signal") return;
      const call = active.current;
      if (data.sender_id === currentUserId) {
        // An incoming call can ring on several devices. Stop ringing once another answers.
        if (call?.incomingOffer && !call.peer && data.call_id === call.id &&
            ["answer", "decline"].includes(data.signal)) finish();
        return;
      }
      if (data.signal === "check-ringing") {
        // The caller retains the offer while ringing. Replay its current ICE candidates
        // when a notification opens the chat on another device or backend worker.
        if (call && !call.incomingOffer && call.peer?.signalingState === "have-local-offer") {
          const remaining = call.ringsUntil - Date.now();
          if (remaining > 0) send("ringing", call, { sdp: call.peer.localDescription, remaining_ms: remaining });
        }
        return;
      }
      if (data.signal === "offer" || data.signal === "ringing") {
        if (call || data.sdp?.type !== "offer") return;
        const remaining = Math.min(data.remaining_ms ?? RING_MS, RING_MS);
        if (remaining <= 0) return;
        const next = { id: data.call_id ?? "legacy", incomingOffer: data.sdp, candidates: [], ringsUntil: 0 };
        active.current = next;
        ring(next, remaining);
        return;
      }
      if (!call || (data.call_id && data.call_id !== call.id)) return;
      try {
        if (data.signal === "answer" && call.peer?.signalingState === "have-local-offer") {
          clearTimeout(call.timeout);
          setCallState("connecting");
          await applyDescription(call, data.sdp);
        } else if (data.signal === "ice-candidate" && data.candidate) {
          if (call.peer?.remoteDescription) await call.peer.addIceCandidate(data.candidate);
          else call.candidates.push(data.candidate);
        } else if (["decline", "hangup"].includes(data.signal)) {
          finish();
        }
      } catch {
        if (active.current === call) {
          send("hangup", call);
          finish("Could not establish the audio connection.");
        }
      }
    };
    const check = () => send("check-ringing");
    const disconnected = () => finish();
    socket.addEventListener("message", handleSignal);
    socket.addEventListener("close", disconnected);
    window.addEventListener("focus", check);
    check();
    return () => {
      window.removeEventListener("focus", check);
      socket.removeEventListener("message", handleSignal);
      socket.removeEventListener("close", disconnected);
      if (active.current) send("hangup", active.current);
      finish();
    };
  }, [socket, currentUserId, finish, ring, send]);

  useEffect(() => {
    if (callState !== "connected") return;
    const timer = setInterval(() => setDuration(value => value + 1), 1000);
    return () => clearInterval(timer);
  }, [callState]);

  function toggleMute() {
    const track = active.current?.stream?.getAudioTracks()[0];
    if (track) {
      track.enabled = !track.enabled;
      setMuted(!track.enabled);
    }
  }

  const incoming = Boolean(active.current?.incomingOffer);
  const { relayed } = getRtcConfig();
  const formatTime = (s: number) =>
    `${Math.floor(s / 60)
      .toString()
      .padStart(2, "0")}:${(s % 60).toString().padStart(2, "0")}`;

  if (callState === "idle") return (
    <button
      type="button"
      disabled={!socket}
      onClick={startCall}
      title={socket ? `Voice call ${otherUserName}` : "Connecting to call service..."}
      aria-label={`Voice call ${otherUserName}`}
      className="inline-flex h-8 items-center gap-1.5 rounded-md border border-border bg-surface-muted px-2.5 text-xs font-medium text-text transition-colors hover:border-primary hover:text-primary disabled:cursor-not-allowed disabled:opacity-50"
    >
      <Phone className="h-3.5 w-3.5" strokeWidth={1.75} />
      <span className="hidden sm:inline">Call</span>
    </button>
  );

  const stateLabel: Record<CallState, string> = {
    idle: "",
    preparing: "Waiting for microphone…",
    ringing: incoming ? `${otherUserName} is calling...` : `Calling ${otherUserName}...`,
    connecting: "Connecting...",
    connected: formatTime(duration),
    ended: "Call ended",
  };

  return (
    <div className="fixed inset-0 z-[200] flex items-center justify-center bg-black/70 backdrop-blur-sm">
      {/* Hidden audio element for remote stream */}
      <audio ref={remoteAudioRef} autoPlay playsInline />

      <div className="relative mx-4 w-full max-w-xs rounded-xl border border-border bg-surface p-6 text-center shadow-2xl">
        {/* Close button */}
        <button
          type="button"
          onClick={hangUp}
          className="absolute right-3 top-3 rounded p-1 text-text-tertiary hover:bg-surface-muted hover:text-text"
          aria-label="Close"
        >
          <X className="h-4 w-4" />
        </button>

        {/* Avatar */}
        <div className="mx-auto mb-4 flex h-20 w-20 items-center justify-center rounded-full border-2 border-primary bg-primary-subtle">
          <span className="text-2xl font-bold text-primary">
            {otherUserName.charAt(0).toUpperCase()}
          </span>
        </div>

        {/* Name */}
        <h3 className="text-base font-semibold text-text">{otherUserName}</h3>

        {/* Status */}
        <p className="mt-1 text-xs text-text-secondary">
          {stateLabel[callState]}
          {callState === "ringing" && !incoming && (
            <span className="ml-1 animate-pulse">📞</span>
          )}
        </p>

        {/* Error */}
        {error && <p className="mt-2 text-xs text-danger">{error}</p>}

        {/* Peer-to-peer IP privacy notice when TURN relay is not configured */}
        {!relayed && callState !== "ended" && (
          <p className="mt-2 text-[11px] text-text-tertiary leading-snug">
            Direct peer audio call — your network IP may be visible to the other student.
          </p>
        )}

        {/* Controls */}
        <div className="mt-6 flex items-center justify-center gap-4">
          {/* Incoming: Accept / Decline */}
          {incoming && callState === "ringing" && (
            <>
              <button
                type="button"
                onClick={acceptCall}
                className="flex h-14 w-14 items-center justify-center rounded-full bg-success text-white shadow-lg transition-transform hover:scale-105"
                aria-label="Accept call"
              >
                <Phone className="h-6 w-6" />
              </button>
              <button
                type="button"
                onClick={declineCall}
                className="flex h-14 w-14 items-center justify-center rounded-full bg-danger text-white shadow-lg transition-transform hover:scale-105"
                aria-label="Decline call"
              >
                <PhoneOff className="h-6 w-6" />
              </button>
            </>
          )}

          {/* Connected: Mute + Hang up */}
          {(callState === "connected" || callState === "connecting") && (
            <>
              <button
                type="button"
                onClick={toggleMute}
                className={`flex h-12 w-12 items-center justify-center rounded-full border transition-colors ${
                  muted
                    ? "border-danger bg-danger/10 text-danger"
                    : "border-border bg-surface-muted text-text"
                }`}
                aria-label={muted ? "Unmute" : "Mute"}
              >
                {muted ? <MicOff className="h-5 w-5" /> : <Mic className="h-5 w-5" />}
              </button>
              <button
                type="button"
                onClick={hangUp}
                className="flex h-14 w-14 items-center justify-center rounded-full bg-danger text-white shadow-lg transition-transform hover:scale-105"
                aria-label="End call"
              >
                <PhoneOff className="h-6 w-6" />
              </button>
            </>
          )}

          {/* Ringing (outgoing): Cancel */}
          {!incoming && callState === "ringing" && (
            <button
              type="button"
              onClick={hangUp}
              className="flex h-14 w-14 items-center justify-center rounded-full bg-danger text-white shadow-lg transition-transform hover:scale-105"
              aria-label="Cancel call"
            >
              <PhoneOff className="h-6 w-6" />
            </button>
          )}

          {/* Ended */}
          {callState === "ended" && (
            <Button variant="secondary" size="sm" onClick={onClose}>
              <span>Close</span>
            </Button>
          )}
        </div>
      </div>
    </div>
  );
}


"use client";

import { useState, useEffect, useRef, useCallback } from "react";
import { Phone, PhoneOff, Mic, MicOff, X } from "lucide-react";
import Button from "@/components/ui/Button";

type CallState = "idle" | "ringing" | "connecting" | "connected" | "ended";

interface VoiceCallModalProps {
  /** The active WebSocket for signaling (shared with the chat thread). */
  wsRef: React.RefObject<WebSocket | null>;
  /** Current user's ID. */
  currentUserId: number;
  /** ID of the other party in the conversation. */
  otherUserId: number;
  /** Display name of the other party. */
  otherUserName: string;
  /** Whether this modal is visible. */
  open: boolean;
  /** Close handler. */
  onClose: () => void;
  /** Whether we are the caller (outgoing) or callee (incoming). */
  incoming?: boolean;
  /** Incoming offer SDP, set when we receive a call. */
  incomingOffer?: RTCSessionDescriptionInit | null;
}

// Free STUN servers — no account needed
const ICE_SERVERS: RTCIceServer[] = [
  { urls: "stun:stun.l.google.com:19302" },
  { urls: "stun:stun1.l.google.com:19302" },
  { urls: "stun:stun2.l.google.com:19302" },
];

export default function VoiceCallModal({
  wsRef,
  currentUserId,
  otherUserId,
  otherUserName,
  open,
  onClose,
  incoming = false,
  incomingOffer = null,
}: VoiceCallModalProps) {
  const [callState, setCallState] = useState<CallState>("idle");
  const [muted, setMuted] = useState(false);
  const [duration, setDuration] = useState(0);
  const [error, setError] = useState<string | null>(null);

  const pcRef = useRef<RTCPeerConnection | null>(null);
  const localStreamRef = useRef<MediaStream | null>(null);
  const remoteAudioRef = useRef<HTMLAudioElement | null>(null);
  const timerRef = useRef<ReturnType<typeof setInterval> | null>(null);
  const candidateQueueRef = useRef<RTCIceCandidateInit[]>([]);

  // Send signaling message over the existing chat WebSocket
  const sendSignal = useCallback(
    (payload: Record<string, unknown>) => {
      const ws = wsRef.current;
      if (ws && ws.readyState === WebSocket.OPEN) {
        ws.send(
          JSON.stringify({
            type: "webrtc_signal",
            sender_id: currentUserId,
            target_id: otherUserId,
            ...payload,
          })
        );
      }
    },
    [wsRef, currentUserId, otherUserId]
  );

  // Cleanup all WebRTC resources
  const cleanup = useCallback(() => {
    if (timerRef.current) {
      clearInterval(timerRef.current);
      timerRef.current = null;
    }
    if (localStreamRef.current) {
      localStreamRef.current.getTracks().forEach((t) => t.stop());
      localStreamRef.current = null;
    }
    if (pcRef.current) {
      pcRef.current.close();
      pcRef.current = null;
    }
    candidateQueueRef.current = [];
    setDuration(0);
    setMuted(false);
  }, []);

  // End call
  const hangUp = useCallback(() => {
    sendSignal({ signal: "hangup" });
    cleanup();
    setCallState("ended");
    setTimeout(() => onClose(), 1200);
  }, [sendSignal, cleanup, onClose]);

  // Create peer connection
  const createPeerConnection = useCallback(() => {
    const pc = new RTCPeerConnection({ iceServers: ICE_SERVERS });
    pcRef.current = pc;

    pc.onicecandidate = (event) => {
      if (event.candidate) {
        sendSignal({ signal: "ice-candidate", candidate: event.candidate.toJSON() });
      }
    };

    pc.ontrack = (event) => {
      if (remoteAudioRef.current && event.streams[0]) {
        remoteAudioRef.current.srcObject = event.streams[0];
      }
    };

    pc.onconnectionstatechange = () => {
      if (pc.connectionState === "connected") {
        setCallState("connected");
        timerRef.current = setInterval(() => setDuration((d) => d + 1), 1000);
      } else if (["disconnected", "failed", "closed"].includes(pc.connectionState)) {
        cleanup();
        setCallState("ended");
        setTimeout(() => onClose(), 1200);
      }
    };

    return pc;
  }, [sendSignal, cleanup, onClose]);

  // Start outgoing call
  const startCall = useCallback(async () => {
    setError(null);
    setCallState("ringing");

    try {
      const stream = await navigator.mediaDevices.getUserMedia({ audio: true, video: false });
      localStreamRef.current = stream;

      const pc = createPeerConnection();
      stream.getTracks().forEach((track) => pc.addTrack(track, stream));

      const offer = await pc.createOffer();
      await pc.setLocalDescription(offer);

      sendSignal({ signal: "offer", sdp: offer });
    } catch (err: any) {
      setError(err.message || "Could not access your microphone");
      setCallState("idle");
      cleanup();
    }
  }, [createPeerConnection, sendSignal, cleanup]);

  // Accept incoming call
  const acceptCall = useCallback(async () => {
    if (!incomingOffer) return;
    setError(null);
    setCallState("connecting");

    try {
      const stream = await navigator.mediaDevices.getUserMedia({ audio: true, video: false });
      localStreamRef.current = stream;

      const pc = createPeerConnection();
      stream.getTracks().forEach((track) => pc.addTrack(track, stream));

      await pc.setRemoteDescription(new RTCSessionDescription(incomingOffer));

      // Flush queued ICE candidates
      for (const c of candidateQueueRef.current) {
        await pc.addIceCandidate(new RTCIceCandidate(c));
      }
      candidateQueueRef.current = [];

      const answer = await pc.createAnswer();
      await pc.setLocalDescription(answer);

      sendSignal({ signal: "answer", sdp: answer });
    } catch (err: any) {
      setError(err.message || "Could not access your microphone");
      setCallState("idle");
      cleanup();
    }
  }, [incomingOffer, createPeerConnection, sendSignal, cleanup]);

  // Decline incoming call
  const declineCall = useCallback(() => {
    sendSignal({ signal: "decline" });
    cleanup();
    setCallState("ended");
    setTimeout(() => onClose(), 800);
  }, [sendSignal, cleanup, onClose]);

  // Toggle mute
  const toggleMute = useCallback(() => {
    if (localStreamRef.current) {
      const audioTrack = localStreamRef.current.getAudioTracks()[0];
      if (audioTrack) {
        audioTrack.enabled = !audioTrack.enabled;
        setMuted(!audioTrack.enabled);
      }
    }
  }, []);

  // Handle incoming signaling messages (called from parent's WS onmessage)
  useEffect(() => {
    if (!open) return;

    const handleSignal = (event: MessageEvent) => {
      try {
        const data = JSON.parse(event.data);
        if (data.type !== "webrtc_signal") return;
        if (data.sender_id === currentUserId) return;

        switch (data.signal) {
          case "answer":
            if (pcRef.current && data.sdp) {
              pcRef.current
                .setRemoteDescription(new RTCSessionDescription(data.sdp))
                .then(() => {
                  // Flush queued candidates after remote description is set
                  for (const c of candidateQueueRef.current) {
                    pcRef.current?.addIceCandidate(new RTCIceCandidate(c));
                  }
                  candidateQueueRef.current = [];
                  setCallState("connecting");
                });
            }
            break;

          case "ice-candidate":
            if (data.candidate) {
              if (pcRef.current && pcRef.current.remoteDescription) {
                pcRef.current.addIceCandidate(new RTCIceCandidate(data.candidate));
              } else {
                candidateQueueRef.current.push(data.candidate);
              }
            }
            break;

          case "hangup":
          case "decline":
            cleanup();
            setCallState("ended");
            setTimeout(() => onClose(), 1200);
            break;
        }
      } catch {
        /* ignore non-JSON messages */
      }
    };

    const ws = wsRef.current;
    if (ws) {
      ws.addEventListener("message", handleSignal);
      return () => ws.removeEventListener("message", handleSignal);
    }
  }, [open, wsRef, currentUserId, cleanup, onClose]);

  // Auto-start outgoing call or set ringing for incoming
  useEffect(() => {
    if (!open) return;
    if (incoming && incomingOffer) {
      setCallState("ringing");
    } else if (!incoming) {
      startCall();
    }
    return () => {
      cleanup();
    };
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [open]);

  const formatTime = (s: number) =>
    `${Math.floor(s / 60)
      .toString()
      .padStart(2, "0")}:${(s % 60).toString().padStart(2, "0")}`;

  if (!open) return null;

  const stateLabel: Record<CallState, string> = {
    idle: "Preparing...",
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


"use client";

import { useEffect, useRef, useState } from "react";
import { Pause, Play, Mic } from "lucide-react";
import { API_BASE, VoiceNoteMeta } from "@/lib/api";

interface VoiceNotePlayerProps {
  conversationId: number;
  voiceNote: VoiceNoteMeta;
  isMe: boolean;
}

const SPEEDS = [1, 1.5, 2] as const;

function formatTime(seconds: number): string {
  if (!Number.isFinite(seconds) || seconds < 0) return "0:00";
  const whole = Math.floor(seconds);
  const m = Math.floor(whole / 60);
  const s = whole % 60;
  return `${m}:${String(s).padStart(2, "0")}`;
}

export default function VoiceNotePlayer({
  conversationId,
  voiceNote,
  isMe,
}: VoiceNotePlayerProps) {
  const audioRef = useRef<HTMLAudioElement | null>(null);
  const [playing, setPlaying] = useState(false);
  const [currentTime, setCurrentTime] = useState(0);
  const [duration, setDuration] = useState<number>(voiceNote.duration_seconds || 0);
  const [speedIdx, setSpeedIdx] = useState(0);
  const [loadError, setLoadError] = useState(false);

  const src = `${API_BASE}/chat/conversations/${conversationId}/voice/${voiceNote.id}`;

  useEffect(() => {
    const audio = audioRef.current;
    return () => {
      if (audio) {
        audio.pause();
      }
    };
  }, []);

  async function togglePlay() {
    const audio = audioRef.current;
    if (!audio || loadError) return;
    if (playing) {
      audio.pause();
      return;
    }
    try {
      audio.playbackRate = SPEEDS[speedIdx];
      await audio.play();
    } catch {
      setPlaying(false);
      setLoadError(true);
    }
  }

  function cycleSpeed() {
    const nextIdx = (speedIdx + 1) % SPEEDS.length;
    setSpeedIdx(nextIdx);
    if (audioRef.current) {
      audioRef.current.playbackRate = SPEEDS[nextIdx];
    }
  }

  function handleSeek(e: React.ChangeEvent<HTMLInputElement>) {
    const nextTime = Number(e.target.value);
    if (!Number.isFinite(nextTime)) return;
    setCurrentTime(nextTime);
    if (audioRef.current) {
      audioRef.current.currentTime = nextTime;
    }
  }

  const effectiveDuration =
    Number.isFinite(duration) && duration > 0
      ? duration
      : voiceNote.duration_seconds && voiceNote.duration_seconds > 0
      ? voiceNote.duration_seconds
      : 0;

  return (
    <div className="flex min-w-[210px] max-w-[270px] items-center gap-2.5 py-0.5">
      <audio
        ref={audioRef}
        src={src}
        preload="metadata"
        controlsList="nodownload"
        onPlay={() => setPlaying(true)}
        onPause={() => setPlaying(false)}
        onEnded={() => {
          setPlaying(false);
          setCurrentTime(0);
        }}
        onLoadedMetadata={(e) => {
          const d = e.currentTarget.duration;
          if (Number.isFinite(d) && d > 0) {
            setDuration(d);
          }
        }}
        onTimeUpdate={(e) => {
          setCurrentTime(e.currentTarget.currentTime);
        }}
        onError={() => {
          setPlaying(false);
          setLoadError(true);
        }}
      />

      <button
        type="button"
        onClick={togglePlay}
        disabled={loadError}
        aria-label={playing ? "Pause voice message" : "Play voice message"}
        className={`flex h-9 w-9 shrink-0 items-center justify-center rounded-full transition-colors disabled:opacity-50 ${
          isMe
            ? "bg-primary text-on-primary hover:bg-primary-hover"
            : "bg-surface text-text border border-border hover:bg-border/30"
        }`}
      >
        {playing ? (
          <Pause className="h-4 w-4" strokeWidth={2} />
        ) : (
          <Play className="h-4 w-4 translate-x-0.5" strokeWidth={2} />
        )}
      </button>

      <div className="flex min-w-0 flex-1 flex-col gap-1">
        <div className="flex items-center gap-1.5">
          <input
            type="range"
            min={0}
            max={effectiveDuration || 1}
            step={0.1}
            value={Math.min(currentTime, effectiveDuration || 1)}
            onChange={handleSeek}
            disabled={loadError || effectiveDuration === 0}
            aria-label="Seek voice message"
            className="h-1.5 w-full cursor-pointer accent-primary disabled:opacity-40"
          />
        </div>
        <div className="flex items-center justify-between text-[11px] font-mono tabular-nums text-text-secondary">
          <span className="inline-flex items-center gap-1">
            <Mic className="h-3 w-3 text-text-tertiary" strokeWidth={1.75} />
            {loadError
              ? "Unavailable"
              : playing || currentTime > 0
              ? `${formatTime(currentTime)} / ${formatTime(effectiveDuration)}`
              : formatTime(effectiveDuration)}
          </span>
          <button
            type="button"
            onClick={cycleSpeed}
            aria-label={`Playback speed ${SPEEDS[speedIdx]}x`}
            className="rounded px-1 py-0.5 text-[10px] font-medium text-text-secondary hover:bg-surface-muted hover:text-text"
          >
            {SPEEDS[speedIdx]}×
          </button>
        </div>
      </div>
    </div>
  );
}

import { useEffect, useRef } from "react";

interface VoiceWaveProps {
  /** Live microphone amplitude 0..1 from the backend snapshot/WS. */
  micAmp: number;
  /** Live speaker (Rose) amplitude 0..1. */
  speakerAmp: number;
  /** Voice session is on — wave animates; off = flat idle line. */
  active: boolean;
  muted?: boolean;
}

/**
 * Compact audio wave that sits right beside the mic button while
 * voice mode is on (X, 11 Dec 2026: "mic ke paas me wave hona
 * chahiye, neeche nahi, chota but badhiya"). Driven by the real
 * mic/speaker amplitudes; a rolling history of levels is drawn as
 * small rounded bars, smoothed per frame so it feels premium
 * instead of jittery. Flat and dim when voice is off or muted.
 */
export function VoiceWave({ micAmp, speakerAmp, active, muted = false }: VoiceWaveProps) {
  const canvasRef = useRef<HTMLCanvasElement | null>(null);
  const levelsRef = useRef<{ mic: number; speaker: number; active: boolean; muted: boolean }>({
    mic: 0,
    speaker: 0,
    active: false,
    muted: false,
  });
  levelsRef.current = { mic: micAmp, speaker: speakerAmp, active, muted };

  useEffect(() => {
    const canvas = canvasRef.current;
    if (!canvas) return;
    const ctx = canvas.getContext("2d");
    if (!ctx) return;

    const BARS = 18;
    const history = new Array<number>(BARS).fill(0);
    let smoothed = 0;
    let raf = 0;
    let lastPush = 0;

    const draw = (now: number) => {
      raf = requestAnimationFrame(draw);
      const { mic, speaker, active: isActive, muted: isMuted } = levelsRef.current;
      const target = isActive && !isMuted ? Math.min(1, Math.max(mic, speaker * 0.9)) : 0;
      // Ease toward the target so bars glide instead of snapping.
      smoothed += (target - smoothed) * 0.35;
      if (now - lastPush > 55) {
        lastPush = now;
        history.push(smoothed);
        history.shift();
      }

      const { width, height } = canvas;
      ctx.clearRect(0, 0, width, height);
      const accent =
        getComputedStyle(document.documentElement).getPropertyValue("--accent-cyan").trim() ||
        "#38bdf8";
      const barW = width / BARS;
      const mid = height / 2;
      for (let i = 0; i < BARS; i += 1) {
        const level = history[i];
        const h = Math.max(2, level * (height - 2));
        const x = i * barW + barW * 0.22;
        const w = barW * 0.56;
        ctx.globalAlpha = isActive ? 0.35 + 0.65 * (i / BARS) : 0.25;
        ctx.fillStyle = accent;
        ctx.beginPath();
        ctx.roundRect(x, mid - h / 2, w, h, w / 2);
        ctx.fill();
      }
      ctx.globalAlpha = 1;
    };
    raf = requestAnimationFrame(draw);
    return () => cancelAnimationFrame(raf);
  }, []);

  return (
    <canvas
      ref={canvasRef}
      className={`voice-wave ${active ? "is-active" : ""}`}
      width={72}
      height={22}
      aria-hidden="true"
      title={active ? (muted ? "Mic muted" : "Listening") : "Voice off"}
    />
  );
}

import type { AgentState, UiMode } from "../types";

interface JarvisOrbProps {
  mode: UiMode;
  state: AgentState;
  micAmp: number;
  speakerAmp: number;
  onToggle: () => void;
}

const STATE_PALETTE: Record<AgentState, { primary: string; glow: string; label: string }> = {
  idle: { primary: "#64748b", glow: "rgba(100, 116, 139, 0.32)", label: "STANDBY" },
  connecting: { primary: "#a78bfa", glow: "rgba(167, 139, 250, 0.55)", label: "LINKING" },
  listening: { primary: "#10b981", glow: "rgba(16, 185, 129, 0.6)", label: "ONLINE" },
  speaking: { primary: "#38bdf8", glow: "rgba(56, 189, 248, 0.7)", label: "VOCAL" },
  acting: { primary: "#f59e0b", glow: "rgba(245, 158, 11, 0.62)", label: "EXEC" },
  error: { primary: "#ef4444", glow: "rgba(239, 68, 68, 0.58)", label: "FAULT" },
};

const TICK_ANGLES = Array.from({ length: 24 }, (_, i) => i * 15);

export function JarvisOrb({ mode, state, micAmp, speakerAmp, onToggle }: JarvisOrbProps) {
  const active = state !== "idle" && state !== "error";
  const amp = Math.min(1, state === "speaking" ? speakerAmp : micAmp);
  const palette = STATE_PALETTE[state];
  const coreRadius = mode === "jarvis" ? 36 + amp * 10 : 41 + amp * 12;
  const outerRadius = mode === "jarvis" ? 80 + amp * 11 : 66 + amp * 15;

  if (mode === "normal") {
    return (
      <button
        type="button"
        className="orb-button"
        onClick={onToggle}
        title={active ? "Stop Live Session" : "Start Live Session (Ctrl+Alt+G)"}
      >
        <svg width="172" height="172" viewBox="0 0 180 180">
          <defs>
            <radialGradient id="normalOrbGlow" cx="50%" cy="50%" r="50%">
              <stop offset="0%" stopColor={palette.primary} stopOpacity="0.52" />
              <stop offset="70%" stopColor={palette.primary} stopOpacity="0.14" />
              <stop offset="100%" stopColor={palette.primary} stopOpacity="0" />
            </radialGradient>
          </defs>
          <circle cx="90" cy="90" r={outerRadius + 16} fill="url(#normalOrbGlow)" />
          <circle
            cx="90"
            cy="90"
            r={outerRadius}
            fill="#0b1324"
            stroke={palette.primary}
            strokeWidth="2"
            strokeOpacity={active ? 0.92 : 0.45}
          />
          <circle
            cx="90"
            cy="90"
            r={coreRadius + 6}
            fill="none"
            stroke={palette.primary}
            strokeWidth="1"
            strokeOpacity="0.35"
            strokeDasharray="6 6"
          />
          <circle
            cx="90"
            cy="90"
            r={coreRadius}
            fill={palette.primary}
            fillOpacity={active ? 0.92 : 0.72}
          />
          <text
            x="90"
            y="95"
            textAnchor="middle"
            fill="#ffffff"
            fontSize="13"
            fontWeight="700"
            letterSpacing="1.6"
          >
            {active ? "LIVE" : "START"}
          </text>
        </svg>
      </button>
    );
  }

  // JARVIS Arc Reactor HUD
  const bars = Array.from({ length: 20 }, (_, idx) => {
    const centerDist = 1 - Math.abs(idx - 9.5) / 10;
    const wave = active
      ? 8 + centerDist * 8 + Math.abs(Math.sin(idx * 0.65 + amp * 9)) * (10 + amp * 20)
      : 5 + (idx % 4) * 2;
    return Math.min(34, Math.round(wave));
  });

  return (
    <div style={{ display: "flex", flexDirection: "column", alignItems: "center", gap: 8 }}>
      <button
        type="button"
        className="orb-button"
        onClick={onToggle}
        title={active ? "Disengage Neural Link" : "Engage Neural Link (Ctrl+Alt+G)"}
      >
        <svg
          width="222"
          height="222"
          viewBox="0 0 220 220"
          style={{ filter: `drop-shadow(0 0 24px ${palette.glow})` }}
        >
          <defs>
            <radialGradient id="jarvisReactorCore" cx="50%" cy="50%" r="50%">
              <stop offset="0%" stopColor="#ffffff" stopOpacity="0.98" />
              <stop offset="42%" stopColor={palette.primary} stopOpacity="0.92" />
              <stop offset="100%" stopColor={palette.primary} stopOpacity="0.06" />
            </radialGradient>
          </defs>

          {/* Radial HUD degree ticks */}
          <g className={active ? "ring-spin-cw" : ""}>
            {TICK_ANGLES.map((deg) => (
              <line
                key={deg}
                x1="110"
                y1="6"
                x2="110"
                y2={deg % 45 === 0 ? "14" : "10"}
                stroke={palette.primary}
                strokeOpacity={deg % 45 === 0 ? "0.7" : "0.32"}
                strokeWidth={deg % 45 === 0 ? "1.8" : "1"}
                transform={`rotate(${deg} 110 110)`}
              />
            ))}
            <circle
              cx="110"
              cy="110"
              r="94"
              fill="none"
              stroke={palette.primary}
              strokeOpacity="0.35"
              strokeWidth="1.5"
              strokeDasharray="20 8 4 8"
            />
          </g>

          {/* Counter-rotating arc reactor ring */}
          <g className={active ? "ring-spin-ccw" : ""}>
            <circle
              cx="110"
              cy="110"
              r={outerRadius - 2}
              fill="rgba(6, 12, 24, 0.86)"
              stroke={palette.primary}
              strokeWidth="3"
              strokeDasharray="26 9"
              strokeOpacity="0.86"
            />
          </g>

          {/* Inner fast rotor */}
          <g className={active ? "ring-spin-fast" : ""}>
            <circle
              cx="110"
              cy="110"
              r="57"
              fill="none"
              stroke="#67e8f9"
              strokeWidth="2"
              strokeDasharray="10 10"
              strokeOpacity="0.72"
            />
          </g>

          {/* Core */}
          <circle cx="110" cy="110" r={coreRadius} fill="url(#jarvisReactorCore)" />
          <circle
            cx="110"
            cy="110"
            r={coreRadius - 4}
            fill="none"
            stroke="#e0f2fe"
            strokeOpacity="0.55"
            strokeWidth="1"
          />

          <text
            x="110"
            y="108"
            textAnchor="middle"
            fill="#ffffff"
            fontSize="11.5"
            fontWeight="700"
            fontFamily="Consolas, monospace"
            letterSpacing="2"
          >
            {active ? "ROSE LIVE" : "ENGAGE"}
          </text>
          <text
            x="110"
            y="123"
            textAnchor="middle"
            fill="#cffafe"
            fontSize="8.5"
            fontFamily="Consolas, monospace"
            letterSpacing="1.6"
          >
            {palette.label}
          </text>
        </svg>
      </button>

      {/* Audio Waveform */}
      <div className="waveform" aria-hidden="true">
        {bars.map((h, i) => (
          <div
            key={i}
            className="wave-bar"
            style={{
              height: `${h}px`,
              background:
                state === "acting"
                  ? "linear-gradient(180deg, #fcd34d, #d97706)"
                  : state === "listening"
                  ? "linear-gradient(180deg, #6ee7b7, #059669)"
                  : "linear-gradient(180deg, #67e8f9, #0284c7)",
            }}
          />
        ))}
      </div>
    </div>
  );
}

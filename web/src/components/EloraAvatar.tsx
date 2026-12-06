import { useEffect, useRef } from "react";
import type { AgentState } from "../types";

interface EloraAvatarApi {
  setMode?: (mode: "idle" | "listen" | "talk" | "nap") => void;
  setMouth?: (value: number | null) => void;
  summon?: (show?: boolean) => void;
}

interface EloraAvatarProps {
  state: AgentState;
  speakerAmp: number;
  activeWorkers?: number;
  size?: number;
  interactive?: boolean;
}

const AVATAR_SRC =
  (window.location.port === "5173" ? "http://127.0.0.1:8765" : "") +
  "/avatar-2d/Elora.html?transparent=1";

export function EloraAvatar({
  state,
  speakerAmp,
  activeWorkers = 0,
  size = 188,
  interactive = true,
}: EloraAvatarProps) {
  const frameRef = useRef<HTMLIFrameElement | null>(null);

  const getApi = (): EloraAvatarApi | null => {
    try {
      const w = frameRef.current?.contentWindow as (Window & { eloraAvatar?: EloraAvatarApi }) | null;
      return w?.eloraAvatar || null;
    } catch {
      return null;
    }
  };

  useEffect(() => {
    const api = getApi();
    if (!api?.setMode) return;
    const targetMode: "idle" | "listen" | "talk" | "nap" =
      state === "speaking"
        ? "talk"
        : state === "listening" || state === "connecting" || state === "acting"
        ? "listen"
        : "idle";
    api.setMode(targetMode);
  }, [state]);

  useEffect(() => {
    const api = getApi();
    if (!api?.setMouth) return;
    if (state === "speaking") {
      api.setMouth(Math.min(1, Math.max(0.08, speakerAmp * 1.8)));
    } else {
      api.setMouth(0);
    }
  }, [state, speakerAmp]);

  useEffect(() => {
    const api = getApi();
    if (!api?.summon) return;
    api.summon(activeWorkers > 0);
  }, [activeWorkers]);

  const ringClass =
    state === "speaking"
      ? "is-speaking"
      : state === "acting"
      ? "is-acting"
      : state !== "idle" && state !== "error"
      ? "is-live"
      : "";

  return (
    <div
      className={`elora-avatar-shell ${ringClass}`}
      style={{ width: size, height: size }}
      title="Elora 2D Interactive Avatar (tap to summon helpers)"
    >
      <iframe
        ref={frameRef}
        src={AVATAR_SRC}
        allowTransparency
        title="Elora 2D Companion"
        onLoad={() => {
          const api = getApi();
          if (!api) return;
          api.setMode?.(
            state === "speaking"
              ? "talk"
              : state === "listening" || state === "connecting" || state === "acting"
              ? "listen"
              : "idle"
          );
          if (activeWorkers > 0) api.summon?.(true);
        }}
        style={{
          width: "100%",
          height: "100%",
          border: "none",
          background: "transparent",
          pointerEvents: interactive ? "auto" : "none",
        }}
      />
    </div>
  );
}

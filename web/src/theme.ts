import { useCallback, useEffect, useState } from "react";

/**
 * Theme system for the redesigned dashboard (11 Dec 2026).
 * Dark Mode (true black) is the default for fresh users; the other
 * four themes come from the approved mockup. The choice persists in
 * localStorage. The sidebar moon button toggles Dark on/off and
 * returns to whichever theme was active before.
 */
export type ThemeId = "dark" | "rose-glass" | "midnight-blue" | "emerald-night" | "pearl-light";

export interface ThemeInfo {
  id: ThemeId;
  label: string;
  description: string;
  swatch: string;
}

export const THEMES: ThemeInfo[] = [
  { id: "dark", label: "Dark Mode", description: "True black, easy on the eyes", swatch: "#000000" },
  { id: "rose-glass", label: "Rose Glass", description: "Pink and violet glass", swatch: "#a21caf" },
  { id: "midnight-blue", label: "Midnight Blue", description: "Deep blue glass", swatch: "#1d4ed8" },
  { id: "emerald-night", label: "Emerald Night", description: "Dark green glass", swatch: "#059669" },
  { id: "pearl-light", label: "Pearl Light", description: "Bright and clean", swatch: "#f1f5f9" },
];

const THEME_KEY = "rose_theme";
const PREV_THEME_KEY = "rose_theme_before_dark";
export const DEFAULT_THEME: ThemeId = "dark";

function isThemeId(value: string | null): value is ThemeId {
  return THEMES.some((t) => t.id === value);
}

export function initialTheme(): ThemeId {
  const saved = window.localStorage.getItem(THEME_KEY);
  return isThemeId(saved) ? saved : DEFAULT_THEME;
}

export function applyTheme(theme: ThemeId) {
  document.documentElement.setAttribute("data-theme", theme);
  window.localStorage.setItem(THEME_KEY, theme);
}

export function useTheme() {
  const [theme, setThemeState] = useState<ThemeId>(() => initialTheme());

  useEffect(() => {
    applyTheme(theme);
  }, [theme]);

  const setTheme = useCallback((next: ThemeId) => {
    if (next !== "dark") {
      window.localStorage.setItem(PREV_THEME_KEY, next);
    }
    setThemeState(next);
  }, []);

  const toggleDark = useCallback(() => {
    setThemeState((current) => {
      if (current === "dark") {
        const prev = window.localStorage.getItem(PREV_THEME_KEY);
        return isThemeId(prev) && prev !== "dark" ? prev : "rose-glass";
      }
      window.localStorage.setItem(PREV_THEME_KEY, current);
      return "dark";
    });
  }, []);

  return { theme, setTheme, toggleDark };
}

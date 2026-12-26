import { useEffect, useState } from "react";
import { applyThemePreference, loadThemePreference, type ThemePreference } from "../lib/theme";

const ORDER: ThemePreference[] = ["system", "light", "dark"];
const LABELS: Record<ThemePreference, string> = {
  system: "Theme: Auto",
  light: "Theme: Light",
  dark: "Theme: Dark",
};

export function ThemeToggle() {
  const [pref, setPref] = useState<ThemePreference>(() => loadThemePreference());

  useEffect(() => {
    applyThemePreference(pref);
    if (pref !== "system" || typeof window.matchMedia !== "function") {
      return;
    }
    const media = window.matchMedia("(prefers-color-scheme: dark)");
    const listener = () => applyThemePreference("system");
    media.addEventListener?.("change", listener);
    return () => media.removeEventListener?.("change", listener);
  }, [pref]);

  const cycle = () => {
    const idx = ORDER.indexOf(pref);
    const next = ORDER[(idx + 1) % ORDER.length];
    setPref(next);
  };

  return (
    <button
      type="button"
      onClick={cycle}
      aria-label={`Switch color theme (currently ${pref})`}
      className="rounded-lg border border-slate-300 bg-white px-2.5 py-1.5 text-xs font-medium text-slate-800 hover:bg-slate-100 dark:border-slate-700 dark:bg-slate-900 dark:text-slate-200 dark:hover:bg-slate-800"
    >
      {LABELS[pref]}
    </button>
  );
}

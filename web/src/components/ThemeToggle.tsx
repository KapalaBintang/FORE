import { useEffect, useState } from "react";
import { applyThemePreference, loadThemePreference, type ThemePreference } from "../lib/theme";

const ORDER: ThemePreference[] = ["system", "light", "dark"];
const LABELS: Record<ThemePreference, string> = {
  system: "Auto",
  light: "Light",
  dark: "Dark",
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
      className="rounded-full border border-black/15 bg-white px-3 py-1.5 text-xs font-medium text-[#0A0A0A] transition hover:border-[#E8651A] hover:text-[#E8651A] dark:border-white/20 dark:bg-[#141414] dark:text-white dark:hover:border-[#E8651A] dark:hover:text-[#E8651A]"
    >
      {LABELS[pref]}
    </button>
  );
}

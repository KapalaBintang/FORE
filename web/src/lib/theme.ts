export type ThemePreference = "system" | "light" | "dark";

const THEME_STORAGE_KEY = "ura_theme_pref_v1";

export function loadThemePreference(): ThemePreference {
  try {
    const raw = window.localStorage.getItem(THEME_STORAGE_KEY);
    if (raw === "light" || raw === "dark" || raw === "system") {
      return raw;
    }
  } catch {
    // Ignore storage unavailability
  }
  return "system";
}

export function applyThemePreference(pref: ThemePreference): void {
  try {
    window.localStorage.setItem(THEME_STORAGE_KEY, pref);
  } catch {
    // Ignore storage unavailability
  }
  const prefersDark =
    typeof window !== "undefined" &&
    typeof window.matchMedia === "function" &&
    window.matchMedia("(prefers-color-scheme: dark)").matches;
  const shouldBeDark = pref === "dark" || (pref === "system" && prefersDark);
  document.documentElement.classList.toggle("dark", shouldBeDark);
}

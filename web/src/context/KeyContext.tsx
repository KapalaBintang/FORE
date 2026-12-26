import { createContext, useCallback, useContext, useMemo, useState, type ReactNode } from "react";
import {
  clearAllStoredKeys,
  defaultKeySettings,
  loadPersistedKeySettings,
  persistKeySettings,
  toRequestHeaders,
  type KeySettingsState,
  type KeyStorageMode,
} from "../lib/keyStore";
import type { BYOKRequestHeaders } from "../types/api";

interface KeyContextValue {
  settings: KeySettingsState;
  hasApiKey: boolean;
  hasGithubToken: boolean;
  updateSettings: (patch: Partial<KeySettingsState>) => void;
  setStorageMode: (mode: KeyStorageMode) => void;
  clearKeys: () => void;
  getRequestHeaders: (opts?: { selfHost?: boolean }) => BYOKRequestHeaders;
}

const KeyContext = createContext<KeyContextValue | null>(null);

export function KeyProvider({ children }: { children: ReactNode }) {
  const [settings, setSettings] = useState<KeySettingsState>(() => loadPersistedKeySettings());

  const updateSettings = useCallback((patch: Partial<KeySettingsState>) => {
    setSettings((prev) => {
      const next: KeySettingsState = { ...prev, ...patch };
      persistKeySettings(next);
      return next;
    });
  }, []);

  const setStorageMode = useCallback((mode: KeyStorageMode) => {
    setSettings((prev) => {
      const next: KeySettingsState = { ...prev, storageMode: mode };
      persistKeySettings(next);
      return next;
    });
  }, []);

  const clearKeys = useCallback(() => {
    clearAllStoredKeys();
    setSettings(defaultKeySettings());
  }, []);

  const getRequestHeaders = useCallback(
    (opts?: { selfHost?: boolean }) => toRequestHeaders(settings, opts),
    [settings],
  );

  const value = useMemo<KeyContextValue>(
    () => ({
      settings,
      hasApiKey: settings.apiKey.trim().length > 0,
      hasGithubToken: settings.githubToken.trim().length > 0,
      updateSettings,
      setStorageMode,
      clearKeys,
      getRequestHeaders,
    }),
    [settings, updateSettings, setStorageMode, clearKeys, getRequestHeaders],
  );

  return <KeyContext.Provider value={value}>{children}</KeyContext.Provider>;
}

export function useKeySettings(): KeyContextValue {
  const ctx = useContext(KeyContext);
  if (!ctx) {
    throw new Error("useKeySettings must be used inside KeyProvider");
  }
  return ctx;
}

import type { ReactNode } from "react";
import { Link, NavLink } from "react-router-dom";
import { useKeySettings } from "../context/KeyContext";
import { ThemeToggle } from "./ThemeToggle";

const NAV_ITEMS = [
  { to: "/", label: "Check", end: true },
  { to: "/gallery", label: "Gallery", end: false },
  { to: "/settings", label: "Settings", end: false },
  { to: "/trust", label: "Key Privacy", end: false },
];

export function Layout({ children }: { children: ReactNode }) {
  const { hasApiKey, settings } = useKeySettings();

  return (
    <div className="flex min-h-screen flex-col bg-slate-50 text-slate-900 dark:bg-slate-950 dark:text-slate-100">
      <a
        href="#main-content"
        className="sr-only focus:not-sr-only focus:fixed focus:left-3 focus:top-3 focus:z-50 focus:rounded-lg focus:bg-sky-700 focus:px-3 py-2 focus:text-sm focus:font-semibold focus:text-white"
      >
        Skip to main content
      </a>

      <header className="border-b border-slate-200 bg-white/95 backdrop-blur-xs dark:border-slate-800 dark:bg-slate-900/95">
        <div className="mx-auto flex max-w-6xl flex-wrap items-center justify-between gap-3 px-4 py-3 sm:px-6">
          <Link
            to="/"
            className="flex items-center gap-2 font-semibold tracking-tight text-slate-900 dark:text-slate-100"
          >
            <span
              aria-hidden="true"
              className="inline-flex h-7 w-7 items-center justify-center rounded-md bg-slate-900 text-xs font-bold text-sky-400 dark:bg-sky-500/20 dark:text-sky-300"
            >
              UR
            </span>
            <span>Upgrade Risk Analyst</span>
          </Link>

          <nav aria-label="Primary navigation" className="flex flex-wrap items-center gap-1 sm:gap-2">
            {NAV_ITEMS.map((item) => (
              <NavLink
                key={item.to}
                to={item.to}
                end={item.end}
                className={({ isActive }) =>
                  `rounded-lg px-3 py-1.5 text-sm font-medium transition ${
                    isActive
                      ? "bg-sky-100 text-sky-900 dark:bg-sky-950 dark:text-sky-200"
                      : "text-slate-700 hover:bg-slate-100 hover:text-slate-900 dark:text-slate-300 dark:hover:bg-slate-800 dark:hover:text-white"
                  }`
                }
              >
                {item.label}
              </NavLink>
            ))}
          </nav>

          <div className="flex items-center gap-2">
            <Link
              to="/settings"
              className={`rounded-full border px-2.5 py-1 text-xs font-medium ${
                hasApiKey
                  ? "border-emerald-300 bg-emerald-50 text-emerald-900 dark:border-emerald-800 dark:bg-emerald-950/70 dark:text-emerald-200"
                  : "border-slate-300 bg-slate-100 text-slate-700 dark:border-slate-700 dark:bg-slate-800 dark:text-slate-300"
              }`}
              title="Manage API key settings"
            >
              {hasApiKey ? `BYOK: ${settings.provider}` : "Signals-only (no key)"}
            </Link>
            <ThemeToggle />
          </div>
        </div>
      </header>

      <main id="main-content" className="mx-auto w-full max-w-6xl flex-1 px-4 py-6 sm:px-6 sm:py-8">
        {children}
      </main>

      <footer className="border-t border-slate-200 bg-white py-5 text-xs text-slate-600 dark:border-slate-800 dark:bg-slate-900 dark:text-slate-400">
        <div className="mx-auto flex max-w-6xl flex-wrap items-center justify-between gap-3 px-4 sm:px-6">
          <p>
            Upgrade Risk Analyst — Read-only cited upgrade risk analysis for Python packages. No
            analytics, no third-party scripts.
          </p>
          <div className="flex items-center gap-4">
            <Link to="/gallery" className="hover:underline">
              Gallery
            </Link>
            <Link to="/settings" className="hover:underline">
              BYOK Settings
            </Link>
            <Link to="/trust" className="hover:underline">
              How your key is handled
            </Link>
          </div>
        </div>
      </footer>
    </div>
  );
}

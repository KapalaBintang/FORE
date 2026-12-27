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
    <div className="flex min-h-screen flex-col bg-[#FAF9F6] text-[#0A0A0A] dark:bg-[#0A0A0A] dark:text-white">
      <a
        href="#main-content"
        className="sr-only focus:not-sr-only focus:fixed focus:left-3 focus:top-3 focus:z-50 focus:rounded-full focus:bg-[#E8651A] focus:px-4 focus:py-2 focus:text-sm focus:font-semibold focus:text-white"
      >
        Skip to main content
      </a>

      <header className="sticky top-0 z-30 border-b border-black/8 bg-[#FAF9F6]/90 backdrop-blur-md dark:border-white/10 dark:bg-[#0A0A0A]/90">
        <div className="mx-auto flex max-w-6xl flex-wrap items-center justify-between gap-3 px-4 py-3.5 sm:px-6">
          {/* Mindly-inspired clean wordmark with #E8651A flame spark */}
          <Link
            to="/"
            className="flex items-center gap-2 text-lg font-bold tracking-tight text-[#0A0A0A] dark:text-white"
          >
            <span
              aria-hidden="true"
              className="inline-flex h-7 w-7 items-center justify-center rounded-full bg-[#0A0A0A] text-[#E8651A] dark:bg-white dark:text-[#0A0A0A]"
            >
              <svg viewBox="0 0 20 20" className="h-4 w-4" fill="none">
                <path
                  d="M10 2.5C11.8 5 14 6.7 14 9.3C14 11.5 12.2 13 10 13C7.8 13 6 11.5 6 9.3C6 7.5 7.2 6.2 8.1 5.3C8.1 6.5 8.8 7.2 9.4 7.4C9.2 5.7 9.4 4 10 2.5Z"
                  fill="#E8651A"
                />
                <path d="M8.5 13.8H11.5L11 18H9L8.5 13.8Z" fill="currentColor" />
              </svg>
            </span>
            <span>
              FORE<span className="text-[#E8651A]">°</span>
            </span>
          </Link>

          {/* Centered Floating Pill Nav (Mindly style) */}
          <nav
            aria-label="Primary navigation"
            className="flex flex-wrap items-center gap-1 rounded-full border border-black/10 bg-white/85 p-1 shadow-xs dark:border-white/12 dark:bg-[#141414]/90"
          >
            {NAV_ITEMS.map((item) => (
              <NavLink
                key={item.to}
                to={item.to}
                end={item.end}
                className={({ isActive }) =>
                  `rounded-full px-3.5 py-1.5 text-xs font-medium transition sm:text-sm ${
                    isActive
                      ? "bg-[#0A0A0A] text-white shadow-xs dark:bg-white dark:text-[#0A0A0A]"
                      : "text-black/70 hover:text-[#0A0A0A] dark:text-white/70 dark:hover:text-white"
                  }`
                }
              >
                {item.label}
              </NavLink>
            ))}
          </nav>

          {/* Right Status Pill + Theme Toggle */}
          <div className="flex items-center gap-2">
            <Link
              to="/settings"
              className={`rounded-full px-3.5 py-1.5 text-xs font-medium transition ${
                hasApiKey
                  ? "bg-[#E8651A] text-white hover:bg-[#C85210]"
                  : "bg-[#0A0A0A] text-white hover:bg-[#E8651A] dark:bg-white dark:text-[#0A0A0A] dark:hover:bg-[#E8651A] dark:hover:text-white"
              }`}
              title="Manage API key settings"
            >
              {hasApiKey ? `BYOK: ${settings.provider}` : "Signals-only (no key)"}
            </Link>
            <ThemeToggle />
          </div>
        </div>
      </header>

      <main id="main-content" className="mx-auto w-full max-w-6xl flex-1 px-4 py-6 sm:px-6 sm:py-10">
        {children}
      </main>

      <footer className="border-t border-black/8 bg-white py-6 text-xs text-black/60 dark:border-white/10 dark:bg-[#0D0D0D] dark:text-white/60">
        <div className="mx-auto flex max-w-6xl flex-wrap items-center justify-between gap-3 px-4 sm:px-6">
          <p className="flex items-center gap-2">
            <span className="inline-block h-2 w-2 rounded-full bg-[#E8651A]" aria-hidden="true" />
            <span>
              FORE — Upgrade Risk Analyst. Read-only cited analysis for Python packages. No
              analytics, no third-party scripts.
            </span>
          </p>
          <div className="flex items-center gap-4 font-medium text-[#0A0A0A] dark:text-white">
            <Link to="/gallery" className="hover:text-[#E8651A]">
              Gallery
            </Link>
            <Link to="/settings" className="hover:text-[#E8651A]">
              BYOK Settings
            </Link>
            <Link to="/trust" className="hover:text-[#E8651A]">
              How your key is handled
            </Link>
          </div>
        </div>
      </footer>
    </div>
  );
}

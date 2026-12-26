import type { Verdict } from "../types/api";

interface VerdictBadgeProps {
  verdict: Verdict;
  mode?: string;
  size?: "sm" | "md";
}

const STYLES: Record<Verdict, string> = {
  high: "border-red-300 bg-red-100 text-red-900 dark:border-red-800 dark:bg-red-950/80 dark:text-red-200",
  medium:
    "border-amber-300 bg-amber-100 text-amber-950 dark:border-amber-800 dark:bg-amber-950/80 dark:text-amber-200",
  low: "border-emerald-300 bg-emerald-100 text-emerald-900 dark:border-emerald-800 dark:bg-emerald-950/80 dark:text-emerald-200",
  unknown:
    "border-slate-300 bg-slate-100 text-slate-800 dark:border-slate-700 dark:bg-slate-800 dark:text-slate-200",
};

export function VerdictBadge({ verdict, mode, size = "sm" }: VerdictBadgeProps) {
  const padding = size === "md" ? "px-3 py-1 text-sm" : "px-2 py-0.5 text-xs";
  const isSignalsOnly = mode === "signals-only";
  return (
    <span
      className={`inline-flex items-center gap-1.5 rounded-full border font-semibold uppercase tracking-wide ${padding} ${
        STYLES[verdict] ?? STYLES.unknown
      }`}
    >
      <span>{verdict}</span>
      {isSignalsOnly && (
        <span className="font-normal normal-case opacity-85">· signals-only</span>
      )}
    </span>
  );
}

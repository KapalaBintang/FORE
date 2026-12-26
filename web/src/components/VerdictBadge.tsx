import type { Verdict } from "../types/api";

interface VerdictBadgeProps {
  verdict: Verdict;
  mode?: string;
  size?: "sm" | "md";
}

const STYLES: Record<Verdict, string> = {
  high: "border-[#E8651A] bg-[#E8651A] text-white",
  medium:
    "border-[#E8651A] bg-[#E8651A]/12 text-[#0A0A0A] dark:bg-[#E8651A]/20 dark:text-white",
  low: "border-black/20 bg-white text-[#0A0A0A] dark:border-white/25 dark:bg-[#161616] dark:text-white",
  unknown:
    "border-black/15 bg-black/5 text-black/80 dark:border-white/20 dark:bg-white/10 dark:text-white/85",
};

export function VerdictBadge({ verdict, mode, size = "sm" }: VerdictBadgeProps) {
  const padding = size === "md" ? "px-3.5 py-1 text-sm" : "px-2.5 py-0.5 text-xs";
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

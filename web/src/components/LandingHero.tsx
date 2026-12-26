import gsap from "gsap";
import { useEffect, useRef } from "react";
import { Link } from "react-router-dom";
import { PrometheusTorch } from "./PrometheusTorch";

interface LandingHeroProps {
  onStartCheck: () => void;
  galleryCount?: number;
}

export function LandingHero({ onStartCheck, galleryCount = 16 }: LandingHeroProps) {
  const heroRef = useRef<HTMLElement | null>(null);

  useEffect(() => {
    const el = heroRef.current;
    if (!el) {
      return;
    }
    const reducedMotion =
      typeof window !== "undefined" &&
      typeof window.matchMedia === "function" &&
      window.matchMedia("(prefers-reduced-motion: reduce)").matches;
    if (reducedMotion) {
      return;
    }

    const ctx = gsap.context(() => {
      const tl = gsap.timeline({ defaults: { ease: "power3.out" } });
      tl.from(".hero-headline-line", {
        y: 28,
        opacity: 0,
        duration: 0.7,
        stagger: 0.12,
      })
        .from(
          ".hero-subtitle",
          {
            y: 16,
            opacity: 0,
            duration: 0.55,
          },
          "-=0.4",
        )
        .from(
          ".hero-cta",
          {
            y: 14,
            opacity: 0,
            duration: 0.5,
            stagger: 0.08,
          },
          "-=0.35",
        )
        .from(
          ".hero-torch-wrap",
          {
            y: 26,
            scale: 0.94,
            opacity: 0,
            duration: 0.75,
          },
          "-=0.4",
        )
        .from(
          ".hero-float-card",
          {
            y: 20,
            opacity: 0,
            duration: 0.6,
            stagger: 0.09,
          },
          "-=0.45",
        );

      // Gentle ambient float on orbiting cards
      gsap.to(".hero-float-left", {
        y: -8,
        rotation: -4.5,
        duration: 3.1,
        repeat: -1,
        yoyo: true,
        ease: "sine.inOut",
      });
      gsap.to(".hero-float-right", {
        y: -9,
        rotation: 4.5,
        duration: 3.4,
        repeat: -1,
        yoyo: true,
        ease: "sine.inOut",
        delay: 0.35,
      });
      gsap.to(".hero-chip-card", {
        y: (i: number) => (i % 2 === 0 ? -6 : 6),
        duration: (i: number) => 2.6 + i * 0.35,
        repeat: -1,
        yoyo: true,
        ease: "sine.inOut",
      });

      // Continuous rotation on circular editorial stamp
      gsap.to(".hero-stamp-ring", {
        rotation: 360,
        transformOrigin: "50% 50%",
        duration: 24,
        repeat: -1,
        ease: "none",
      });
    }, heroRef);

    return () => ctx.revert();
  }, []);

  return (
    <section
      ref={heroRef}
      aria-labelledby="landing-hero-heading"
      className="relative overflow-hidden rounded-3xl border border-black/10 bg-[#FAF9F6] px-5 pb-12 pt-10 sm:px-10 sm:pb-16 sm:pt-14 dark:border-white/12 dark:bg-[#0D0D0D]"
    >
      {/* Rotating circular editorial stamp (top-right, Mindly style) */}
      <div
        aria-hidden="true"
        className="pointer-events-none absolute right-6 top-8 hidden h-24 w-24 items-center justify-center md:flex"
      >
        <svg viewBox="0 0 100 100" className="h-24 w-24 text-[#0A0A0A] dark:text-white">
          <defs>
            <path
              id="foreStampCircle"
              d="M 50,50 m -36,0 a 36,36 0 1,1 72,0 a 36,36 0 1,1 -72,0"
            />
          </defs>
          <g className="hero-stamp-ring">
            <text
              fill="currentColor"
              fontSize="7.4"
              fontWeight="600"
              letterSpacing="2.4"
              opacity="0.72"
            >
              <textPath href="#foreStampCircle" startOffset="0%">
                FORETHOUGHT · CITED EVIDENCE · ZERO GUESSING ·
              </textPath>
            </text>
          </g>
          <path
            d="M50 41L52.2 47.8L59 50L52.2 52.2L50 59L47.8 52.2L41 50L47.8 47.8L50 41Z"
            fill="#E8651A"
          />
        </svg>
      </div>

      {/* Centered Editorial Headline & CTAs */}
      <div className="relative z-10 mx-auto max-w-3xl text-center">
        <div className="hero-headline-line mb-4 inline-flex items-center gap-2 rounded-full border border-black/12 bg-white px-3.5 py-1 text-xs font-medium text-black/80 shadow-xs dark:border-white/15 dark:bg-[#161616] dark:text-white/85">
          <span className="h-2 w-2 rounded-full bg-[#E8651A]" aria-hidden="true" />
          <span>FORE · Python Upgrade Risk Analyst</span>
        </div>

        <h1
          id="landing-hero-heading"
          className="font-editorial text-5xl leading-[1.03] font-normal text-[#0A0A0A] sm:text-6xl md:text-7xl dark:text-white"
        >
          <span className="hero-headline-line block">See what breaks</span>
          <span className="hero-headline-line block italic">
            before you upgrade<span className="text-[#E8651A]">.</span>
          </span>
        </h1>

        <p className="hero-subtitle mx-auto mt-5 max-w-xl text-sm leading-relaxed text-black/65 sm:text-base dark:text-white/65">
          FORE gathers PyPI metadata, AST public API diffs, changelogs, merged PRs, and
          post-release issues — delivering cited Python upgrade risk reports without guessing.
        </p>

        <div className="mt-7 flex flex-wrap items-center justify-center gap-3">
          <button
            type="button"
            onClick={onStartCheck}
            className="hero-cta inline-flex items-center gap-2 rounded-full bg-[#0A0A0A] px-6 py-3 text-sm font-medium text-white shadow-sm transition hover:bg-[#E8651A] dark:bg-white dark:text-[#0A0A0A] dark:hover:bg-[#E8651A] dark:hover:text-white"
          >
            <span>Check a package</span>
            <span aria-hidden="true">-&gt;</span>
          </button>
          <Link
            to="/gallery"
            className="hero-cta inline-flex items-center gap-2 rounded-full border border-black/15 bg-white px-6 py-3 text-sm font-medium text-[#0A0A0A] shadow-xs transition hover:border-[#E8651A] hover:text-[#E8651A] dark:border-white/20 dark:bg-[#141414] dark:text-white dark:hover:border-[#E8651A] dark:hover:text-[#E8651A]"
          >
            <span className="inline-block h-2 w-2 rounded-full bg-[#E8651A]" aria-hidden="true" />
            <span>Browse gallery</span>
          </Link>
        </div>
      </div>

      {/* Editorial Visual Stage: Prometheus Torch + Floating Cards + Hairline SVG Connectors */}
      <div className="relative mx-auto mt-10 max-w-5xl pt-2 sm:mt-12">
        {/* Delicate hairline curves connecting floating cards to the torch */}
        <svg
          aria-hidden="true"
          viewBox="0 0 960 320"
          fill="none"
          className="pointer-events-none absolute inset-0 hidden h-full w-full text-black/18 lg:block dark:text-white/18"
        >
          <path d="M140 165 C 140 250, 290 270, 390 230" stroke="currentColor" strokeWidth="1" />
          <path d="M820 185 C 820 265, 670 278, 570 232" stroke="currentColor" strokeWidth="1" />
          <path
            d="M285 95 C 345 105, 395 115, 430 130"
            stroke="#E8651A"
            strokeWidth="1"
            strokeDasharray="3 4"
            opacity="0.65"
          />
          <path
            d="M675 100 C 615 110, 565 118, 530 130"
            stroke="#E8651A"
            strokeWidth="1"
            strokeDasharray="3 4"
            opacity="0.65"
          />
        </svg>

        <div className="relative grid items-center gap-6 lg:grid-cols-12">
          {/* Outer Left Tilted Card */}
          <div className="hero-float-card hero-float-left order-2 -rotate-2 rounded-2xl border border-black/10 bg-white p-5 shadow-md lg:order-1 lg:col-span-3 lg:-rotate-3 dark:border-white/12 dark:bg-[#141414]">
            <div className="inline-flex h-8 w-8 items-center justify-center rounded-lg bg-[#0A0A0A] font-mono text-xs font-bold text-[#E8651A] dark:bg-white dark:text-[#0A0A0A]">
              AST
            </div>
            <h2 className="mt-3 text-sm font-semibold text-[#0A0A0A] dark:text-white">
              Deterministic Signals First
            </h2>
            <p className="mt-1 text-xs leading-relaxed text-black/65 dark:text-white/65">
              PyPI metadata diffs and Python AST public API inspection run with zero LLM calls and
              zero API key required.
            </p>
          </div>

          {/* Center Stage: Torch + Orbiting Micro-Cards */}
          <div className="relative order-1 flex flex-col items-center justify-center lg:order-2 lg:col-span-6">
            {/* Inner Orbiting Micro-Cards (desktop) */}
            <div className="hero-float-card hero-chip-card pointer-events-none absolute -left-2 top-6 z-20 hidden rounded-xl border border-black/10 bg-white/95 px-3 py-2 shadow-sm backdrop-blur-xs sm:block dark:border-white/15 dark:bg-[#161616]/95">
              <div className="flex items-center gap-2">
                <span className="rounded bg-[#E8651A] px-1.5 py-0.5 font-mono text-[10px] font-bold text-white">
                  HIGH
                </span>
                <span className="font-mono text-xs font-semibold text-[#0A0A0A] dark:text-white">
                  httpx 0.27 -&gt; 0.28
                </span>
              </div>
              <p className="mt-0.5 text-[11px] text-black/60 dark:text-white/60">
                proxies removed · cited PR #3305
              </p>
            </div>

            <div className="hero-float-card hero-chip-card pointer-events-none absolute -right-2 top-10 z-20 hidden rounded-xl border border-black/10 bg-white/95 px-3 py-2 shadow-sm backdrop-blur-xs sm:block dark:border-white/15 dark:bg-[#161616]/95">
              <div className="flex items-center gap-1.5">
                <span className="h-2 w-2 rounded-full bg-[#E8651A]" />
                <span className="text-xs font-semibold text-[#0A0A0A] dark:text-white">
                  BYOK RAM-only
                </span>
              </div>
              <p className="mt-0.5 text-[11px] text-black/60 dark:text-white/60">
                Headers only · never stored
              </p>
            </div>

            <div className="hero-float-card hero-chip-card pointer-events-none absolute -left-1 bottom-8 z-20 hidden rounded-xl border border-black/10 bg-white/95 px-3 py-2 shadow-sm backdrop-blur-xs sm:block dark:border-white/15 dark:bg-[#161616]/95">
              <div className="font-mono text-xs font-semibold text-[#0A0A0A] dark:text-white">
                Impact AST Scan
              </div>
              <p className="mt-0.5 text-[11px] text-black/60 dark:text-white/60">
                Affects you vs no usage found
              </p>
            </div>

            <div className="hero-float-card hero-chip-card pointer-events-none absolute -right-1 bottom-6 z-20 hidden rounded-xl border border-black/10 bg-white/95 px-3 py-2 shadow-sm backdrop-blur-xs sm:block dark:border-white/15 dark:bg-[#161616]/95">
              <div className="font-mono text-xs font-semibold text-[#0A0A0A] dark:text-white">
                MCP · 11 Tools
              </div>
              <p className="mt-0.5 text-[11px] text-black/60 dark:text-white/60">
                Read-only · skill mode ready
              </p>
            </div>

            <div className="hero-torch-wrap relative flex items-center justify-center">
              <PrometheusTorch className="h-64 w-56 text-[#0A0A0A] sm:h-72 sm:w-64 dark:text-white" />
            </div>
          </div>

          {/* Outer Right Tilted Card */}
          <div className="hero-float-card hero-float-right order-3 rotate-2 rounded-2xl border border-black/10 bg-white p-5 shadow-md lg:col-span-3 lg:rotate-3 dark:border-white/12 dark:bg-[#141414]">
            <div className="flex items-center gap-1.5">
              <span className="inline-flex h-6 w-6 items-center justify-center rounded-full bg-[#E8651A] text-[11px] font-bold text-white">
                1
              </span>
              <span className="inline-flex h-6 w-6 items-center justify-center rounded-full bg-[#0A0A0A] text-[11px] font-bold text-white dark:bg-white dark:text-[#0A0A0A]">
                2
              </span>
              <span className="inline-flex h-6 w-6 items-center justify-center rounded-full border border-black/20 text-[11px] font-bold text-[#0A0A0A] dark:border-white/25 dark:text-white">
                +
              </span>
            </div>
            <h2 className="mt-3 text-sm font-semibold text-[#0A0A0A] dark:text-white">
              Cited &amp; Coverage-Honest
            </h2>
            <p className="mt-1 text-xs leading-relaxed text-black/65 dark:text-white/65">
              Every finding links directly to PyPI, GitHub releases, PRs, or issues. Thin coverage
              stays <code>unknown</code> — never guessed safe.
            </p>
          </div>
        </div>
      </div>

      {/* Bottom factual strip (no invented stats) */}
      <div className="relative z-10 mt-10 flex flex-wrap items-center justify-between gap-3 border-t border-black/8 pt-4 text-xs text-black/60 dark:border-white/10 dark:text-white/60">
        <div className="flex items-center gap-2.5">
          <span className="inline-block h-1 w-6 rounded-full bg-[#E8651A]" aria-hidden="true" />
          <span>
            {galleryCount} precomputed gallery reports · Zero stored keys · Zero analytics
          </span>
        </div>
        <Link
          to="/trust"
          className="font-medium text-[#0A0A0A] underline decoration-[#E8651A] underline-offset-4 hover:text-[#E8651A] dark:text-white dark:hover:text-[#E8651A]"
        >
          How your key is handled
        </Link>
      </div>
    </section>
  );
}

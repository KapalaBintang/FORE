import gsap from "gsap";
import { useEffect, useRef } from "react";
import { Link } from "react-router-dom";
import { PrometheusTorch } from "./PrometheusTorch";

interface LandingHeroProps {
  onStartCheck: () => void;
  galleryCount?: number;
}

const PIPELINE_STEPS = [
  { code: "01", label: "PYPI + COMPARE" },
  { code: "02", label: "AST PUBLIC API" },
  { code: "03", label: "CITED VERIFY" },
];

const COVERAGE_ROWS = [
  { label: "PyPI metadata diff", tag: "DETERMINISTIC" },
  { label: "AST public symbols", tag: "GROUNDED" },
  { label: "Post-release issues", tag: "90D WINDOW" },
];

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

    let handlePointerMove: ((event: PointerEvent) => void) | null = null;
    let handlePointerLeave: (() => void) | null = null;

    const ctx = gsap.context(() => {
      // Staggered entrance timeline using fromTo + clearProps so opacity/transform never stick
      const tl = gsap.timeline({ defaults: { ease: "power3.out" } });
      tl.fromTo(
        ".hero-headline-line",
        { y: 24, opacity: 0 },
        { y: 0, opacity: 1, duration: 0.6, stagger: 0.1, clearProps: "transform,opacity" },
      )
        .fromTo(
          ".hero-subtitle",
          { y: 14, opacity: 0 },
          { y: 0, opacity: 1, duration: 0.48, clearProps: "transform,opacity" },
          "-=0.35",
        )
        .fromTo(
          ".hero-cta",
          { y: 12, opacity: 0 },
          { y: 0, opacity: 1, duration: 0.45, stagger: 0.08, clearProps: "transform,opacity" },
          "-=0.3",
        )
        .fromTo(
          ".hero-upper-card",
          { y: 20, scale: 0.96, opacity: 0 },
          {
            y: 0,
            scale: 1,
            opacity: 1,
            duration: 0.55,
            stagger: 0.1,
            clearProps: "transform,opacity",
          },
          "-=0.4",
        )
        .fromTo(
          ".hero-torch-layer",
          { y: 18, opacity: 0 },
          { y: 0, opacity: 1, duration: 0.65, clearProps: "transform,opacity" },
          "-=0.4",
        )
        .fromTo(
          ".hero-float-card",
          { y: 18, opacity: 0 },
          { y: 0, opacity: 1, duration: 0.52, stagger: 0.08, clearProps: "transform,opacity" },
          "-=0.4",
        );

      // Ambient float on upper & lower flanking cards
      gsap.to(".hero-upper-left", {
        y: -7,
        rotation: -1.5,
        duration: 3.3,
        repeat: -1,
        yoyo: true,
        ease: "sine.inOut",
      });
      gsap.to(".hero-upper-right", {
        y: 7,
        rotation: 2.5,
        duration: 3.6,
        repeat: -1,
        yoyo: true,
        ease: "sine.inOut",
        delay: 0.25,
      });
      gsap.to(".hero-float-left", {
        y: -8,
        rotation: -4.2,
        duration: 3.1,
        repeat: -1,
        yoyo: true,
        ease: "sine.inOut",
      });
      gsap.to(".hero-float-right", {
        y: -9,
        rotation: 4.2,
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

      // Rotating circular editorial stamp (exact SVG center so it never clips)
      gsap.to(".hero-stamp-ring", {
        rotation: 360,
        svgOrigin: "60 60",
        duration: 26,
        repeat: -1,
        ease: "none",
      });

      // Slow counter-rotating geometric orbital arcs in hero backdrop
      gsap.to(".hero-orbit-outer", {
        rotation: 360,
        svgOrigin: "500 320",
        duration: 90,
        repeat: -1,
        ease: "none",
      });
      gsap.to(".hero-orbit-inner", {
        rotation: -360,
        svgOrigin: "500 320",
        duration: 64,
        repeat: -1,
        ease: "none",
      });

      // Flowing #E8651A signal pulses along dashed connector curves
      gsap.to(".hero-signal-flow", {
        strokeDashoffset: -48,
        duration: 2.6,
        repeat: -1,
        ease: "none",
      });

      // Scanning laser line inside the AST Diff card
      gsap.to(".hero-diff-scan", {
        y: 66,
        duration: 2.2,
        repeat: -1,
        yoyo: true,
        ease: "sine.inOut",
      });

      // Sequential pulse on the vertical left pipeline beacon dots
      gsap.to(".hero-step-dot", {
        scale: 1.5,
        opacity: 1,
        duration: 0.55,
        stagger: {
          each: 0.45,
          repeat: -1,
          yoyo: true,
        },
        ease: "power2.inOut",
      });

      // Animated coverage gate fill bars
      gsap.fromTo(
        ".hero-gate-bar",
        { scaleX: 0.25, transformOrigin: "left center" },
        {
          scaleX: 1,
          duration: 1.1,
          stagger: 0.2,
          repeat: -1,
          repeatDelay: 2.8,
          yoyo: true,
          ease: "power2.out",
        },
      );

      // Soft ambient #E8651A floating embers across the hero backdrop
      gsap.to(".hero-bg-ember", {
        y: (i: number) => -45 - (i % 3) * 24,
        x: (i: number) => (i % 2 === 0 ? -18 : 18),
        opacity: 0,
        duration: (i: number) => 2.6 + (i % 4) * 0.65,
        stagger: {
          each: 0.4,
          repeat: -1,
        },
        ease: "power1.out",
      });

      // Subtle interactive mouse parallax on flanking layers
      const parallaxFar = el.querySelectorAll<HTMLElement>(".hero-parallax-far");
      const parallaxNear = el.querySelectorAll<HTMLElement>(".hero-parallax-near");
      if (parallaxFar.length > 0 && parallaxNear.length > 0) {
        const farX = gsap.quickTo(parallaxFar, "x", { duration: 0.8, ease: "power3.out" });
        const farY = gsap.quickTo(parallaxFar, "y", { duration: 0.8, ease: "power3.out" });
        const nearX = gsap.quickTo(parallaxNear, "x", { duration: 0.65, ease: "power3.out" });
        const nearY = gsap.quickTo(parallaxNear, "y", { duration: 0.65, ease: "power3.out" });

        handlePointerMove = (event: PointerEvent) => {
          const rect = el.getBoundingClientRect();
          if (rect.width <= 0 || rect.height <= 0) {
            return;
          }
          const nx = (event.clientX - rect.left) / rect.width - 0.5;
          const ny = (event.clientY - rect.top) / rect.height - 0.5;
          farX(nx * -12);
          farY(ny * -8);
          nearX(nx * 14);
          nearY(ny * 10);
        };

        handlePointerLeave = () => {
          farX(0);
          farY(0);
          nearX(0);
          nearY(0);
        };

        el.addEventListener("pointermove", handlePointerMove);
        el.addEventListener("pointerleave", handlePointerLeave);
      }
    }, heroRef);

    return () => {
      if (handlePointerMove) {
        el.removeEventListener("pointermove", handlePointerMove);
      }
      if (handlePointerLeave) {
        el.removeEventListener("pointerleave", handlePointerLeave);
      }
      ctx.revert();
    };
  }, []);

  return (
    <section
      ref={heroRef}
      aria-labelledby="landing-hero-heading"
      className="relative isolate overflow-hidden rounded-3xl border border-black/10 bg-[#FAF9F6] px-5 pb-10 pt-8 sm:px-10 sm:pb-14 sm:pt-11 dark:border-white/12 dark:bg-[#0D0D0D]"
    >
      {/* Architectural editorial backdrop: subtle grid, concentric orbital rings, and ambient embers */}
      <svg
        aria-hidden="true"
        viewBox="0 0 1000 640"
        fill="none"
        preserveAspectRatio="xMidYMid slice"
        className="hero-parallax-far pointer-events-none absolute inset-0 h-full w-full text-[#0A0A0A] dark:text-white"
      >
        <defs>
          <pattern id="heroEditorialGrid" width="48" height="48" patternUnits="userSpaceOnUse">
            <path
              d="M 48 0 L 0 0 0 48"
              fill="none"
              stroke="currentColor"
              strokeWidth="0.6"
              opacity="0.06"
            />
          </pattern>
          <radialGradient id="heroWarmGlow" cx="56%" cy="46%" r="44%">
            <stop offset="0%" stopColor="#E8651A" stopOpacity="0.16" />
            <stop offset="55%" stopColor="#E8651A" stopOpacity="0.04" />
            <stop offset="100%" stopColor="#E8651A" stopOpacity="0" />
          </radialGradient>
        </defs>

        <rect width="1000" height="640" fill="url(#heroEditorialGrid)" />
        <rect width="1000" height="640" fill="url(#heroWarmGlow)" />

        {/* Concentric rotating orbital rings */}
        <g className="hero-orbit-outer" opacity="0.16">
          <circle
            cx="500"
            cy="320"
            r="290"
            stroke="currentColor"
            strokeWidth="1"
            strokeDasharray="4 10"
          />
          <circle cx="500" cy="30" r="3.5" fill="#E8651A" />
          <circle cx="790" cy="320" r="3" fill="currentColor" />
          <circle cx="210" cy="320" r="3" fill="#E8651A" />
        </g>

        <g className="hero-orbit-inner" opacity="0.18">
          <circle
            cx="500"
            cy="320"
            r="210"
            stroke="#E8651A"
            strokeWidth="0.9"
            strokeDasharray="2 12"
          />
          <circle cx="500" cy="110" r="2.8" fill="#E8651A" />
          <circle cx="500" cy="530" r="2.5" fill="currentColor" />
        </g>

        {/* Corner architectural registration marks */}
        <g stroke="currentColor" strokeWidth="1" opacity="0.22">
          <path d="M24 38V24H38" />
          <path d="M962 24H976V38" />
          <path d="M24 602V616H38" />
          <path d="M962 616H976V602" />
        </g>

        {/* Flowing hairline signal arcs tying upper flanking cards toward center */}
        <path
          className="hero-signal-flow"
          d="M170 195 C 245 210, 320 265, 455 310"
          stroke="#E8651A"
          strokeWidth="1"
          strokeDasharray="4 8"
          opacity="0.45"
        />
        <path
          className="hero-signal-flow"
          d="M835 200 C 755 215, 675 268, 565 310"
          stroke="#E8651A"
          strokeWidth="1"
          strokeDasharray="4 8"
          opacity="0.45"
        />

        {/* Subtle ambient #E8651A drifting sparks */}
        <circle className="hero-bg-ember" cx="220" cy="240" r="2.2" fill="#E8651A" opacity="0.7" />
        <circle className="hero-bg-ember" cx="770" cy="230" r="2" fill="#E8651A" opacity="0.65" />
        <circle className="hero-bg-ember" cx="310" cy="120" r="1.8" fill="#E8651A" opacity="0.55" />
        <circle className="hero-bg-ember" cx="705" cy="140" r="2.2" fill="#E8651A" opacity="0.6" />
        <circle className="hero-bg-ember" cx="155" cy="370" r="2" fill="#E8651A" opacity="0.55" />
        <circle className="hero-bg-ember" cx="845" cy="360" r="1.9" fill="#E8651A" opacity="0.55" />
      </svg>

      {/* Upper-Left Editorial Element: Live AST Diff Telemetry Card + Vertical Pipeline Rail */}
      <div className="hero-parallax-near pointer-events-none absolute left-4 top-8 z-20 hidden w-48 flex-col gap-3 lg:flex xl:left-5 xl:w-56">
        <div className="hero-upper-card hero-upper-left -rotate-2 overflow-hidden rounded-2xl border border-black/10 bg-white/95 p-3.5 shadow-md backdrop-blur-xs dark:border-white/14 dark:bg-[#141414]/95">
          <div className="flex items-center justify-between gap-2 text-[10px] font-semibold tracking-wider uppercase">
            <span className="inline-flex items-center gap-1.5 text-[#0A0A0A] dark:text-white">
              <span className="h-1.5 w-1.5 rounded-full bg-[#E8651A]" />
              AST SIGNAL DIFF
            </span>
            <span className="font-mono text-black/45 dark:text-white/45">0 LLM</span>
          </div>

          <div className="relative mt-2.5 overflow-hidden rounded-lg border border-black/8 bg-[#FAF9F6] p-2 font-mono text-[11px] leading-relaxed dark:border-white/10 dark:bg-[#0A0A0A]">
            {/* GSAP vertical scan sweep */}
            <div
              aria-hidden="true"
              className="hero-diff-scan pointer-events-none absolute inset-x-0 top-0 h-px bg-[#E8651A] shadow-[0_0_8px_#E8651A]"
            />
            <div className="text-[#E8651A]">- Client(proxies=...)</div>
            <div className="text-[#0A0A0A] dark:text-white">+ Client(proxy=...)</div>
            <div className="mt-1 text-[10px] text-black/50 dark:text-white/50">
              httpx 0.27 -&gt; 0.28 · 0.28.0 changelog
            </div>
          </div>
        </div>

        {/* Vertical 3-step pipeline rail */}
        <div className="hero-upper-card flex flex-col gap-1.5 pl-2">
          {PIPELINE_STEPS.map((step) => (
            <div
              key={step.code}
              className="flex items-center gap-2 font-mono text-[10px] tracking-wider text-black/55 dark:text-white/55"
            >
              <span className="hero-step-dot h-1.5 w-1.5 rounded-full bg-[#E8651A] opacity-40" />
              <span className="text-[#E8651A]">{step.code}</span>
              <span>{step.label}</span>
            </div>
          ))}
        </div>
      </div>

      {/* Upper-Right Editorial Elements: Fixed Rotating Stamp + Coverage Gate Card */}
      <div className="hero-parallax-near pointer-events-none absolute right-4 top-6 z-20 hidden flex-col items-end gap-3 lg:flex xl:right-5">
        {/* Crisp non-clipped rotating circular editorial stamp */}
        <div aria-hidden="true" className="flex h-24 w-24 items-center justify-center">
          <svg
            viewBox="0 0 120 120"
            className="h-24 w-24 overflow-visible text-[#0A0A0A] dark:text-white"
          >
            <defs>
              <path
                id="foreStampCircle"
                d="M 60,60 m -42,0 a 42,42 0 1,1 84,0 a 42,42 0 1,1 -84,0"
              />
            </defs>
            <g className="hero-stamp-ring">
              <text
                fill="currentColor"
                fontSize="8.2"
                fontWeight="600"
                letterSpacing="2.9"
                opacity="0.78"
              >
                <textPath href="#foreStampCircle" startOffset="0%">
                  FORETHOUGHT · CITED · ZERO GUESSING ·
                </textPath>
              </text>
            </g>
            <path
              d="M60 50L62.5 57.5L70 60L62.5 62.5L60 70L57.5 62.5L50 60L57.5 57.5L60 50Z"
              fill="#E8651A"
            />
          </svg>
        </div>

        {/* Coverage & Citation Gate Card flanking the headline */}
        <div className="hero-upper-card hero-upper-right w-48 rotate-2 rounded-2xl border border-black/10 bg-white/95 p-3.5 shadow-md backdrop-blur-xs xl:w-56 dark:border-white/14 dark:bg-[#141414]/95">
          <div className="flex items-center justify-between gap-2 text-[10px] font-semibold tracking-wider uppercase">
            <span className="text-[#0A0A0A] dark:text-white">COVERAGE GATE</span>
            <span className="rounded bg-[#E8651A] px-1.5 py-0.5 font-mono text-[9px] text-white">
              STRICT
            </span>
          </div>

          <div className="mt-2.5 space-y-2">
            {COVERAGE_ROWS.map((row) => (
              <div key={row.label} className="space-y-1">
                <div className="flex items-center justify-between text-[10px]">
                  <span className="text-black/75 dark:text-white/80">{row.label}</span>
                  <span className="font-mono text-[9px] text-black/45 dark:text-white/45">
                    {row.tag}
                  </span>
                </div>
                <div className="h-1 w-full overflow-hidden rounded-full bg-black/8 dark:bg-white/10">
                  <div className="hero-gate-bar h-full w-full rounded-full bg-[#E8651A]" />
                </div>
              </div>
            ))}
          </div>

          <p className="mt-2.5 font-mono text-[10px] text-black/50 dark:text-white/50">
            Missing sources -&gt; unknown
          </p>
        </div>
      </div>

      {/* Centered Editorial Headline & CTAs */}
      <div className="relative z-10 mx-auto max-w-xl text-center">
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

        <p className="hero-subtitle mx-auto mt-4 max-w-xl text-sm leading-relaxed text-black/65 sm:text-base dark:text-white/65">
          FORE gathers PyPI metadata, AST public API diffs, changelogs, merged PRs, and
          post-release issues — delivering cited Python upgrade risk reports without guessing.
        </p>

        <div className="mt-6 flex flex-wrap items-center justify-center gap-3">
          <button
            type="button"
            onClick={onStartCheck}
            className="hero-cta inline-flex items-center gap-2 rounded-full bg-[#0A0A0A] px-6 py-3 text-sm font-medium text-white shadow-sm transition-colors hover:bg-[#E8651A] dark:bg-white dark:text-[#0A0A0A] dark:hover:bg-[#E8651A] dark:hover:text-white"
          >
            <span>Check a package</span>
            <span aria-hidden="true">-&gt;</span>
          </button>
          <Link
            to="/gallery"
            className="hero-cta inline-flex items-center gap-2 rounded-full border border-black/15 bg-white px-6 py-3 text-sm font-medium text-[#0A0A0A] shadow-xs transition-colors hover:border-[#E8651A] hover:text-[#E8651A] dark:border-white/20 dark:bg-[#141414] dark:text-white dark:hover:border-[#E8651A] dark:hover:text-[#E8651A]"
          >
            <span className="inline-block h-2 w-2 rounded-full bg-[#E8651A]" aria-hidden="true" />
            <span>Browse gallery</span>
          </Link>
        </div>
      </div>

      {/* Editorial Visual Stage: Prometheus Holding the Torch + Floating Cards */}
      <div className="relative mx-auto mt-6 max-w-5xl pt-2 sm:mt-8">
        {/* Delicate hairline curves connecting floating cards to Prometheus */}
        <svg
          aria-hidden="true"
          viewBox="0 0 960 440"
          fill="none"
          className="pointer-events-none absolute inset-0 hidden h-full w-full text-black/18 lg:block dark:text-white/18"
        >
          <path d="M135 230 C 145 335, 290 360, 385 305" stroke="currentColor" strokeWidth="1" />
          <path d="M825 250 C 815 350, 675 370, 585 315" stroke="currentColor" strokeWidth="1" />
          <path
            className="hero-signal-flow"
            d="M270 115 C 340 120, 415 100, 495 92"
            stroke="#E8651A"
            strokeWidth="1"
            strokeDasharray="4 6"
            opacity="0.7"
          />
          <path
            className="hero-signal-flow"
            d="M690 125 C 635 120, 595 102, 560 92"
            stroke="#E8651A"
            strokeWidth="1"
            strokeDasharray="4 6"
            opacity="0.7"
          />
        </svg>

        <div className="relative grid items-center gap-6 lg:grid-cols-12">
          {/* Outer Left Tilted Card */}
          <div className="hero-float-card hero-float-left hero-parallax-near order-2 -rotate-2 rounded-2xl border border-black/10 bg-white p-5 shadow-md lg:order-1 lg:col-span-3 lg:-rotate-3 dark:border-white/12 dark:bg-[#141414]">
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

          {/* Center Stage: Prometheus Holding the #E8651A Torch + Orbiting Micro-Cards */}
          <div className="relative order-1 flex flex-col items-center justify-center lg:order-2 lg:col-span-6">
            {/* Inner Orbiting Micro-Cards (positioned around silhouette, clear of face & torch) */}
            <div className="hero-float-card hero-chip-card pointer-events-none absolute -left-3 top-8 z-30 hidden rounded-xl border border-black/10 bg-white/95 px-3 py-2 shadow-sm backdrop-blur-xs sm:block dark:border-white/15 dark:bg-[#161616]/95">
              <div className="flex items-center gap-2">
                <span className="rounded bg-[#E8651A] px-1.5 py-0.5 font-mono text-[10px] font-bold text-white">
                  HIGH
                </span>
                <span className="font-mono text-xs font-semibold text-[#0A0A0A] dark:text-white">
                  httpx 0.27 -&gt; 0.28
                </span>
              </div>
              <p className="mt-0.5 text-[11px] text-black/60 dark:text-white/60">
                proxies removed · httpx 0.28.0 changelog
              </p>
            </div>

            <div className="hero-float-card hero-chip-card pointer-events-none absolute -right-3 top-40 z-30 hidden rounded-xl border border-black/10 bg-white/95 px-3 py-2 shadow-sm backdrop-blur-xs sm:block dark:border-white/15 dark:bg-[#161616]/95">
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

            <div className="hero-float-card hero-chip-card pointer-events-none absolute -left-2 bottom-16 z-30 hidden rounded-xl border border-black/10 bg-white/95 px-3 py-2 shadow-sm backdrop-blur-xs sm:block dark:border-white/15 dark:bg-[#161616]/95">
              <div className="font-mono text-xs font-semibold text-[#0A0A0A] dark:text-white">
                Impact AST Scan
              </div>
              <p className="mt-0.5 text-[11px] text-black/60 dark:text-white/60">
                Affects you vs no usage found
              </p>
            </div>

            <div className="hero-float-card hero-chip-card pointer-events-none absolute -right-2 bottom-10 z-30 hidden rounded-xl border border-black/10 bg-white/95 px-3 py-2 shadow-sm backdrop-blur-xs sm:block dark:border-white/15 dark:bg-[#161616]/95">
              <div className="font-mono text-xs font-semibold text-[#0A0A0A] dark:text-white">
                MCP · 11 Tools
              </div>
              <p className="mt-0.5 text-[11px] text-black/60 dark:text-white/60">
                Read-only · skill mode ready
              </p>
            </div>

            <div className="hero-torch-wrap relative flex items-center justify-center">
              <PrometheusTorch className="w-64 sm:w-72 md:w-[21rem]" />
              <div
                aria-hidden="true"
                className="pointer-events-none absolute inset-x-0 bottom-0 z-20 h-12 bg-gradient-to-t from-[#FAF9F6] via-[#FAF9F6]/65 to-transparent dark:from-[#0D0D0D] dark:via-[#0D0D0D]/65"
              />
            </div>
          </div>

          {/* Outer Right Tilted Card */}
          <div className="hero-float-card hero-float-right hero-parallax-near order-3 rotate-2 rounded-2xl border border-black/10 bg-white p-5 shadow-md lg:col-span-3 lg:rotate-3 dark:border-white/12 dark:bg-[#141414]">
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
      <div className="relative z-10 mt-8 flex flex-wrap items-center justify-between gap-3 border-t border-black/8 pt-4 text-xs text-black/60 dark:border-white/10 dark:text-white/60">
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

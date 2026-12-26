import gsap from "gsap";
import { useEffect, useRef } from "react";

interface PrometheusTorchProps {
  className?: string;
}

export function PrometheusTorch({ className }: PrometheusTorchProps) {
  const rootRef = useRef<HTMLDivElement | null>(null);

  useEffect(() => {
    const el = rootRef.current;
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
      gsap.to(".torch-flame-outer", {
        scaleY: 1.06,
        scaleX: 1.04,
        rotation: -2.4,
        transformOrigin: "1055px 255px",
        duration: 0.85,
        repeat: -1,
        yoyo: true,
        ease: "sine.inOut",
      });

      gsap.to(".torch-flame-mid", {
        scaleY: 1.09,
        scaleX: 0.96,
        rotation: 2.2,
        transformOrigin: "1055px 255px",
        duration: 0.68,
        repeat: -1,
        yoyo: true,
        ease: "sine.inOut",
        delay: 0.14,
      });

      gsap.to(".torch-flame-core", {
        scaleY: 1.1,
        scaleX: 0.94,
        transformOrigin: "1055px 250px",
        duration: 0.54,
        repeat: -1,
        yoyo: true,
        ease: "power1.inOut",
      });

      gsap.to(".torch-glow", {
        scale: 1.12,
        opacity: 0.68,
        transformOrigin: "960px 185px",
        duration: 1.4,
        repeat: -1,
        yoyo: true,
        ease: "sine.inOut",
      });

      gsap.to(".torch-rim-glow", {
        opacity: 0.52,
        duration: 0.95,
        repeat: -1,
        yoyo: true,
        ease: "sine.inOut",
      });

      gsap.to(".torch-ember", {
        x: (i: number) => -95 - (i % 4) * 32,
        y: (i: number) => -58 - (i % 3) * 28,
        opacity: 0,
        scale: 0.3,
        duration: (i: number) => 1.45 + (i % 3) * 0.42,
        stagger: {
          each: 0.22,
          repeat: -1,
        },
        ease: "power1.out",
      });
    }, rootRef);

    return () => ctx.revert();
  }, []);

  return (
    <div
      ref={rootRef}
      className={`relative aspect-[1341/2000] select-none ${className ?? ""}`}
    >
      {/* Back layer: #E8651A radial aura and wind-swept flame fills locked to Prometheus's torch */}
      <svg
        viewBox="0 0 1341 2000"
        fill="none"
        xmlns="http://www.w3.org/2000/svg"
        aria-hidden="true"
        className="pointer-events-none absolute inset-0 h-full w-full overflow-visible"
      >
        <defs>
          <radialGradient id="prometheusFlameAura" cx="50%" cy="50%" r="50%">
            <stop offset="0%" stopColor="#E8651A" stopOpacity="0.62" />
            <stop offset="45%" stopColor="#E8651A" stopOpacity="0.26" />
            <stop offset="100%" stopColor="#E8651A" stopOpacity="0" />
          </radialGradient>
          <radialGradient id="prometheusHandRim" cx="50%" cy="50%" r="50%">
            <stop offset="0%" stopColor="#E8651A" stopOpacity="0.45" />
            <stop offset="60%" stopColor="#E8651A" stopOpacity="0.14" />
            <stop offset="100%" stopColor="#E8651A" stopOpacity="0" />
          </radialGradient>
          <linearGradient
            id="prometheusFlameOuter"
            x1="1080"
            y1="265"
            x2="730"
            y2="75"
            gradientUnits="userSpaceOnUse"
          >
            <stop offset="0%" stopColor="#D64F09" />
            <stop offset="45%" stopColor="#E8651A" />
            <stop offset="100%" stopColor="#F58238" />
          </linearGradient>
          <linearGradient
            id="prometheusFlameMid"
            x1="1075"
            y1="255"
            x2="825"
            y2="125"
            gradientUnits="userSpaceOnUse"
          >
            <stop offset="0%" stopColor="#E8651A" />
            <stop offset="65%" stopColor="#FF944D" />
            <stop offset="100%" stopColor="#E8651A" />
          </linearGradient>
          <linearGradient
            id="prometheusFlameCore"
            x1="1065"
            y1="248"
            x2="950"
            y2="165"
            gradientUnits="userSpaceOnUse"
          >
            <stop offset="0%" stopColor="#FFF5EB" />
            <stop offset="55%" stopColor="#FFB074" />
            <stop offset="100%" stopColor="#E8651A" />
          </linearGradient>
        </defs>

        {/* Ambient #E8651A firelight halo around the torch flame */}
        <ellipse
          className="torch-glow"
          cx="955"
          cy="180"
          rx="275"
          ry="185"
          fill="url(#prometheusFlameAura)"
          opacity="0.52"
        />

        {/* Warm #E8651A firelight cast onto the torch bowl and Prometheus's raised hand */}
        <circle
          className="torch-rim-glow"
          cx="1062"
          cy="290"
          r="125"
          fill="url(#prometheusHandRim)"
          opacity="0.34"
        />

        {/* Outer wind-swept #E8651A flame body matching the ink engraving contour */}
        <path
          className="torch-flame-outer"
          d="M1010 264 C974 246, 932 228, 888 202 C840 174, 794 140, 742 98 C716 78, 690 66, 662 66 C714 58, 766 72, 814 92 C798 76, 788 64, 770 54 C818 58, 864 78, 904 100 C932 80, 968 74, 1006 88 C1034 98, 1060 122, 1082 152 C1102 182, 1114 214, 1104 246 C1096 262, 1068 270, 1010 264 Z"
          fill="url(#prometheusFlameOuter)"
          opacity="0.96"
        />

        {/* Mid bright #E8651A flame tongue */}
        <path
          className="torch-flame-mid"
          d="M1020 256 C986 238, 952 218, 914 194 C878 172, 844 146, 804 122 C852 118, 892 128, 932 144 C958 118, 994 110, 1028 124 C1060 138, 1086 174, 1090 214 C1092 236, 1072 256, 1020 256 Z"
          fill="url(#prometheusFlameMid)"
          opacity="0.94"
        />

        {/* Luminous inner core right above the torch bowl */}
        <path
          className="torch-flame-core"
          d="M1030 248 C1004 236, 980 214, 952 192 C982 174, 1014 164, 1044 174 C1068 182, 1080 208, 1076 232 C1072 246, 1052 252, 1030 248 Z"
          fill="url(#prometheusFlameCore)"
          opacity="0.92"
        />

        {/* Subtle #E8651A highlight along the torch bowl rim */}
        <ellipse
          cx="1058"
          cy="260"
          rx="52"
          ry="14"
          transform="rotate(-12 1058 260)"
          fill="#E8651A"
          opacity="0.48"
        />
      </svg>

      {/* Prometheus ink engraving: darken on light canvas, inverted screen on dark canvas */}
      <img
        src="/prometheus.jpg"
        width={1341}
        height={2000}
        alt="Prometheus holding a flaming #E8651A torch"
        loading="eager"
        decoding="sync"
        draggable={false}
        className="hero-torch-layer relative h-full w-full object-contain contrast-[1.08] mix-blend-darken dark:invert dark:contrast-[1.08] dark:mix-blend-screen"
      />

      {/* Top layer: glowing #E8651A embers drifting with the wind above the engraving */}
      <svg
        viewBox="0 0 1341 2000"
        fill="none"
        xmlns="http://www.w3.org/2000/svg"
        aria-hidden="true"
        className="pointer-events-none absolute inset-0 z-20 h-full w-full overflow-visible"
      >
        <circle className="torch-ember" cx="960" cy="145" r="7" fill="#E8651A" />
        <circle className="torch-ember" cx="900" cy="118" r="5.5" fill="#E8651A" />
        <circle className="torch-ember" cx="842" cy="108" r="6" fill="#FF8F45" />
        <circle className="torch-ember" cx="792" cy="96" r="5" fill="#E8651A" />
        <circle className="torch-ember" cx="1028" cy="130" r="6.5" fill="#E8651A" />
        <circle className="torch-ember" cx="932" cy="186" r="5" fill="#FF8F45" />
        <circle className="torch-ember" cx="870" cy="162" r="5.5" fill="#E8651A" />
        <circle className="torch-ember" cx="1064" cy="168" r="4.8" fill="#E8651A" />
      </svg>
    </div>
  );
}

import gsap from "gsap";
import { useEffect, useRef } from "react";

interface PrometheusTorchProps {
  className?: string;
}

export function PrometheusTorch({ className }: PrometheusTorchProps) {
  const rootRef = useRef<SVGSVGElement | null>(null);

  useEffect(() => {
    const svg = rootRef.current;
    if (!svg) {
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
        scaleY: 1.07,
        scaleX: 0.96,
        rotation: 2.2,
        transformOrigin: "50% 100%",
        duration: 0.9,
        repeat: -1,
        yoyo: true,
        ease: "sine.inOut",
      });

      gsap.to(".torch-flame-mid", {
        scaleY: 1.11,
        scaleX: 0.94,
        rotation: -2.6,
        transformOrigin: "50% 100%",
        duration: 0.72,
        repeat: -1,
        yoyo: true,
        ease: "sine.inOut",
        delay: 0.12,
      });

      gsap.to(".torch-flame-core", {
        scaleY: 1.09,
        scaleX: 0.95,
        transformOrigin: "50% 100%",
        duration: 0.58,
        repeat: -1,
        yoyo: true,
        ease: "power1.inOut",
      });

      gsap.to(".torch-glow", {
        scale: 1.12,
        opacity: 0.34,
        transformOrigin: "50% 50%",
        duration: 1.35,
        repeat: -1,
        yoyo: true,
        ease: "sine.inOut",
      });

      gsap.to(".torch-ember", {
        y: -52,
        x: (i: number) => (i % 2 === 0 ? -12 : 14),
        opacity: 0,
        scale: 0.35,
        duration: (i: number) => 1.5 + (i % 3) * 0.45,
        stagger: {
          each: 0.28,
          repeat: -1,
        },
        ease: "power1.out",
      });

      gsap.to(".torch-wisp", {
        y: -14,
        x: -6,
        opacity: 0.25,
        duration: 2.1,
        stagger: 0.35,
        repeat: -1,
        yoyo: true,
        ease: "sine.inOut",
      });
    }, rootRef);

    return () => ctx.revert();
  }, []);

  return (
    <svg
      ref={rootRef}
      viewBox="0 0 260 320"
      fill="none"
      xmlns="http://www.w3.org/2000/svg"
      role="img"
      aria-label="Prometheus torch with #E8651A flame"
      className={className}
    >
      <defs>
        <radialGradient id="torchAura" cx="50%" cy="38%" r="48%">
          <stop offset="0%" stopColor="#E8651A" stopOpacity="0.45" />
          <stop offset="55%" stopColor="#E8651A" stopOpacity="0.14" />
          <stop offset="100%" stopColor="#E8651A" stopOpacity="0" />
        </radialGradient>
        <linearGradient id="flameOuterGrad" x1="130" y1="22" x2="130" y2="165" gradientUnits="userSpaceOnUse">
          <stop offset="0%" stopColor="#E8651A" />
          <stop offset="65%" stopColor="#E8651A" />
          <stop offset="100%" stopColor="#B84409" />
        </linearGradient>
        <linearGradient id="flameMidGrad" x1="130" y1="54" x2="130" y2="160" gradientUnits="userSpaceOnUse">
          <stop offset="0%" stopColor="#FF9654" />
          <stop offset="70%" stopColor="#E8651A" />
          <stop offset="100%" stopColor="#E8651A" />
        </linearGradient>
      </defs>

      {/* Warm #E8651A radial aura */}
      <circle className="torch-glow" cx="130" cy="112" r="96" fill="url(#torchAura)" opacity="0.22" />

      {/* Engraved ink wind / flame wisps */}
      <path
        className="torch-wisp"
        d="M84 62C74 52 70 39 78 28"
        stroke="currentColor"
        strokeWidth="1.5"
        strokeLinecap="round"
        opacity="0.65"
      />
      <path
        className="torch-wisp"
        d="M174 58C184 48 189 35 182 22"
        stroke="#E8651A"
        strokeWidth="1.5"
        strokeLinecap="round"
        opacity="0.7"
      />
      <path
        className="torch-wisp"
        d="M99 40C93 30 96 19 105 14"
        stroke="#E8651A"
        strokeWidth="1.3"
        strokeLinecap="round"
        opacity="0.6"
      />

      {/* Rising #E8651A embers */}
      <circle className="torch-ember" cx="102" cy="96" r="2.6" fill="#E8651A" />
      <circle className="torch-ember" cx="154" cy="90" r="2.2" fill="#E8651A" />
      <circle className="torch-ember" cx="122" cy="74" r="3" fill="#E8651A" />
      <circle className="torch-ember" cx="142" cy="68" r="2" fill="#E8651A" />
      <circle className="torch-ember" cx="114" cy="112" r="1.9" fill="#E8651A" />
      <circle className="torch-ember" cx="162" cy="110" r="2.4" fill="#E8651A" />

      {/* Outer #E8651A flame with woodcut ink contour */}
      <g className="torch-flame-outer">
        <path
          d="M130 22C136 44 156 54 166 76C177 100 174 134 156 154C148 162 140 166 130 166C116 166 101 158 94 144C82 122 86 91 102 70C106 65 110 60 113 54C112 69 118 77 123 81C119 60 122 39 130 22Z"
          fill="url(#flameOuterGrad)"
          stroke="currentColor"
          strokeWidth="2.4"
          strokeLinejoin="round"
        />
        {/* Ink hatching accents on flame */}
        <path
          d="M103 108C101 122 106 136 114 146"
          stroke="currentColor"
          strokeWidth="1.4"
          strokeLinecap="round"
          opacity="0.55"
        />
        <path
          d="M159 98C162 114 158 130 149 144"
          stroke="currentColor"
          strokeWidth="1.4"
          strokeLinecap="round"
          opacity="0.55"
        />
      </g>

      {/* Mid #E8651A flame layer */}
      <path
        className="torch-flame-mid"
        d="M131 54C140 72 153 84 155 106C157 128 147 148 130 156C113 148 104 128 107 106C109 92 116 83 121 76C122 86 127 92 131 94C128 80 128 67 131 54Z"
        fill="url(#flameMidGrad)"
      />

      {/* Crisp white inner flame core */}
      <path
        className="torch-flame-core"
        d="M130 92C137 104 143 114 142 128C141 140 136 149 130 153C124 149 119 140 118 128C117 115 123 104 130 92Z"
        fill="#FFFFFF"
      />

      {/* Engraved Classical Torch Brazier / Bowl */}
      <g className="torch-body">
        {/* Top lip */}
        <path
          d="M92 162H168C171 162 173 164.5 172 167.5L168 176H92L88 167.5C87 164.5 89 162 92 162Z"
          fill="currentColor"
        />
        <path
          d="M95 167H165"
          stroke="#FAF9F6"
          className="dark:stroke-[#0A0A0A]"
          strokeWidth="2"
          strokeLinecap="round"
        />

        {/* Carved bowl with woodcut vertical flutes */}
        <path
          d="M96 176H164L153 201H107L96 176Z"
          fill="#FAF9F6"
          className="dark:fill-[#141414]"
          stroke="currentColor"
          strokeWidth="2.6"
          strokeLinejoin="round"
        />
        <path d="M108 177L114 200" stroke="currentColor" strokeWidth="1.8" />
        <path d="M122 177L124 200" stroke="currentColor" strokeWidth="1.8" />
        <path d="M138 177L136 200" stroke="currentColor" strokeWidth="1.8" />
        <path d="M152 177L146 200" stroke="currentColor" strokeWidth="1.8" />

        {/* Collar band with #E8651A accent stripe */}
        <rect
          x="105"
          y="200"
          width="50"
          height="10"
          rx="3"
          fill="currentColor"
        />
        <rect x="114" y="203.5" width="32" height="3" rx="1.5" fill="#E8651A" />

        {/* Fluted tapered shaft with ink cross-hatching */}
        <path
          d="M113 210H147L140 292C139.6 297 135.4 301 130 301C124.6 301 120.4 297 120 292L113 210Z"
          fill="#FAF9F6"
          className="dark:fill-[#141414]"
          stroke="currentColor"
          strokeWidth="2.6"
          strokeLinejoin="round"
        />
        <path d="M122 211L125 296" stroke="currentColor" strokeWidth="1.7" />
        <path d="M130 211V299" stroke="currentColor" strokeWidth="1.7" />
        <path d="M138 211L135 296" stroke="currentColor" strokeWidth="1.7" />

        {/* Engraved grip wraps */}
        <path d="M115.5 234H144.5" stroke="currentColor" strokeWidth="2.4" />
        <path d="M116.5 242H143.5" stroke="currentColor" strokeWidth="1.5" />
        <path d="M118 266H142" stroke="currentColor" strokeWidth="2.4" />
        <path d="M118.5 273H141.5" stroke="currentColor" strokeWidth="1.5" />

        {/* Pommel */}
        <circle cx="130" cy="304" r="6" fill="currentColor" />
        <circle cx="130" cy="304" r="2.2" fill="#E8651A" />
      </g>
    </svg>
  );
}

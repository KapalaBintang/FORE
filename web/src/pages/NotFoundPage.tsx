import { Link } from "react-router-dom";

export function NotFoundPage() {
  return (
    <div className="mx-auto max-w-xl space-y-4 rounded-3xl border border-black/10 bg-white p-10 text-center shadow-xs dark:border-white/12 dark:bg-[#141414]">
      <p className="font-mono text-sm font-bold text-[#E8651A]">404</p>
      <h1 className="font-editorial text-4xl font-normal text-[#0A0A0A] dark:text-white">
        Page not found
      </h1>
      <p className="text-sm text-black/65 dark:text-white/65">
        The page or report link you requested does not exist.
      </p>
      <div className="flex justify-center gap-3 pt-2">
        <Link
          to="/"
          className="rounded-full bg-[#0A0A0A] px-5 py-2.5 text-sm font-semibold text-white transition hover:bg-[#E8651A] dark:bg-white dark:text-[#0A0A0A] dark:hover:bg-[#E8651A] dark:hover:text-white"
        >
          Go to Home
        </Link>
        <Link
          to="/gallery"
          className="rounded-full border border-black/15 px-5 py-2.5 text-sm font-medium text-[#0A0A0A] transition hover:border-[#E8651A] hover:text-[#E8651A] dark:border-white/15 dark:text-white"
        >
          Browse Gallery
        </Link>
      </div>
    </div>
  );
}

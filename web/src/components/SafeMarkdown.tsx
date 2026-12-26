import Markdown from "react-markdown";
import rehypeSanitize, { defaultSchema } from "rehype-sanitize";

const SAFE_SCHEMES = new Set(["http:", "https:"]);

export function sanitizeExternalHref(rawHref: string | undefined): string | null {
  if (!rawHref) {
    return null;
  }
  const trimmed = rawHref.trim();
  if (!trimmed) {
    return null;
  }
  try {
    const parsed = new URL(trimmed);
    if (!SAFE_SCHEMES.has(parsed.protocol.toLowerCase())) {
      return null;
    }
    return parsed.toString();
  } catch {
    return null;
  }
}

const STRICT_SANITIZE_SCHEMA = {
  ...defaultSchema,
  tagNames: (defaultSchema.tagNames ?? []).filter((tag) => tag !== "img"),
  protocols: {
    ...defaultSchema.protocols,
    href: ["http", "https"],
  },
};

interface SafeMarkdownProps {
  content: string;
  className?: string;
}

export function SafeMarkdown({ content, className }: SafeMarkdownProps) {
  return (
    <div
      className={`space-y-2 text-sm leading-relaxed text-slate-800 dark:text-slate-200 ${
        className ?? ""
      }`}
    >
      <Markdown
        rehypePlugins={[[rehypeSanitize, STRICT_SANITIZE_SCHEMA]]}
        urlTransform={(url) => sanitizeExternalHref(url) ?? ""}
        components={{
          a: ({ href, children }) => {
            const safe = sanitizeExternalHref(href);
            if (!safe) {
              return <span className="text-slate-600 dark:text-slate-400">{children}</span>;
            }
            return (
              <a
                href={safe}
                target="_blank"
                rel="noopener noreferrer"
                className="break-all font-medium text-sky-700 underline decoration-sky-400/70 underline-offset-2 hover:text-sky-900 dark:text-sky-400 dark:hover:text-sky-200"
              >
                {children}
              </a>
            );
          },
          img: ({ alt }) => (
            <span className="inline-block rounded bg-slate-100 px-1.5 py-0.5 text-xs text-slate-600 dark:bg-slate-800 dark:text-slate-400">
              [remote image blocked{alt ? `: ${alt}` : ""}]
            </span>
          ),
          code: ({ children }) => (
            <code className="rounded bg-slate-100 px-1 py-0.5 text-xs text-slate-900 dark:bg-slate-800 dark:text-slate-100">
              {children}
            </code>
          ),
          pre: ({ children }) => (
            <pre className="overflow-x-auto rounded-lg bg-slate-100 p-3 text-xs text-slate-900 dark:bg-slate-900 dark:text-slate-100">
              {children}
            </pre>
          ),
          ul: ({ children }) => <ul className="list-disc space-y-1 pl-5">{children}</ul>,
          ol: ({ children }) => <ol className="list-decimal space-y-1 pl-5">{children}</ol>,
        }}
      >
        {content}
      </Markdown>
    </div>
  );
}

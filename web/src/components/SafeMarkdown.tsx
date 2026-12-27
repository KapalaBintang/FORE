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
      className={`space-y-2 text-sm leading-relaxed text-black/80 dark:text-white/85 ${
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
              return <span className="text-black/60 dark:text-white/60">{children}</span>;
            }
            return (
              <a
                href={safe}
                target="_blank"
                rel="noopener noreferrer"
                className="break-all font-medium text-[#E8651A] underline decoration-[#E8651A]/60 underline-offset-2 hover:text-[#C85210] dark:hover:text-[#FF8B42]"
              >
                {children}
              </a>
            );
          },
          img: ({ alt }) => (
            <span className="inline-block rounded bg-black/5 px-1.5 py-0.5 text-xs text-black/60 dark:bg-white/10 dark:text-white/60">
              [remote image blocked{alt ? `: ${alt}` : ""}]
            </span>
          ),
          code: ({ children }) => (
            <code className="rounded bg-black/6 px-1 py-0.5 text-xs text-[#0A0A0A] dark:bg-white/10 dark:text-white">
              {children}
            </code>
          ),
          pre: ({ children }) => (
            <pre className="overflow-x-auto rounded-xl bg-black/5 p-3 text-xs text-[#0A0A0A] dark:bg-white/8 dark:text-white">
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

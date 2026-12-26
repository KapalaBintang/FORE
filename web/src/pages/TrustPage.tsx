import { Link } from "react-router-dom";

export function TrustPage() {
  return (
    <div className="mx-auto max-w-3xl space-y-6">
      <div>
        <h1 className="text-2xl font-bold tracking-tight text-slate-900 dark:text-slate-100">
          How Your Key and Code Are Handled
        </h1>
        <p className="mt-1 text-sm text-slate-600 dark:text-slate-400">
          Sending an API key to any remote server is a trust decision. Here is the exact lifecycle
          of your credentials and pasted code — and how to self-host so your keys never leave your
          own machine.
        </p>
      </div>

      <section className="space-y-2 rounded-xl border border-slate-200 bg-white p-5 shadow-xs dark:border-slate-800 dark:bg-slate-900">
        <h2 className="text-lg font-semibold text-slate-900 dark:text-slate-100">
          1. In Your Browser
        </h2>
        <ul className="list-disc space-y-1.5 pl-5 text-sm text-slate-700 dark:text-slate-300">
          <li>
            <strong>Memory only by default:</strong> Keys live strictly in tab memory and disappear
            on refresh or tab close.
          </li>
          <li>
            <strong>Optional sessionStorage:</strong> Only used if you explicitly choose tab-session
            storage in <Link to="/settings" className="text-sky-700 underline dark:text-sky-400">Settings</Link>.
          </li>
          <li>
            <strong>Explicit localStorage opt-in:</strong> Never enabled by default; requires
            toggling &ldquo;Remember on this device&rdquo; after reviewing a security warning.
          </li>
          <li>
            <strong>Never in URLs or logs:</strong> Keys are sent exclusively in HTTP headers (
            <code>X-LLM-Api-Key</code>, <code>X-GitHub-Token</code>) on <code>POST /v1/reports</code>.
            The API rejects any query parameter named <code>api_key</code>, <code>token</code>, or{" "}
            <code>secret</code> with <code>400 secret_in_query</code>.
          </li>
          <li>
            <strong>No analytics or third-party scripts:</strong> Zero trackers, zero third-party
            CDNs, strict Content Security Policy, and sanitized Markdown rendering.
          </li>
        </ul>
      </section>

      <section className="space-y-2 rounded-xl border border-slate-200 bg-white p-5 shadow-xs dark:border-slate-800 dark:bg-slate-900">
        <h2 className="text-lg font-semibold text-slate-900 dark:text-slate-100">
          2. On the API Server
        </h2>
        <ul className="list-disc space-y-1.5 pl-5 text-sm text-slate-700 dark:text-slate-300">
          <li>
            <strong>Ephemeral RAM-only handling:</strong> Your key is held in memory strictly for
            the single report job and cleared in a <code>finally:</code> block.
          </li>
          <li>
            <strong>Never stored, cached, checkpointed, or traced:</strong> BYOK runs disable the
            Postgres LLM response cache (<code>cache_mode=&quot;off&quot;</code>), disable LangGraph
            checkpoints, disable Langfuse tracing, and install an ephemeral secret redaction filter
            across logs and error messages (verified by sentinel tests).
          </li>
          <li>
            <strong>Provider allowlist (SSRF protection):</strong> Hosted mode allows only known
            LLM provider endpoints (<code>openrouter</code>, <code>openai</code>, <code>groq</code>,{" "}
            <code>together</code>, <code>fireworks</code>, <code>mistral</code>) and blocks custom
            base URLs unless <code>SELF_HOST=true</code>.
          </li>
          <li>
            <strong>No cookies:</strong> Public mode sets no session cookies and enforces{" "}
            <code>Referrer-Policy: no-referrer</code>.
          </li>
        </ul>
      </section>

      <section className="space-y-2 rounded-xl border border-slate-200 bg-white p-5 shadow-xs dark:border-slate-800 dark:bg-slate-900">
        <h2 className="text-lg font-semibold text-slate-900 dark:text-slate-100">
          3. Pasted Requirements and Python Source Code
        </h2>
        <ul className="list-disc space-y-1.5 pl-5 text-sm text-slate-700 dark:text-slate-300">
          <li>
            Impact scanning uses deterministic Python AST parsing in memory <em>after</em> the
            agent graph finishes.
          </li>
          <li>
            Your pasted requirements and source code are <strong>never</strong> sent to any LLM,
            response cache, or trace.
          </li>
          <li>
            By default, impact match locations are not kept on stored permalinks unless you check
            the explicit opt-in box (and even then, raw source code is never stored — only finding
            IDs, filenames, line numbers, and matched symbol names).
          </li>
        </ul>
      </section>

      <section className="space-y-2 rounded-xl border border-slate-200 bg-white p-5 shadow-xs dark:border-slate-800 dark:bg-slate-900">
        <h2 className="text-lg font-semibold text-slate-900 dark:text-slate-100">
          4. Don&apos;t Want to Send Keys Over the Network? Self-Host Instead
        </h2>
        <p className="text-sm text-slate-700 dark:text-slate-300">
          Run the API and built frontend locally with your key in <code>.env</code>:
        </p>
        <pre className="overflow-x-auto rounded-lg bg-slate-100 p-3 text-xs text-slate-900 dark:bg-slate-950 dark:text-slate-100">
          {`SELF_HOST=true uv run repo-analyst serve --host 127.0.0.1 --port 8000`}
        </pre>
        <p className="text-xs text-slate-600 dark:text-slate-400">
          Or run without any LLM key at all: browse the{" "}
          <Link to="/gallery" className="text-sky-700 underline dark:text-sky-400">
            precomputed Gallery
          </Link>{" "}
          or submit deterministic signals-only checks.
        </p>
      </section>
    </div>
  );
}

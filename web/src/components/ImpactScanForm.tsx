export interface SourceSnippet {
  id: string;
  filename: string;
  content: string;
}

interface ImpactScanFormProps {
  requirementsText: string;
  onRequirementsChange: (value: string) => void;
  sourceSnippets: SourceSnippet[];
  onSourceSnippetsChange: (snippets: SourceSnippet[]) => void;
  storeImpact: boolean;
  onStoreImpactChange: (checked: boolean) => void;
}

export function ImpactScanForm({
  requirementsText,
  onRequirementsChange,
  sourceSnippets,
  onSourceSnippetsChange,
  storeImpact,
  onStoreImpactChange,
}: ImpactScanFormProps) {
  const addSnippet = () => {
    const nextIdx = sourceSnippets.length + 1;
    onSourceSnippetsChange([
      ...sourceSnippets,
      {
        id: `snippet-${Date.now()}-${nextIdx}`,
        filename: `module_${nextIdx}.py`,
        content: "",
      },
    ]);
  };

  const updateSnippet = (id: string, patch: Partial<SourceSnippet>) => {
    onSourceSnippetsChange(
      sourceSnippets.map((item) => (item.id === id ? { ...item, ...patch } : item)),
    );
  };

  const removeSnippet = (id: string) => {
    onSourceSnippetsChange(sourceSnippets.filter((item) => item.id !== id));
  };

  return (
    <div className="space-y-4 rounded-2xl border border-black/10 bg-[#FAF9F6] p-4 dark:border-white/12 dark:bg-[#0D0D0D]">
      <div className="rounded-xl border border-black/10 bg-white px-3.5 py-2.5 text-xs text-black/80 dark:border-white/12 dark:bg-[#141414] dark:text-white/80">
        <strong className="text-[#E8651A]">Privacy note:</strong> Pasted requirements and Python
        code are analyzed deterministically via local AST parsing <em>after</em> the agent finishes.
        Your code is <strong>never</strong> sent to any LLM, cache, or trace, and{" "}
        <strong>nothing is stored</strong> on the report permalink unless you explicitly opt in
        below.
      </div>

      <div>
        <label
          htmlFor="impact-requirements"
          className="block text-sm font-medium text-[#0A0A0A] dark:text-white"
        >
          Paste requirements.txt (optional)
        </label>
        <textarea
          id="impact-requirements"
          rows={3}
          value={requirementsText}
          onChange={(e) => onRequirementsChange(e.target.value)}
          placeholder={"httpx>=0.27,<0.29\nfastapi==0.115.0"}
          className="mt-1 block w-full rounded-xl border border-black/15 bg-white px-3 py-2 font-mono text-xs text-[#0A0A0A] placeholder:text-black/35 dark:border-white/15 dark:bg-[#141414] dark:text-white dark:placeholder:text-white/35"
        />
      </div>

      <div className="space-y-3">
        <div className="flex items-center justify-between gap-2">
          <span className="text-sm font-medium text-[#0A0A0A] dark:text-white">
            Paste Python source files (optional)
          </span>
          <button
            type="button"
            onClick={addSnippet}
            className="rounded-full border border-black/15 bg-white px-3 py-1 text-xs font-medium text-[#0A0A0A] hover:border-[#E8651A] hover:text-[#E8651A] dark:border-white/15 dark:bg-[#141414] dark:text-white"
          >
            + Add Python file
          </button>
        </div>

        {sourceSnippets.length === 0 ? (
          <p className="text-xs text-black/60 dark:text-white/60">
            Optional: add one or more Python files to see which breaking symbols your code imports
            or calls.
          </p>
        ) : (
          <div className="space-y-3">
            {sourceSnippets.map((snippet, index) => (
              <div
                key={snippet.id}
                className="space-y-2 rounded-xl border border-black/10 bg-white p-3 dark:border-white/12 dark:bg-[#141414]"
              >
                <div className="flex items-center gap-2">
                  <label htmlFor={`source-name-${snippet.id}`} className="sr-only">
                    File name {index + 1}
                  </label>
                  <input
                    id={`source-name-${snippet.id}`}
                    type="text"
                    value={snippet.filename}
                    onChange={(e) => updateSnippet(snippet.id, { filename: e.target.value })}
                    placeholder="app/client.py"
                    className="min-w-0 flex-1 rounded-lg border border-black/15 bg-[#FAF9F6] px-2.5 py-1 font-mono text-xs text-[#0A0A0A] dark:border-white/15 dark:bg-[#0A0A0A] dark:text-white"
                  />
                  <button
                    type="button"
                    onClick={() => removeSnippet(snippet.id)}
                    aria-label={`Remove ${snippet.filename}`}
                    className="rounded-full border border-black/15 px-2.5 py-1 text-xs text-black/75 hover:border-[#E8651A] hover:text-[#E8651A] dark:border-white/15 dark:text-white/75"
                  >
                    Remove
                  </button>
                </div>
                <label htmlFor={`source-code-${snippet.id}`} className="sr-only">
                  Python code for {snippet.filename}
                </label>
                <textarea
                  id={`source-code-${snippet.id}`}
                  rows={4}
                  value={snippet.content}
                  onChange={(e) => updateSnippet(snippet.id, { content: e.target.value })}
                  placeholder="import httpx&#10;client = httpx.Client(proxies='http://proxy.local')"
                  className="block w-full rounded-lg border border-black/15 bg-[#FAF9F6] px-2.5 py-2 font-mono text-xs text-[#0A0A0A] placeholder:text-black/35 dark:border-white/15 dark:bg-[#0A0A0A] dark:text-white dark:placeholder:text-white/35"
                />
              </div>
            ))}
          </div>
        )}
      </div>

      <label className="flex cursor-pointer items-start gap-2.5 text-xs text-black/75 dark:text-white/75">
        <input
          type="checkbox"
          checked={storeImpact}
          onChange={(e) => onStoreImpactChange(e.target.checked)}
          className="mt-0.5 rounded border-black/30 accent-[#E8651A]"
        />
        <span>
          <strong className="text-[#0A0A0A] dark:text-white">
            Opt in to keep impact match locations on the report permalink
          </strong>{" "}
          (stores only finding IDs, filenames, line numbers, and matched symbol names — never raw
          source code). Leave unchecked to keep impact results ephemeral.
        </span>
      </label>
    </div>
  );
}

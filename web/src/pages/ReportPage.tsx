import { useQuery, useQueryClient } from "@tanstack/react-query";
import { useEffect, useState } from "react";
import { Link, useLocation, useParams } from "react-router-dom";
import { ErrorBanner } from "../components/ErrorBanner";
import { ReportView } from "../components/ReportView";
import { fetchReportJob, subscribeReportEvents } from "../lib/api";
import type { JobCreatedResponse, JobStatus, SSENodeEvent } from "../types/api";

interface LocationState {
  created?: JobCreatedResponse;
  package?: string;
  fromVersion?: string;
  toVersion?: string;
}

export function ReportPage() {
  const { id = "" } = useParams<{ id: string }>();
  const location = useLocation();
  const navState = (location.state as LocationState | null) ?? null;
  const queryClient = useQueryClient();

  const [streamStatus, setStreamStatus] = useState<JobStatus>(
    navState?.created?.status ?? "queued",
  );
  const [streamMode, setStreamMode] = useState<string>(navState?.created?.mode ?? "agent");
  const [nodes, setNodes] = useState<SSENodeEvent[]>([]);
  const [streamError, setStreamError] = useState<string | null>(null);
  const [pollFallback, setPollFallback] = useState(false);

  const jobQuery = useQuery({
    queryKey: ["report-job", id],
    queryFn: () => fetchReportJob(id),
    enabled: Boolean(id),
    refetchInterval: (query) => {
      const status = query.state.data?.status;
      if (status === "completed" || status === "failed") {
        return false;
      }
      if (streamStatus === "completed" || streamStatus === "failed") {
        return 200;
      }
      return pollFallback ? 2000 : false;
    },
    retry: 1,
  });

  const jobData = jobQuery.data;
  const isTerminal = jobData?.status === "completed" || jobData?.status === "failed";

  useEffect(() => {
    if (!id || isTerminal) {
      return;
    }
    const unsubscribe = subscribeReportEvents(id, {
      onStatus: (evt) => {
        setStreamStatus(evt.status);
        setStreamMode(evt.mode);
      },
      onNode: (evt) => {
        setStreamStatus("running");
        setNodes((prev) => [...prev, evt]);
      },
      onComplete: () => {
        setStreamStatus("completed");
        void queryClient.invalidateQueries({ queryKey: ["report-job", id] });
      },
      onErrorEvent: (evt) => {
        setStreamStatus("failed");
        setStreamError(evt.error || "Report generation failed.");
        void queryClient.invalidateQueries({ queryKey: ["report-job", id] });
      },
      onConnectionError: () => {
        setPollFallback(true);
      },
    });
    return unsubscribe;
  }, [id, isTerminal, queryClient]);

  if (!id) {
    return (
      <div className="space-y-4">
        <ErrorBanner error="Missing report ID." />
        <Link to="/" className="text-sm font-medium text-[#E8651A] underline">
          Back to Home
        </Link>
      </div>
    );
  }

  if (jobQuery.isError && !jobData) {
    return (
      <div className="space-y-4">
        <ErrorBanner error={jobQuery.error} onRetry={() => void jobQuery.refetch()} />
        <Link to="/" className="text-sm font-medium text-[#E8651A] underline">
          Back to Home
        </Link>
      </div>
    );
  }

  const effectiveStatus = jobData?.status ?? streamStatus;
  const effectiveError = jobData?.error ?? streamError;

  if (effectiveStatus === "failed" || effectiveError) {
    return (
      <div className="space-y-4">
        <ErrorBanner
          error={effectiveError ?? "The analysis job failed."}
          onRetry={() => void jobQuery.refetch()}
        />
        <Link to="/" className="text-sm font-medium text-[#E8651A] underline">
          Start a new check
        </Link>
      </div>
    );
  }

  if (jobData?.status === "completed" && jobData.report) {
    return (
      <ReportView
        report={jobData.report}
        reportId={jobData.id}
        generatedAt={jobData.completed_at ?? jobData.created_at}
        permalinkUrl={jobData.permalink_url}
        badgeUrl={jobData.badge_url}
        notice={jobData.notice}
      />
    );
  }

  const titlePkg = jobData?.package ?? navState?.package ?? "package";
  const titleFrom = jobData?.from_version ?? navState?.fromVersion ?? "";
  const titleTo = jobData?.to_version ?? navState?.toVersion ?? "";

  return (
    <section
      aria-live="polite"
      aria-busy="true"
      className="mx-auto max-w-3xl space-y-5 rounded-2xl border border-black/10 bg-white p-6 shadow-xs dark:border-white/12 dark:bg-[#141414]"
    >
      <div className="flex flex-wrap items-center justify-between gap-3">
        <div>
          <h1 className="font-editorial text-2xl font-normal text-[#0A0A0A] dark:text-white">
            Analyzing <code className="font-mono text-xl font-semibold">{titlePkg}</code>
            {titleFrom && titleTo ? ` ${titleFrom} -> ${titleTo}` : ""}
          </h1>
          <p className="mt-1 text-xs text-black/60 dark:text-white/60">
            Job <code>{id}</code> · Mode: <code>{jobData?.mode ?? streamMode}</code> · Status:{" "}
            <strong className="uppercase text-[#E8651A]">{effectiveStatus}</strong>
          </p>
        </div>
        <span
          aria-hidden="true"
          className="inline-block h-5 w-5 animate-spin rounded-full border-2 border-[#E8651A] border-t-transparent"
        />
      </div>

      {(jobData?.notice ?? navState?.created?.notice) && (
        <p className="rounded-xl border border-[#E8651A]/40 bg-[#E8651A]/8 px-3.5 py-2 text-xs text-[#0A0A0A] dark:text-white">
          {jobData?.notice ?? navState?.created?.notice}
        </p>
      )}

      <div>
        <h2 className="text-sm font-semibold text-[#0A0A0A] dark:text-white">
          Live Progress (SSE)
        </h2>
        {nodes.length === 0 ? (
          <p className="mt-2 text-xs text-black/60 dark:text-white/60">
            Waiting for the first pipeline stage...
            {pollFallback ? " (Polling fallback active)" : ""}
          </p>
        ) : (
          <ol className="mt-2 space-y-1.5">
            {nodes.map((step, idx) => (
              <li
                key={`${step.node}-${idx}`}
                className="flex flex-wrap items-center justify-between gap-2 rounded-xl border border-black/10 bg-[#FAF9F6] px-3.5 py-2 text-xs dark:border-white/12 dark:bg-[#0D0D0D]"
              >
                <span className="font-mono font-medium text-[#0A0A0A] dark:text-white">
                  {step.node}
                </span>
                <span className="flex items-center gap-3 text-black/60 dark:text-white/60">
                  <span className="rounded-full bg-[#0A0A0A] px-2 py-0.5 font-medium uppercase text-white dark:bg-white dark:text-[#0A0A0A]">
                    {step.status}
                  </span>
                  <span>{step.elapsed_s.toFixed(1)}s</span>
                  <span>{step.requests_used} LLM req</span>
                </span>
              </li>
            ))}
          </ol>
        )}
      </div>
    </section>
  );
}

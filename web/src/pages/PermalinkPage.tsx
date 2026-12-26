import { useQuery } from "@tanstack/react-query";
import { Link, useParams } from "react-router-dom";
import { ErrorBanner } from "../components/ErrorBanner";
import { ReportView } from "../components/ReportView";
import { fetchPermalinkReport } from "../lib/api";

export function PermalinkPage() {
  const { id = "" } = useParams<{ id: string }>();

  const permalinkQuery = useQuery({
    queryKey: ["permalink", id],
    queryFn: () => fetchPermalinkReport(id),
    enabled: Boolean(id),
    staleTime: 5 * 60 * 1000,
    retry: 1,
  });

  if (permalinkQuery.isLoading) {
    return (
      <p role="status" className="text-sm text-slate-600 dark:text-slate-400">
        Loading permalink report...
      </p>
    );
  }

  if (permalinkQuery.isError || !permalinkQuery.data) {
    return (
      <div className="space-y-4">
        <ErrorBanner
          error={permalinkQuery.error ?? `Report "${id}" not found.`}
          onRetry={() => void permalinkQuery.refetch()}
        />
        <Link to="/gallery" className="text-sm font-medium text-sky-700 underline dark:text-sky-400">
          Browse Gallery
        </Link>
      </div>
    );
  }

  return (
    <ReportView
      report={permalinkQuery.data.report}
      reportId={permalinkQuery.data.id}
      generatedAt={permalinkQuery.data.generated_at}
    />
  );
}

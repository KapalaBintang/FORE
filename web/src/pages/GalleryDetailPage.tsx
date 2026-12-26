import { useQuery } from "@tanstack/react-query";
import { Link, useParams } from "react-router-dom";
import { ErrorBanner } from "../components/ErrorBanner";
import { ReportView } from "../components/ReportView";
import { fetchGalleryDetail } from "../lib/api";

export function GalleryDetailPage() {
  const { slug = "" } = useParams<{ slug: string }>();

  const detailQuery = useQuery({
    queryKey: ["gallery-detail", slug],
    queryFn: () => fetchGalleryDetail(slug),
    enabled: Boolean(slug),
    staleTime: 5 * 60 * 1000,
    retry: 1,
  });

  if (detailQuery.isLoading) {
    return (
      <p role="status" className="text-sm text-slate-600 dark:text-slate-400">
        Loading gallery report...
      </p>
    );
  }

  if (detailQuery.isError || !detailQuery.data) {
    return (
      <div className="space-y-4">
        <ErrorBanner
          error={detailQuery.error ?? `Gallery entry "${slug}" not found.`}
          onRetry={() => void detailQuery.refetch()}
        />
        <Link to="/gallery" className="text-sm font-medium text-sky-700 underline dark:text-sky-400">
          Back to Gallery
        </Link>
      </div>
    );
  }

  const detail = detailQuery.data;
  return (
    <div className="space-y-4">
      <Link to="/gallery" className="inline-block text-xs font-medium text-sky-700 hover:underline dark:text-sky-400">
        &lt;- Back to Gallery
      </Link>
      <ReportView
        report={detail.report}
        reportId={detail.slug}
        generatedAt={detail.generated_at}
        permalinkUrl={detail.permalink_url}
        badgeUrl={detail.badge_url}
      />
    </div>
  );
}

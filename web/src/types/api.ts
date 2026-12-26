export type Verdict = "low" | "medium" | "high" | "unknown";
export type Severity = "low" | "medium" | "high";
export type Confidence = "low" | "medium" | "high";
export type JobStatus = "queued" | "running" | "completed" | "failed";
export type ReportMode = "agent" | "signals-only" | string;

export interface Finding {
  id: string;
  category: string;
  severity: Severity;
  description: string;
  affected_symbols: string[];
  evidence: string[];
  evidence_ids: string[];
  supporting_evidence: string[];
  supporting_evidence_ids: string[];
  confidence: Confidence;
  deterministic: boolean;
  change_kind?: string | null;
  parameter_name?: string | null;
  recorded_symbols?: string[];
  unsupported: boolean;
  verification?: "supported" | "unsupported" | "unverified" | null;
  verification_note?: string | null;
  grounding?: "grounded" | "symbol_not_found" | "cannot_check" | null;
  grounding_note?: string | null;
  consistency_error?: string | null;
  merged_from?: string[];
}

export interface Regression {
  url: string;
  summary: string;
  status: string;
  evidence_id?: string | null;
}

export interface LargeFileChange {
  file_path: string;
  description: string;
  evidence: string[];
  evidence_ids: string[];
}

export interface StepGrounding {
  index: number;
  step: string;
  grounding: "grounded" | "symbol_not_found" | "cannot_check";
  missing_symbols: string[];
  cannot_check_symbols: string[];
}

export interface FindingSourceCounts {
  deterministic: number;
  llm: number;
  total: number;
}

export interface Coverage {
  sources_found: string[];
  sources_missing: string[];
  is_low_coverage: boolean;
  low_coverage_reason?: string | null;
  truncated: boolean;
  truncation_notes: string[];
}

export interface DependencyMatch {
  package: string;
  direct: boolean;
  specifier?: string | null;
  pinned_version?: string | null;
  extras: string[];
  source_file?: string | null;
  target_version_allowed?: boolean | null;
  range_warning?: string | null;
}

export interface ImpactHit {
  finding_id: string;
  file_path: string;
  line: number;
  symbol: string;
  reason: string;
}

export interface ImpactScanCoverage {
  files_scanned: number;
  files_skipped: number;
  bytes_scanned: number;
  capped: boolean;
  cap_reason?: string | null;
  incomplete: boolean;
  incomplete_reasons: string[];
  skipped_reasons: Record<string, number>;
}

export interface ImpactResult {
  target: string;
  dependency?: DependencyMatch | null;
  affects_project: ImpactHit[];
  uses_affected_symbol: ImpactHit[];
  check_manually: ImpactHit[];
  no_usage_found: string[];
  no_usage_incomplete_note?: string | null;
  limits_note: string;
  coverage: ImpactScanCoverage;
}

export interface UpgradeReport {
  package: string;
  from_version: string;
  to_version: string;
  mode: ReportMode;
  verdict: Verdict;
  summary: string;
  verification: "ran" | "skipped";
  verification_reason?: string | null;
  signals_status: "ok" | "unavailable" | "disabled";
  signals_unavailable_reason?: string | null;
  finding_counts: FindingSourceCounts;
  findings: Finding[];
  large_file_changes: LargeFileChange[];
  regressions: Regression[];
  recommended_steps: string[];
  step_grounding: StepGrounding[];
  coverage: Coverage;
  not_found: string[];
  impact?: ImpactResult | null;
  run_trace?: Record<string, unknown> | null;
}

export interface CreateReportRequest {
  package: string;
  from_version: string;
  to_version: string;
  repo?: string | null;
  requirements_text?: string | null;
  source_files?: Record<string, string> | null;
  store_impact?: boolean;
  signals_enabled?: boolean;
}

export interface JobCreatedResponse {
  id: string;
  status: JobStatus;
  mode: "agent" | "signals-only";
  notice?: string | null;
  created_at: string;
  status_url: string;
  events_url: string;
  permalink_url: string;
  badge_url: string;
}

export interface JobStatusResponse {
  id: string;
  package: string;
  from_version: string;
  to_version: string;
  status: JobStatus;
  mode: "agent" | "signals-only";
  notice?: string | null;
  created_at: string;
  started_at?: string | null;
  completed_at?: string | null;
  error?: string | null;
  report?: UpgradeReport | null;
  permalink_url: string;
  badge_url: string;
}

export interface GallerySummaryItem {
  slug: string;
  package: string;
  from_version: string;
  to_version: string;
  verdict: Verdict;
  mode: string;
  finding_count: number;
  generated_at: string;
  summary: string;
  permalink_url: string;
  badge_url: string;
  api_url: string;
}

export interface GalleryListResponse {
  items: GallerySummaryItem[];
  total: number;
}

export interface GalleryDetailResponse {
  slug: string;
  generated_at: string;
  permalink_url: string;
  badge_url: string;
  report: UpgradeReport;
}

export interface PermalinkJsonResponse {
  id: string;
  generated_at: string;
  report: UpgradeReport;
}

export interface FreeModelInfo {
  id: string;
  context_length: number;
  supports_tools: boolean;
  supports_structured_output: boolean;
}

export interface ProviderOption {
  id: string;
  label: string;
  base_url: string;
  default_model_hint: string;
}

export interface ModelsResponse {
  provider: string;
  self_host: boolean;
  cache_hit: boolean;
  stale: boolean;
  models: FreeModelInfo[];
  providers: ProviderOption[];
}

export interface HealthResponse {
  status: "ok";
  version: string;
  mode: "hosted" | "self-host";
  gallery_count: number;
  queue_depth: number;
  active_jobs: number;
}

export interface SSEStatusEvent {
  job_id: string;
  status: JobStatus;
  mode: "agent" | "signals-only";
}

export interface SSENodeEvent {
  job_id: string;
  node: string;
  status: "ran" | "skipped" | "failed" | string;
  requests_used: number;
  elapsed_s: number;
}

export interface SSECompleteEvent {
  job_id: string;
  status: "completed";
  verdict: Verdict;
  report_url: string;
  permalink_url: string;
  badge_url: string;
}

export interface SSEErrorEvent {
  job_id: string;
  status: "failed";
  error: string;
}

export interface BYOKRequestHeaders {
  apiKey?: string;
  provider?: string;
  model?: string;
  baseUrl?: string;
  githubToken?: string;
}

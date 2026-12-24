/**
 * 渲染进程与 Python Sidecar（src/strongback/server.py）REST/SSE 契约的一一对应类型。
 * 禁止使用 any 掩盖后端字段。
 */

export type StageName = 'issue_diagnosis' | 'coding' | 'review' | 'validation';

export type EventKind =
  | 'run/start'
  | 'run/finish'
  | 'run/error'
  | 'stage/start'
  | 'stage/end'
  | 'stage/retry'
  | 'model/reply'
  | 'tool/call'
  | 'tool/result'
  | 'approval/requested'
  | 'approval/resolved'
  | 'incident/created'
  | 'evidence/query'
  | 'evidence/result'
  | 'hypothesis/created'
  | 'hypothesis/updated'
  | 'timeline/updated'
  | 'diagnosis/proposed'
  | 'remediation/proposed'
  | 'validation/started'
  | 'validation/finished';

export type RunStatus =
  | 'PENDING'
  | 'RUNNING'
  | 'WAITING_APPROVAL'
  | 'PASS'
  | 'FAIL';

export interface EventRecord {
  schema_version: 1;
  seq: number;
  ts: string;
  kind: EventKind;
  stage: string;
  payload: Record<string, unknown>;
}

export interface RunSummary {
  run_id: string;
  status: RunStatus | string;
  current_stage: string | null;
  started_at: string | null;
  finished_at: string | null;
  last_seq: number;
}

export interface PendingApproval {
  approval_id: string | null;
  tool: string | null;
  args: Record<string, unknown>;
  stage: string;
  seq: number;
}

export interface RunState {
  runId: string;
  status: string;
  currentStage: string | null;
  completedStages: string[];
  stageOutputs: Record<string, Record<string, unknown>>;
  retryCount: number;
  lastRetryReason: string | null;
  pendingApproval: PendingApproval | null;
  lastSeq: number;
  totalTokens: number;
  errorMessage: string | null;
}

export interface SkillCatalogEntry {
  name: string;
  description: string;
  stages: string[];
}

export interface Capabilities {
  name: string;
  version: string;
  features: string[];
  stages: string[];
  skills: SkillCatalogEntry[];
  skills_error?: string;
  knowledge: {
    documents: number;
    doc_ids: string[];
    db_path: string;
    indexed: boolean;
  };
  mcp_servers: string[];
}

export interface HealthInfo {
  status: string;
  version: string;
  python_version: string;
  pid: number;
  time: number;
}

export interface RunsResponse {
  runs: RunSummary[];
}

export interface CreateRunResponse {
  ok: boolean;
  run_id?: string;
  status?: string;
  error?: string;
}

export interface ApproveResponse {
  ok: boolean;
  run_id?: string;
  approval_id?: string | null;
  approved?: boolean;
  decision?: string;
  error?: string;
}

export interface SidecarStatusInfo {
  state: 'stopped' | 'starting' | 'ready' | 'error';
  port: number | null;
  pid: number | null;
  error: string | null;
}

/** 与 electron/types.ts 的 RuntimeInfo 保持一致（preload 暴露面）。 */
export interface RuntimeInfo {
  baseUrl: string | null;
  token: string;
  sidecar: SidecarStatusInfo;
  version: string;
  platform: string;
}

export type JsonValue = string | number | boolean | null | JsonValue[] | { [key: string]: JsonValue };

export interface DiagnosticTimeRange {
  start: string;
  end: string;
}

export interface DiagnosticEvidence {
  evidence_id: string;
  source_type: string;
  source_name: string;
  query_type: string;
  time_range: DiagnosticTimeRange;
  query_scope: Record<string, JsonValue>;
  observed_at: string;
  summary: string;
  content: Record<string, JsonValue>;
  provenance: { connector: string; query_id: string };
  sensitivity: 'public' | 'internal' | 'sensitive';
  redacted: boolean;
}

export interface DiagnosticQuery {
  query_id: string;
  source_type: string;
  source_name: string;
  query_type: string;
  time_range: DiagnosticTimeRange;
  query_scope: Record<string, JsonValue>;
  timeout_seconds: number;
  max_results: number;
  max_bytes: number;
}

export interface DiagnosticValidationPlan {
  validation_id: string;
  remediation_id: string;
  queries: Record<string, DiagnosticQuery>;
  checks: { before_evidence_id: string; after_evidence_id: string; metric: string; maximum: number }[];
}

export interface DiagnosticSnapshot {
  incident: {
    incident_id: string; title: string; environment: string; service: string;
    time_range: DiagnosticTimeRange; symptoms: string[]; correlation_keys: string[];
  } | null;
  queries: Record<string, DiagnosticQuery>;
  query_connectors: Record<string, string>;
  observations: Record<string, {
    query_id: string; ok: boolean; evidence: DiagnosticEvidence[];
    next_cursor: string | null;
    stats: { elapsed_ms: number; evidence_count: number; result_bytes: number } | null;
    error: { code: 'PERMISSION_DENIED' | 'TIMEOUT' | 'QUERY_FAILED' | 'INVALID_RESULT' |
      'RESULT_TOO_LARGE' | 'UNREDACTED_RESULT'; message: string } | null;
  }>;
  evidence: Record<string, DiagnosticEvidence>;
  hypotheses: Record<string, {
    hypothesis_id: string; statement: string; confidence: number;
    evidence_for: string[]; evidence_against: string[]; predictions: string[]; next_queries: string[];
  }>;
  timeline: { evidence_id: string; time_range: DiagnosticTimeRange; summary: string }[];
  diagnosis: {
    root_cause_id: string; evidence_ids: string[]; facts: string[];
    excluded_hypothesis_ids: string[]; uncertainties: string[];
  } | null;
  remediation: {
    remediation_id: string; diagnosis_id: string; summary: string; evidence_ids: string[];
  } | null;
  validation_plan: DiagnosticValidationPlan | null;
  validation_result: {
    validation_id: string; status: 'PASS' | 'FAIL' | 'INCONCLUSIVE'; evidence_ids: string[]; summary: string;
  } | null;
  last_seq: number;
}

export interface BackendRunState {
  status: string;
  current_stage: string | null;
  completed_stages: string[];
  stage_outputs: Record<string, Record<string, unknown>>;
  retry_count: number;
  pending_approval: PendingApproval | null;
  last_seq: number;
  total_tokens: number;
  error_message: string | null;
}

export interface ReplayResponse {
  ok: boolean;
  run_id?: string;
  events?: EventRecord[];
  diagnostic?: DiagnosticSnapshot;
  state?: BackendRunState;
  error?: string;
}

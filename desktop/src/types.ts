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
  | 'approval/resolved';

export type RunStatus =
  | 'PENDING'
  | 'RUNNING'
  | 'WAITING_APPROVAL'
  | 'PASS'
  | 'FAIL';

export interface EventRecord {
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

export interface ReplayResponse {
  ok: boolean;
  run_id?: string;
  events?: EventRecord[];
  state?: RunState;
  error?: string;
}

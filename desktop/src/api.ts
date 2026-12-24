/**
 * Strongback Sidecar REST + SSE 客户端（仅使用渲染进程安全的 fetch / EventSource）。
 */

import type {
  ApproveResponse,
  Capabilities,
  CreateRunResponse,
  EventRecord,
  HealthInfo,
  ReplayResponse,
  RunsResponse,
} from './types';

export class ApiError extends Error {
  readonly status: number;

  constructor(status: number, message: string) {
    super(message);
    this.name = 'ApiError';
    this.status = status;
  }
}

export interface EventStreamHandlers {
  onEvent: (event: EventRecord) => void;
  onDone: () => void;
  onError: (message: string) => void;
}

export interface EventStreamSubscription {
  close: () => void;
}

export class SidecarClient {
  readonly baseUrl: string;
  private readonly token: string;

  constructor(baseUrl: string, token: string) {
    this.baseUrl = baseUrl.replace(/\/$/, '');
    this.token = token;
  }

  private async request<T>(path: string, init: RequestInit = {}): Promise<T> {
    const headers = new Headers(init.headers);
    headers.set('Authorization', `Bearer ${this.token}`);
    if (init.body !== undefined) {
      headers.set('Content-Type', 'application/json; charset=utf-8');
    }
    let response: Response;
    try {
      response = await fetch(`${this.baseUrl}${path}`, { ...init, headers });
    } catch (err) {
      throw new ApiError(0, `无法连接 Sidecar：${err instanceof Error ? err.message : String(err)}`);
    }
    const text = await response.text();
    let data: unknown = {};
    if (text) {
      try {
        data = JSON.parse(text);
      } catch {
        throw new ApiError(response.status, `Sidecar 返回非法 JSON（HTTP ${response.status}）`);
      }
    }
    if (!response.ok) {
      const message =
        typeof data === 'object' && data !== null && 'error' in data
          ? String((data as { error: unknown }).error)
          : `HTTP ${response.status}`;
      throw new ApiError(response.status, message);
    }
    return data as T;
  }

  health(): Promise<HealthInfo> {
    return this.request<HealthInfo>('/api/health');
  }

  capabilities(): Promise<Capabilities> {
    return this.request<Capabilities>('/api/capabilities');
  }

  listRuns(): Promise<RunsResponse> {
    return this.request<RunsResponse>('/api/runs');
  }

  createRun(payload: {
    run_id: string;
    task: string;
    workspace: string;
    features?: {
      skills: boolean;
      knowledge: boolean;
      mcp: boolean;
      require_approval: boolean;
    };
  }): Promise<CreateRunResponse> {
    return this.request<CreateRunResponse>('/api/runs', {
      method: 'POST',
      body: JSON.stringify(payload),
    });
  }

  createInvestigation(payload: {
    run_id: string; workspace: string; plan: string; sources: string; script: string;
  }): Promise<CreateRunResponse> {
    return this.request<CreateRunResponse>('/api/runs', {
      method: 'POST', body: JSON.stringify({ ...payload, mode: 'investigation' }),
    });
  }

  resumeRun(runId: string): Promise<{ ok: boolean; status?: string; error?: string }> {
    return this.request(`/api/runs/${encodeURIComponent(runId)}/resume`, {
      method: 'POST',
      body: JSON.stringify({}),
    });
  }

  approveRun(
    runId: string,
    payload: { approval_id: string | null; approved: boolean; reason: string },
  ): Promise<ApproveResponse> {
    return this.request<ApproveResponse>(`/api/runs/${encodeURIComponent(runId)}/approve`, {
      method: 'POST',
      body: JSON.stringify(payload),
    });
  }

  replayRun(runId: string, afterSeq = 0): Promise<ReplayResponse> {
    return this.request<ReplayResponse>(
      `/api/runs/${encodeURIComponent(runId)}/replay?after_seq=${afterSeq}`,
    );
  }

  /** 订阅实时事件流（SSE）；token 走查询参数，支持 after_seq 断线续传。 */
  subscribeEvents(
    runId: string,
    afterSeq: number,
    handlers: EventStreamHandlers,
  ): EventStreamSubscription {
    const params = new URLSearchParams({
      after_seq: String(afterSeq),
      token: this.token,
    });
    const url = `${this.baseUrl}/api/runs/${encodeURIComponent(runId)}/events?${params.toString()}`;
    const source = new EventSource(url);
    let closed = false;

    source.onmessage = (message: MessageEvent<string>) => {
      try {
        const event = JSON.parse(message.data) as EventRecord;
        handlers.onEvent(event);
      } catch {
        handlers.onError(`收到无法解析的 SSE 事件: ${message.data.slice(0, 120)}`);
      }
    };
    source.addEventListener('done', () => {
      if (!closed) {
        closed = true;
        source.close();
      }
      handlers.onDone();
    });
    source.onerror = () => {
      if (closed) return;
      // EventSource 在连接被拒绝/404 时会持续重试；终态由 done 事件或页面切换关闭
      handlers.onError('SSE 连接中断，正在等待重连…');
    };

    return {
      close: () => {
        if (closed) return;
        closed = true;
        source.close();
      },
    };
  }
}

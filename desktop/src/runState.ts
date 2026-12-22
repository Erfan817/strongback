/**
 * 与 src/strongback/store.py 的 EventStore.rebuild_state() 保持一致的纯函数状态还原器，
 * 用于中栏/右栏实时增量视图（后端 replay 结果仍以 Python 端为准）。
 */

import type { EventRecord, PendingApproval, RunState } from './types';

export const STAGE_ORDER = ['issue_diagnosis', 'coding', 'review', 'validation'] as const;

export const STAGE_LABELS: Record<string, string> = {
  issue_diagnosis: '诊断',
  coding: '编码',
  review: '审查',
  validation: '验证',
};

export function createEmptyRunState(runId: string): RunState {
  return {
    runId,
    status: 'PENDING',
    currentStage: null,
    completedStages: [],
    stageOutputs: {},
    retryCount: 0,
    lastRetryReason: null,
    pendingApproval: null,
    lastSeq: 0,
    totalTokens: 0,
    errorMessage: null,
  };
}

function resetFromStage(state: RunState, targetStage: string): void {
  const index = STAGE_ORDER.indexOf(targetStage as (typeof STAGE_ORDER)[number]);
  const toClear = new Set<string>(
    index >= 0 ? STAGE_ORDER.slice(index) : [targetStage],
  );
  state.completedStages = state.completedStages.filter((s) => !toClear.has(s));
  for (const stage of toClear) {
    delete state.stageOutputs[stage];
  }
}

function asRecord(value: unknown): Record<string, unknown> {
  return typeof value === 'object' && value !== null && !Array.isArray(value)
    ? (value as Record<string, unknown>)
    : {};
}

export function applyEvent(state: RunState, event: EventRecord): RunState {
  const next: RunState = {
    ...state,
    completedStages: [...state.completedStages],
    stageOutputs: { ...state.stageOutputs },
    lastSeq: event.seq,
  };
  const payload = asRecord(event.payload);

  switch (event.kind) {
    case 'run/start':
      next.status = 'RUNNING';
      break;
    case 'stage/start':
      next.status = 'RUNNING';
      next.currentStage = event.stage;
      break;
    case 'stage/end': {
      const stageStatus = String(payload.status ?? 'PASS');
      if (stageStatus === 'PASS') {
        if (!next.completedStages.includes(event.stage)) {
          next.completedStages.push(event.stage);
        }
        const contract = asRecord(payload.contract);
        if (Object.keys(contract).length > 0) {
          next.stageOutputs[event.stage] = contract;
        }
      } else {
        next.currentStage = event.stage;
        next.errorMessage = String(payload.error ?? next.errorMessage ?? '阶段失败');
      }
      break;
    }
    case 'stage/retry': {
      next.retryCount += 1;
      next.lastRetryReason = String(payload.reason ?? '') || null;
      const target = String(payload.to_stage ?? 'coding');
      next.currentStage = target;
      next.status = 'RUNNING';
      resetFromStage(next, target);
      break;
    }
    case 'model/reply': {
      const tokens = payload.tokens;
      if (typeof tokens === 'number' && Number.isFinite(tokens)) {
        next.totalTokens += Math.max(0, tokens);
      }
      break;
    }
    case 'approval/requested': {
      next.status = 'WAITING_APPROVAL';
      const pending: PendingApproval = {
        approval_id: typeof payload.approval_id === 'string' ? payload.approval_id : null,
        tool: typeof payload.tool === 'string' ? payload.tool : null,
        args: asRecord(payload.args),
        stage: event.stage,
        seq: event.seq,
      };
      next.pendingApproval = pending;
      break;
    }
    case 'approval/resolved': {
      const resolvedId = typeof payload.approval_id === 'string' ? payload.approval_id : null;
      if (
        next.pendingApproval !== null &&
        (resolvedId === null || next.pendingApproval.approval_id === resolvedId)
      ) {
        next.pendingApproval = null;
      }
      if (next.status !== 'PASS' && next.status !== 'FAIL') {
        next.status = 'RUNNING';
      }
      break;
    }
    case 'run/finish': {
      const finalStatus = String(payload.status ?? 'PASS').toUpperCase();
      next.status = finalStatus === 'FAIL' ? 'FAIL' : 'PASS';
      next.currentStage = null;
      next.pendingApproval = null;
      break;
    }
    case 'run/error': {
      next.status = 'FAIL';
      next.pendingApproval = null;
      next.errorMessage = String(payload.error ?? 'unknown error');
      break;
    }
    default:
      break;
  }
  return next;
}

export function rebuildRunState(runId: string, events: EventRecord[]): RunState {
  return events.reduce(applyEvent, createEmptyRunState(runId));
}

/** 将 Python 端 replay 返回的 snake_case state 转为渲染层 RunState。 */
export function normalizeBackendState(
  runId: string,
  raw: Record<string, unknown>,
): RunState {
  const pendingRaw = asRecord(raw.pending_approval);
  return {
    runId,
    status: String(raw.status ?? 'PENDING'),
    currentStage: typeof raw.current_stage === 'string' ? raw.current_stage : null,
    completedStages: Array.isArray(raw.completed_stages)
      ? raw.completed_stages.map(String)
      : [],
    stageOutputs: asRecord(raw.stage_outputs) as Record<string, Record<string, unknown>>,
    retryCount: typeof raw.retry_count === 'number' ? raw.retry_count : 0,
    lastRetryReason: null,
    pendingApproval:
      Object.keys(pendingRaw).length > 0
        ? {
            approval_id: typeof pendingRaw.approval_id === 'string' ? pendingRaw.approval_id : null,
            tool: typeof pendingRaw.tool === 'string' ? pendingRaw.tool : null,
            args: asRecord(pendingRaw.args),
            stage: String(pendingRaw.stage ?? ''),
            seq: typeof pendingRaw.seq === 'number' ? pendingRaw.seq : 0,
          }
        : null,
    lastSeq: typeof raw.last_seq === 'number' ? raw.last_seq : 0,
    totalTokens: typeof raw.total_tokens === 'number' ? raw.total_tokens : 0,
    errorMessage: typeof raw.error_message === 'string' ? raw.error_message : null,
  };
}

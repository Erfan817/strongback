/** 展示层格式化工具。 */

import type { EventRecord } from './types';
import { STAGE_LABELS } from './runState';

export function formatTime(ts: string): string {
  const date = new Date(ts);
  if (Number.isNaN(date.getTime())) return ts;
  const pad = (n: number, w = 2): string => String(n).padStart(w, '0');
  return `${pad(date.getHours())}:${pad(date.getMinutes())}:${pad(date.getSeconds())}`;
}

export function formatDuration(startTs: string, endTs: string): string {
  const start = new Date(startTs).getTime();
  const end = new Date(endTs).getTime();
  if (!Number.isFinite(start) || !Number.isFinite(end) || end < start) return '';
  const ms = end - start;
  if (ms < 1000) return `${ms}ms`;
  const s = ms / 1000;
  if (s < 60) return `${s.toFixed(1)}s`;
  return `${Math.floor(s / 60)}m${Math.round(s % 60)}s`;
}

export function stageLabel(stage: string): string {
  return STAGE_LABELS[stage] ?? stage;
}

export function kindLabel(event: EventRecord): string {
  switch (event.kind) {
    case 'run/start':
      return 'RUN_START';
    case 'run/finish':
      return 'RUN_FINISH';
    case 'run/error':
      return 'RUN_ERROR';
    case 'stage/start':
      return 'STAGE_START';
    case 'stage/end':
      return 'STAGE_END';
    case 'stage/retry':
      return 'STAGE_RETRY';
    case 'model/reply':
      return 'MODEL_REPLY';
    case 'tool/call':
      return 'TOOL_CALL';
    case 'tool/result':
      return 'TOOL_RESULT';
    case 'approval/requested':
      return 'APPROVAL_REQ';
    case 'approval/resolved':
      return 'APPROVAL_RESOLVED';
    default: {
      // 后端新增事件类型时保持前向兼容
      const unknownKind: string = event.kind;
      return unknownKind.toUpperCase();
    }
  }
}

/** 生成事件的一行摘要文案。 */
export function summarizeEvent(event: EventRecord): string {
  const p = event.payload;
  switch (event.kind) {
    case 'run/start':
      return typeof p.task === 'string' ? p.task || '（无任务描述）' : '';
    case 'stage/start':
      return `进入阶段 ${stageLabel(event.stage)}`;
    case 'stage/end':
      return `${String(p.status ?? 'PASS')} · ${stageLabel(event.stage)}`;
    case 'stage/retry':
      return `回退至 ${stageLabel(String(p.to_stage ?? ''))}（${String(p.reason ?? '')}）`;
    case 'tool/call':
      return `Tool: ${String(p.tool ?? '')}${summarizeArgs(p.args)}`;
    case 'tool/result':
      return `${p.ok === true ? 'OK' : 'ERR'} · ${String(p.tool ?? '')}`;
    case 'model/reply': {
      const text = typeof p.text === 'string' ? p.text : '';
      const tokens = typeof p.tokens === 'number' ? p.tokens : 0;
      return `${tokens} tokens · ${text.slice(0, 60)}${text.length > 60 ? '…' : ''}`;
    }
    case 'approval/requested':
      return `待审批：${String(p.tool ?? '')}`;
    case 'approval/resolved':
      return `${String(p.decision ?? '')}${typeof p.reason === 'string' && p.reason ? ` · ${p.reason}` : ''}`;
    case 'run/finish':
      return `结束：${String(p.status ?? 'PASS')}`;
    case 'run/error':
      return String(p.error ?? 'error');
    case 'incident/created':
      return String(asRecord(p.incident).title ?? '调查已创建');
    case 'evidence/query':
      return `${String(p.connector ?? '')} · ${String(asRecord(p.query).query_type ?? '')}`;
    case 'evidence/result': {
      const observation = asRecord(p.observation);
      const evidence = observation.evidence;
      return `${String(observation.query_id ?? '')} · ${observation.ok === true ? `${Array.isArray(evidence) ? evidence.length : 0} 条证据` : String(asRecord(observation.error).code ?? '查询失败')}`;
    }
    case 'timeline/updated':
      return `时间线 ${Array.isArray(p.entries) ? p.entries.length : 0} 项`;
    case 'hypothesis/created':
    case 'hypothesis/updated':
      return String(asRecord(p.hypothesis).statement ?? '根因假设');
    case 'diagnosis/proposed':
      return `主要假设 ${String(asRecord(p.diagnosis).root_cause_id ?? '')}`;
    case 'remediation/proposed':
      return String(asRecord(p.remediation).summary ?? '修复建议');
    case 'validation/started':
      return `开始指标检查 ${String(asRecord(p.plan).validation_id ?? '')}`;
    case 'validation/finished':
      return `${String(asRecord(p.result).status ?? '')} · ${String(asRecord(p.result).summary ?? '')}`;
    default:
      return '';
  }
}

function asRecord(value: unknown): Record<string, unknown> {
  return typeof value === 'object' && value !== null && !Array.isArray(value)
    ? value as Record<string, unknown> : {};
}

function summarizeArgs(args: unknown): string {
  if (typeof args !== 'object' || args === null) return '';
  const entries = Object.entries(args as Record<string, unknown>);
  if (entries.length === 0) return '()';
  const parts = entries.slice(0, 2).map(([key, value]) => {
    const raw = typeof value === 'string' ? value : JSON.stringify(value);
    const short = raw.length > 36 ? `${raw.slice(0, 36)}…` : raw;
    return `${key}=${short}`;
  });
  return `(${parts.join(', ')}${entries.length > 2 ? ', …' : ''})`;
}

export function prettyJson(value: unknown): string {
  try {
    return JSON.stringify(value, null, 2);
  } catch {
    return String(value);
  }
}

/** 从事件 payload 中提炼可点击的 source URL 列表（知识库溯源）。 */
export function extractSources(event: EventRecord): string[] {
  const found = new Set<string>();
  const visit = (value: unknown, depth: number): void => {
    if (depth > 6 || value === null || value === undefined) return;
    if (typeof value === 'string') {
      const matches = value.match(/https?:\/\/[^\s"'<>）)]+/g);
      if (matches) matches.forEach((m) => found.add(m));
      return;
    }
    if (Array.isArray(value)) {
      value.forEach((item) => visit(item, depth + 1));
      return;
    }
    if (typeof value === 'object') {
      Object.values(value as Record<string, unknown>).forEach((item) => visit(item, depth + 1));
    }
  };
  visit(event.payload, 0);
  return [...found];
}

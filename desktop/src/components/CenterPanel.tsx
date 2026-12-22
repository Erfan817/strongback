import { useState } from 'react';
import type { EventRecord, RunState } from '../types';
import { formatTime, kindLabel, prettyJson, summarizeEvent } from '../format';
import { StageBar } from './StageBar';
import { ApprovalBar } from './ApprovalBar';
import { DiffCard } from './DiffCard';

interface CenterPanelProps {
  runId: string | null;
  state: RunState | null;
  events: EventRecord[];
  offlineReplay: boolean;
  onDecideApproval: (approved: boolean, reason: string) => Promise<void>;
  onBackToLive: () => void;
  onOpenReplay: () => void;
}

function ToolCard({ event }: { event: EventRecord }): React.JSX.Element {
  const [open, setOpen] = useState(false);
  const p = event.payload;
  const result = (p.result ?? {}) as Record<string, unknown>;
  const isResult = event.kind === 'tool/result';
  const ok = isResult ? p.ok === true : true;
  const isEditCall = !isResult && p.tool === 'edit_file';
  const isTestResult = isResult && p.tool === 'run_tests';
  const testExitCode = isTestResult && typeof result.exit_code === 'number' ? result.exit_code : null;
  const title = isResult
    ? `结果 · ${String(p.tool ?? '')}`
    : summarizeEvent(event);
  return (
    <div className={`tool-card ${open ? 'open' : ''}`}>
      <button type="button" className="tool-card-head" onClick={() => setOpen((v) => !v)}>
        <span className="tool-caret">{open ? '▾' : '▸'}</span>
        <span className={`tool-tag ${isResult ? (ok ? 'ok' : 'err') : 'call'}`}>
          {isResult ? (ok ? 'RESULT' : 'ERROR') : 'CALL'}
        </span>
        <span className="tool-title">{title}</span>
        {testExitCode !== null && <span className="exit-chip">exit {testExitCode}</span>}
        <span className="tool-time">{formatTime(event.ts)}</span>
      </button>
      {isEditCall && (
        <div className="tool-card-diff">
          <DiffCard event={event} />
        </div>
      )}
      {open && (
        <div className="tool-card-body">
          {isResult ? (
            <pre>{prettyJson(result)}</pre>
          ) : (
            <pre>{prettyJson(p.args ?? {})}</pre>
          )}
        </div>
      )}
    </div>
  );
}

/** 中栏：四阶段进度条、事件卡片流、人工审批条与离线回放横幅。 */
export function CenterPanel({
  runId,
  state,
  events,
  offlineReplay,
  onDecideApproval,
  onBackToLive,
  onOpenReplay,
}: CenterPanelProps): React.JSX.Element {
  if (!runId || !state) {
    return (
      <main className="center-panel">
        <div className="center-empty">
          <h2>Strongback 工作台</h2>
          <p>在左侧选择 Workspace 并新建排障任务，或从历史 Runs 中选择一个运行查看四阶段闭环与 Trace 回放。</p>
          <ul>
            <li>四阶段：Issue Diagnosis → Coding → Review → Validation</li>
            <li>高危工具调用（写文件 / run_tests）在执行前弹出内联审批条</li>
            <li>右栏可查看实时 SSE 事件与离线 Replay（0 次模型调用）</li>
          </ul>
        </div>
      </main>
    );
  }

  return (
    <main className="center-panel">
      <div className="center-header">
        <span className="run-title">Run: {runId}</span>
        {offlineReplay ? (
          <span className="offline-banner">OFFLINE REPLAY · 0 API CALLS</span>
        ) : (
          <span className="live-banner">● LIVE SSE</span>
        )}
        <div className="center-header-actions">
          {offlineReplay ? (
            <button type="button" className="link-button" onClick={onBackToLive}>
              返回实时
            </button>
          ) : (
            <button type="button" className="link-button" onClick={onOpenReplay}>
              Replay
            </button>
          )}
        </div>
      </div>

      <StageBar state={state} />

      {state.errorMessage && <div className="error-banner">{state.errorMessage}</div>}

      {state.pendingApproval && (
        <ApprovalBar
          key={state.pendingApproval.seq}
          pending={state.pendingApproval}
          disabled={offlineReplay}
          onDecide={onDecideApproval}
        />
      )}

      <div className="event-cards">
        {events.length === 0 && <div className="empty-hint">暂无事件</div>}
        {events.map((event) => {
          if (event.kind === 'tool/call' || event.kind === 'tool/result') {
            return <ToolCard key={event.seq} event={event} />;
          }
          const tone =
            event.kind === 'stage/end'
              ? String(event.payload.status ?? '') === 'PASS'
                ? 'tone-ok'
                : 'tone-err'
              : event.kind === 'run/finish'
                ? String(event.payload.status ?? '') === 'PASS'
                  ? 'tone-ok'
                  : 'tone-err'
                : event.kind === 'run/error' || event.kind === 'stage/retry'
                  ? 'tone-err'
                  : event.kind === 'approval/requested'
                    ? 'tone-warn'
                    : 'tone-neutral';
          return (
            <div key={event.seq} className={`event-card ${tone}`}>
              <span className="event-seq">#{String(event.seq).padStart(2, '0')}</span>
              <span className="event-kind">{kindLabel(event)}</span>
              <span className="event-summary">{summarizeEvent(event)}</span>
              <span className="tool-time">{formatTime(event.ts)}</span>
            </div>
          );
        })}
      </div>
    </main>
  );
}

import { useState } from 'react';
import type { Capabilities, RunSummary } from '../types';
import { formatTime } from '../format';

export interface FeatureToggles {
  skills: boolean;
  knowledge: boolean;
  mcp: boolean;
  requireApproval: boolean;
}

interface SidebarProps {
  workspace: string;
  onPickWorkspace: () => void;
  capabilities: Capabilities | null;
  runs: RunSummary[];
  selectedRunId: string | null;
  onSelectRun: (runId: string) => void;
  onResumeRun: (runId: string) => void;
  onCreateTask: (task: string) => Promise<void>;
  onCreateInvestigation: (files: { plan: string; sources: string; script: string }) => Promise<void>;
  toggles: FeatureToggles;
  onToggle: (key: keyof FeatureToggles, value: boolean) => void;
  busy: boolean;
}

function statusBadge(status: string): { cls: string; symbol: string; text: string } {
  switch (status) {
    case 'PASS':
      return { cls: 'status-pass', symbol: '✓', text: 'PASS' };
    case 'FAIL':
      return { cls: 'status-fail', symbol: '✕', text: 'FAIL' };
    case 'RUNNING':
      return { cls: 'status-running', symbol: '●', text: 'RUNNING' };
    case 'WAITING_APPROVAL':
      return { cls: 'status-waiting', symbol: '◉', text: 'APPROVAL' };
    case 'PENDING':
      return { cls: 'status-pending', symbol: '…', text: 'PENDING' };
    default:
      return { cls: 'status-pending', symbol: '!', text: status };
  }
}

/** 左栏：Workspace 选择、新建任务、历史 Runs 与能力开关。 */
export function Sidebar({
  workspace,
  onPickWorkspace,
  capabilities,
  runs,
  selectedRunId,
  onSelectRun,
  onResumeRun,
  onCreateTask,
  onCreateInvestigation,
  toggles,
  onToggle,
  busy,
}: SidebarProps): React.JSX.Element {
  const [taskText, setTaskText] = useState('');
  const [creating, setCreating] = useState(false);
  const [mode, setMode] = useState<'coding' | 'investigation'>('investigation');
  const [planPath, setPlanPath] = useState('plan.json');
  const [sourcesPath, setSourcesPath] = useState('sources.json');
  const [scriptPath, setScriptPath] = useState('analysis.json');
  const skillCount = capabilities?.skills.length ?? 0;
  const knowledgeCount = capabilities?.knowledge.documents ?? 0;
  const mcpCount = capabilities?.mcp_servers.length ?? 0;

  const handleCreate = async (): Promise<void> => {
    const task = taskText.trim();
    if (creating || (mode === 'coding' && !task)) return;
    setCreating(true);
    try {
      if (mode === 'investigation') {
        await onCreateInvestigation({ plan: planPath.trim(), sources: sourcesPath.trim(), script: scriptPath.trim() });
      } else {
        await onCreateTask(task);
        setTaskText('');
      }
    } finally {
      setCreating(false);
    }
  };

  return (
    <aside className="sidebar">
      <div className="panel-title">工作区</div>
      <div className="workspace-box" title={workspace}>
        <span className="workspace-path">{workspace || '未选择目录'}</span>
        <button type="button" className="link-button" onClick={onPickWorkspace}>
          切换
        </button>
      </div>

      <div className="new-task">
        <select className="trace-filter-select" aria-label="任务模式" value={mode} onChange={(event) => setMode(event.target.value as 'coding' | 'investigation')}>
          <option value="investigation">本地只读调查</option>
          <option value="coding">编码兼容任务</option>
        </select>
        {mode === 'investigation' ? <>
          <label>调查计划<input className="task-input" aria-label="调查计划路径" value={planPath} onChange={(event) => setPlanPath(event.target.value)} /></label>
          <label>数据源登记<input className="task-input" aria-label="数据源登记路径" value={sourcesPath} onChange={(event) => setSourcesPath(event.target.value)} /></label>
          <label>离线分析剧本<input className="task-input" aria-label="分析剧本路径" value={scriptPath} onChange={(event) => setScriptPath(event.target.value)} /></label>
          <p className="empty-hint">路径相对于工作区，仅访问登记的本地文件。分析使用预置答案，不执行修复。</p>
        </> : <textarea
          className="task-input"
          placeholder="描述排障任务，例如：修复 calc.py 中 ZeroDivisionError 导致的 pytest 失败"
          value={taskText}
          rows={3}
          onChange={(e) => setTaskText(e.target.value)}
          onKeyDown={(e) => {
            if (e.key === 'Enter' && (e.ctrlKey || e.metaKey)) {
              void handleCreate();
            }
          }}
        />}
        <button
          type="button"
          className="primary-button"
          disabled={busy || creating || !workspace || (mode === 'coding' ? !taskText.trim() : !planPath.trim() || !sourcesPath.trim() || !scriptPath.trim())}
          onClick={() => void handleCreate()}
        >
          {creating ? '创建中…' : mode === 'investigation' ? '+ 新建只读调查' : '+ 新建编码任务'}
        </button>
      </div>

      <div className="panel-title">历史 Runs</div>
      <div className="runs-list">
        {runs.length === 0 && <div className="empty-hint">暂无运行记录</div>}
        {runs.map((run) => {
          const badge = statusBadge(run.status);
          const selected = run.run_id === selectedRunId;
          return (
            <div
              key={run.run_id}
              className={`run-item ${selected ? 'selected' : ''}`}
              onClick={() => onSelectRun(run.run_id)}
            >
              <div className="run-item-head">
                <span className={`run-status ${badge.cls}`}>{badge.symbol}</span>
                <span className="run-id" title={run.run_id}>
                  {run.run_id}
                </span>
                <span className={`badge ${badge.cls}`}>{badge.text}</span>
              </div>
              <div className="run-item-sub">
                <span>{run.started_at ? formatTime(run.started_at) : '—'}</span>
                <span>#{run.last_seq}</span>
                {run.current_stage && <span>{run.current_stage}</span>}
              </div>
              {run.status === 'WAITING_APPROVAL' && (
                <div className="run-item-hint">等待人工审批</div>
              )}
              {run.status === 'RUNNING' && (
                <button
                  type="button"
                  className="resume-button"
                  onClick={(e) => {
                    e.stopPropagation();
                    onResumeRun(run.run_id);
                  }}
                >
                  ▶ Resume 续跑
                </button>
              )}
            </div>
          );
        })}
      </div>

      <div className="panel-title">能力开关 (A/B)</div>
      <div className="toggles">
        <label className="toggle-row">
          <input
            type="checkbox"
            checked={toggles.skills}
            onChange={(e) => onToggle('skills', e.target.checked)}
          />
          <span>Skills ({skillCount})</span>
        </label>
        <label className="toggle-row">
          <input
            type="checkbox"
            checked={toggles.knowledge}
            onChange={(e) => onToggle('knowledge', e.target.checked)}
          />
          <span>FTS5 知识库 ({knowledgeCount})</span>
        </label>
        <label className="toggle-row">
          <input
            type="checkbox"
            checked={toggles.mcp}
            onChange={(e) => onToggle('mcp', e.target.checked)}
          />
          <span>MCP ({mcpCount} server)</span>
        </label>
        <label className="toggle-row">
          <input
            type="checkbox"
            checked={toggles.requireApproval}
            onChange={(e) => onToggle('requireApproval', e.target.checked)}
          />
          <span>高危操作需审批</span>
        </label>
      </div>
    </aside>
  );
}

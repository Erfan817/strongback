import { useState } from 'react';
import type { EventRecord } from '../types';
import { extractSources, formatTime, kindLabel, prettyJson, summarizeEvent } from '../format';
import { STAGE_ORDER } from '../runState';

interface TracePanelProps {
  events: EventRecord[];
  selectedSeq: number | null;
  onSelectSeq: (seq: number | null) => void;
  offlineReplay: boolean;
  injectedSkills: Record<string, string[]>;
}

type TraceFilter = 'all' | 'stage' | 'model' | 'tool' | 'approval' | 'lifecycle' | 'diagnostic';

const FILTER_OPTIONS: Array<{ value: TraceFilter; label: string }> = [
  { value: 'all', label: '全部事件' },
  { value: 'stage', label: '阶段流转' },
  { value: 'model', label: '模型推理' },
  { value: 'tool', label: '工具调用' },
  { value: 'approval', label: '人工审批' },
  { value: 'lifecycle', label: '任务生命周期' },
  { value: 'diagnostic', label: '调查与证据' },
];

function matchesFilter(event: EventRecord, filter: TraceFilter): boolean {
  if (filter === 'all') return true;
  if (filter === 'stage') return event.kind.startsWith('stage/');
  if (filter === 'model') return event.kind === 'model/reply';
  if (filter === 'tool') return event.kind.startsWith('tool/');
  if (filter === 'approval') return event.kind.startsWith('approval/');
  if (filter === 'diagnostic') return /^(incident|evidence|timeline|hypothesis|diagnosis|remediation|validation)\//.test(event.kind);
  return event.kind.startsWith('run/');
}

function injectedSkillsFor(event: EventRecord, map: Record<string, string[]>): string[] {
  const direct = event.payload.skill;
  if (typeof direct === 'string' && direct) return [direct];
  if (event.kind === 'stage/start') return map[event.stage] ?? [];
  return [];
}

/** 右栏：Trace 时间线（可按事件类型筛选）+ 节点 Payload / 注入 Skill / 知识库来源透视。 */
export function TracePanel({
  events,
  selectedSeq,
  onSelectSeq,
  offlineReplay,
  injectedSkills,
}: TracePanelProps): React.JSX.Element {
  const [filter, setFilter] = useState<TraceFilter>('all');
  const visibleEvents = events.filter((event) => matchesFilter(event, filter));
  const selected = events.find((e) => e.seq === selectedSeq) ?? null;
  const sources = selected ? extractSources(selected) : [];
  const skills = selected ? injectedSkillsFor(selected, injectedSkills) : [];

  return (
    <aside className="trace-panel">
      <div className="trace-header">
        <span className="panel-title">Trace 透视</span>
        <span className={`badge ${offlineReplay ? 'status-waiting' : 'status-running'}`}>
          {offlineReplay ? '回放' : '实时'}
        </span>
      </div>

      <div className="trace-filter">
        <select
          className="trace-filter-select"
          value={filter}
          onChange={(e) => setFilter(e.target.value as TraceFilter)}
          aria-label="事件类型筛选"
        >
          {FILTER_OPTIONS.map((opt) => (
            <option key={opt.value} value={opt.value}>
              {opt.label}
            </option>
          ))}
        </select>
        <span className="trace-filter-count">
          {visibleEvents.length}/{events.length}
        </span>
      </div>

      <div className="trace-list">
        {visibleEvents.length === 0 && (
          <div className="empty-hint">{events.length === 0 ? '暂无事件' : '当前筛选无匹配事件'}</div>
        )}
        {visibleEvents.map((event) => (
          <button
            key={event.seq}
            type="button"
            className={`trace-item ${event.seq === selectedSeq ? 'selected' : ''}`}
            onClick={() => onSelectSeq(event.seq === selectedSeq ? null : event.seq)}
          >
            <span className="trace-seq">#{String(event.seq).padStart(2, '0')}</span>
            <span className={`trace-kind kind-${event.kind.replace('/', '-')}`}>
              {kindLabel(event)}
            </span>
            <span className="trace-time">{formatTime(event.ts)}</span>
            <span className="trace-summary">{summarizeEvent(event)}</span>
          </button>
        ))}
      </div>

      <div className="trace-detail">
        <div className="panel-title">节点详情</div>
        {!selected && <div className="empty-hint">点击左侧任意事件查看 Payload、注入 Skill 与来源引用</div>}
        {selected && (
          <>
            <div className="detail-row">
              <span className="detail-label">事件</span>
              <span>
                #{selected.seq} · {kindLabel(selected)} · {selected.stage}
              </span>
            </div>
            <div className="detail-row">
              <span className="detail-label">时间</span>
              <span>{selected.ts}</span>
            </div>
            {skills.length > 0 && (
              <div className="detail-row">
                <span className="detail-label">注入 Skill</span>
                <span className="skill-chips">
                  {skills.map((name) => (
                    <span key={name} className="skill-chip">
                      {name}
                    </span>
                  ))}
                </span>
              </div>
            )}
            {sources.length > 0 && (
              <div className="detail-row">
                <span className="detail-label">来源引用</span>
                <span className="source-links">
                  {sources.map((url) => (
                    <a key={url} href={url} target="_blank" rel="noreferrer noopener">
                      {url}
                    </a>
                  ))}
                </span>
              </div>
            )}
            <pre className="detail-payload">{prettyJson(selected.payload)}</pre>
          </>
        )}
        <div className="stage-catalog">
          {STAGE_ORDER.map((stage) => (
            <span key={stage} className="catalog-chip">
              {stage}: {(injectedSkills[stage] ?? []).join(', ') || '无 Skill'}
            </span>
          ))}
        </div>
      </div>
    </aside>
  );
}

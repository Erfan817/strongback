import { STAGE_LABELS, STAGE_ORDER } from '../runState';
import type { RunState } from '../types';

interface StageBarProps {
  state: RunState;
}

/** 中栏顶部四阶段进度条：展示完成 / 当前 / 待执行与重试计数。 */
export function StageBar({ state }: StageBarProps): React.JSX.Element {
  const terminal = state.status === 'PASS' || state.status === 'FAIL';
  return (
    <div className="stage-bar">
      {STAGE_ORDER.map((stage, index) => {
        const done = state.completedStages.includes(stage);
        const active = !done && state.currentStage === stage && !terminal;
        const cls = ['stage-node', done ? 'done' : '', active ? 'active' : '']
          .filter(Boolean)
          .join(' ');
        return (
          <div className="stage-item" key={stage}>
            <div className={cls}>
              <span className="stage-index">{done ? '✓' : index + 1}</span>
              <span className="stage-label">{STAGE_LABELS[stage]}</span>
            </div>
            {index < STAGE_ORDER.length - 1 && (
              <div className={`stage-connector ${done ? 'done' : ''}`} />
            )}
          </div>
        );
      })}
      <div className="stage-meta">
        <span className={`badge status-${state.status.toLowerCase()}`}>{state.status}</span>
        {state.retryCount > 0 && (
          <span className="badge retry-badge">Retry {state.retryCount}/2</span>
        )}
        <span className="token-counter">Token {state.totalTokens}</span>
      </div>
    </div>
  );
}

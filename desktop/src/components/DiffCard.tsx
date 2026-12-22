import type { EventRecord } from '../types';

interface DiffCardProps {
  event: EventRecord;
}

/** 精准编辑调用的行级 Diff 预览（基于 edit_file 的 old_string / new_string 参数）。 */
export function DiffCard({ event }: DiffCardProps): React.JSX.Element {
  const args = (event.payload.args ?? {}) as Record<string, unknown>;
  const path = typeof args.path === 'string' ? args.path : '';
  const oldText = typeof args.old_string === 'string' ? args.old_string : '';
  const newText = typeof args.new_string === 'string' ? args.new_string : '';
  const removed = oldText.split(/\r?\n/).filter((line, _, arr) => !(line === '' && arr.length === 1));
  const added = newText.split(/\r?\n/).filter((line, _, arr) => !(line === '' && arr.length === 1));

  return (
    <div className="diff-card">
      <div className="diff-head">
        <span className="tool-tag call">DIFF</span>
        <span className="diff-path">{path || '（未指定文件）'}</span>
        <span className="diff-stat diff-del">-{removed.length}</span>
        <span className="diff-stat diff-add">+{added.length}</span>
      </div>
      <pre className="diff-body">
        {removed.map((line, idx) => (
          <div key={`d-${idx}`} className="diff-line diff-removed">
            <span className="diff-sign">-</span>
            <span className="diff-text">{line || ' '}</span>
          </div>
        ))}
        {added.map((line, idx) => (
          <div key={`a-${idx}`} className="diff-line diff-added">
            <span className="diff-sign">+</span>
            <span className="diff-text">{line || ' '}</span>
          </div>
        ))}
      </pre>
    </div>
  );
}

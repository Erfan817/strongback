import { useState } from 'react';
import type { PendingApproval } from '../types';
import { prettyJson } from '../format';

interface ApprovalBarProps {
  pending: PendingApproval;
  disabled: boolean;
  onDecide: (approved: boolean, reason: string) => Promise<void>;
}

/** 中栏人工审批条：展示待审批工具与参数，允许或拒绝并回传原因。 */
export function ApprovalBar({ pending, disabled, onDecide }: ApprovalBarProps): React.JSX.Element {
  const [reason, setReason] = useState('');
  const [submitting, setSubmitting] = useState(false);

  const decide = async (approved: boolean): Promise<void> => {
    if (submitting) return;
    setSubmitting(true);
    try {
      await onDecide(approved, reason.trim());
      setReason('');
    } finally {
      setSubmitting(false);
    }
  };

  return (
    <div className="approval-bar">
      <div className="approval-head">
        <span className="approval-dot" />
        <strong>待审批：{pending.tool ?? '未知工具'}</strong>
        <span className="approval-meta">
          阶段 {pending.stage} · #{pending.seq}
          {pending.approval_id ? ` · ${pending.approval_id}` : ''}
        </span>
      </div>
      <pre className="approval-args">{prettyJson(pending.args)}</pre>
      <div className="approval-actions">
        <input
          type="text"
          className="reason-input"
          placeholder="拒绝原因（可选）"
          value={reason}
          onChange={(e) => setReason(e.target.value)}
        />
        <button
          type="button"
          className="danger-button"
          disabled={disabled || submitting}
          onClick={() => void decide(false)}
        >
          拒绝
        </button>
        <button
          type="button"
          className="success-button"
          disabled={disabled || submitting}
          onClick={() => void decide(true)}
        >
          允许执行
        </button>
      </div>
    </div>
  );
}

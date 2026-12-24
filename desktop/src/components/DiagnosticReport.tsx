import type { DiagnosticSnapshot } from '../types';
import { prettyJson } from '../format';

interface DiagnosticReportProps {
  snapshot: DiagnosticSnapshot;
  onSelectEvidence: (evidenceId: string) => void;
}

/** 只读调查报告，证据引用可定位右栏的原始查询结果事件。 */
export function DiagnosticReport({ snapshot, onSelectEvidence }: DiagnosticReportProps): React.JSX.Element {
  const incident = snapshot.incident;
  const root = snapshot.diagnosis ? snapshot.hypotheses[snapshot.diagnosis.root_cause_id] : null;
  const evidenceLinks = (ids: string[]): React.JSX.Element => (
    <span className="diagnostic-evidence-links">
      {ids.map((id) => <button key={id} type="button" className="link-button" onClick={() => onSelectEvidence(id)}>{id}</button>)}
    </span>
  );

  return (
    <section className="diagnostic-report" aria-label="调查报告">
      <h2>{incident?.title ?? '故障调查'}</h2>
      {incident && <p className="diagnostic-context">{incident.service} · {incident.environment} · {incident.time_range.start} — {incident.time_range.end}</p>}
      <p>只读调查 · 修复建议需要独立审批，此处不执行配置或代码修改。</p>
      {incident && <ul>{incident.symptoms.map((symptom, index) => <li key={index}>{symptom}</li>)}</ul>}

      <h3>根因分析</h3>
      {root ? <p><strong>{root.statement}</strong> · 模型置信度 {root.confidence.toFixed(2)}</p> : <p>尚未形成诊断结论。</p>}
      {snapshot.diagnosis && <>
        <h4>记录事实</h4>
        <ul>{snapshot.diagnosis.facts.map((fact, index) => <li key={index}>{fact}</li>)}</ul>
        {evidenceLinks(snapshot.diagnosis.evidence_ids)}
        {snapshot.diagnosis.uncertainties.length > 0 && <>
          <h4>不确定因素</h4>
          <ul>{snapshot.diagnosis.uncertainties.map((item, index) => <li key={index}>{item}</li>)}</ul>
        </>}
      </>}

      {Object.values(snapshot.hypotheses).map((hypothesis) => <details key={hypothesis.hypothesis_id}>
        <summary>{hypothesis.statement}{snapshot.diagnosis?.excluded_hypothesis_ids.includes(hypothesis.hypothesis_id) ? ' · 已排除' : ''}</summary>
        <p>支持证据 {evidenceLinks(hypothesis.evidence_for)}</p>
        <p>反证 {evidenceLinks(hypothesis.evidence_against)}</p>
        {hypothesis.predictions.length > 0 && <p>预测 {hypothesis.predictions.join('、')}</p>}
        {hypothesis.next_queries.length > 0 && <p>后续查询 {hypothesis.next_queries.join('、')}</p>}
      </details>)}

      <h3>时间线与证据</h3>
      {snapshot.timeline.length === 0 && <p>尚无时间线条目。</p>}
      <ol>{snapshot.timeline.map((entry) => <li key={entry.evidence_id}>
        <p>{entry.time_range.start} — {entry.time_range.end}</p>
        <p>{entry.summary} {evidenceLinks([entry.evidence_id])}</p>
      </li>)}</ol>
      {Object.values(snapshot.evidence).map((item) => <details key={item.evidence_id}>
        <summary>{item.evidence_id} · {item.summary}</summary>
        <p>{item.source_type} / {item.source_name} · {item.query_type} · {item.redacted ? '已按连接器规则脱敏' : '未脱敏'}</p>
        <p>观测时间 {item.observed_at}</p>
        <pre>{prettyJson(item.content)}</pre>
        {evidenceLinks([item.evidence_id])}
      </details>)}
      {Object.values(snapshot.observations).filter((item) => !item.ok).map((item) => <p key={item.query_id} role="status">
        查询 {item.query_id} 未成功 · {item.error?.code} · {item.error?.message}
      </p>)}

      <details>
        <summary>查询审计</summary>
        {Object.values(snapshot.observations).map((item) => <p key={item.query_id}>
          {item.query_id} · {snapshot.query_connectors[item.query_id]} · {item.ok ? '成功' : '失败'}
          {item.stats ? ` · ${item.stats.elapsed_ms.toFixed(1)} ms · ${item.stats.evidence_count} 条证据 · ${item.stats.result_bytes} 字节` : ' · 历史记录未采集规模统计'}
          {item.next_cursor && <span> · 尚有后续分页，不能视为完整结果</span>}
        </p>)}
      </details>

      <h3>修复建议与验证</h3>
      <p>{snapshot.remediation?.summary ?? '尚无修复建议。'}</p>
      {snapshot.validation_result ? <>
        <p><strong>{snapshot.validation_result.status}</strong> · {snapshot.validation_result.summary}</p>
        {evidenceLinks(snapshot.validation_result.evidence_ids)}
        <p>该结果仅代表登记证据的指标检查，不证明修复动作已执行或生产环境已恢复。</p>
      </> : <p>尚未完成指标验证。</p>}
    </section>
  );
}

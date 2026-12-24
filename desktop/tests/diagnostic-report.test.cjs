/** 验证真实报告组件的空态、根因/反证展示、验证边界及文本转义。 */
const test = require('node:test');
const assert = require('node:assert/strict');
const React = require('react');
const { renderToStaticMarkup } = require('react-dom/server');
const { DiagnosticReport } = require('../dist-test/components/DiagnosticReport.js');
const { summarizeEvent } = require('../dist-test/format.js');

function snapshot() {
  return {
    incident: { incident_id: 'inc', title: '<script>private()</script>', service: 'orders', environment: 'demo',
      time_range: { start: '2026-12-24T10:00:00Z', end: '2026-12-24T10:10:00Z' }, symptoms: ['请求超时'] },
    queries: {}, query_connectors: {}, observations: {}, evidence: {}, hypotheses: {}, timeline: [],
    diagnosis: null, remediation: null, validation_plan: null, validation_result: null, last_seq: 1,
  };
}

test('调查空态安全转义外部文本且不宣称恢复', () => {
  const html = renderToStaticMarkup(React.createElement(DiagnosticReport, { snapshot: snapshot(), onSelectEvidence() {} }));
  assert.match(html, /尚未形成诊断结论/);
  assert.match(html, /尚未完成指标验证/);
  assert.match(html, /&lt;script&gt;/);
  assert.equal(html.includes('<script>'), false);
});

test('显示根因、反证和不确定因素并明确指标验证边界', () => {
  const data = snapshot();
  data.hypotheses = {
    root: { hypothesis_id: 'root', statement: '连接池缩小', confidence: 0.8, evidence_for: ['ev-1'], evidence_against: [], predictions: [], next_queries: [] },
    excluded: { hypothesis_id: 'excluded', statement: '数据库锁等待', confidence: 0.1, evidence_for: [], evidence_against: ['ev-2'], predictions: [], next_queries: [] },
  };
  data.diagnosis = { root_cause_id: 'root', evidence_ids: ['ev-1', 'ev-2'], facts: ['配置已变更'],
    excluded_hypothesis_ids: ['excluded'], uncertainties: ['没有真实生产数据'] };
  data.validation_result = { validation_id: 'v', status: 'PASS', evidence_ids: ['after'], summary: '指标满足阈值' };
  const html = renderToStaticMarkup(React.createElement(DiagnosticReport, { snapshot: data, onSelectEvidence() {} }));
  for (const text of ['连接池缩小', '已排除', '没有真实生产数据', 'ev-1', 'ev-2', '不证明修复动作已执行或生产环境已恢复']) {
    assert.ok(html.includes(text), text);
  }
});

test('报告保留新查询审计以及历史缺省统计说明', () => {
  const data = snapshot();
  data.query_connectors = { q1: 'local-logs', q2: 'local-config' };
  data.observations = {
    q1: { query_id: 'q1', ok: true, evidence: [], error: null, next_cursor: 'remaining-page', stats: { elapsed_ms: 2.5, evidence_count: 0, result_bytes: 2 } },
    q2: { query_id: 'q2', ok: false, evidence: [], error: { code: 'TIMEOUT', message: '查询超时' }, stats: null },
  };
  const html = renderToStaticMarkup(React.createElement(DiagnosticReport, { snapshot: data, onSelectEvidence() {} }));
  for (const text of ['查询审计', '2.5 ms', '0 条证据', '2 字节', '历史记录未采集规模统计', 'TIMEOUT', '尚有后续分页']) {
    assert.ok(html.includes(text), text);
  }
});

test('调查事件摘要包含查询标识、失败与证据规模', () => {
  assert.match(summarizeEvent({ kind: 'evidence/result', payload: { observation: { query_id: 'q', ok: true, evidence: [{}] } } }), /q.*1 条证据/);
  assert.match(summarizeEvent({ kind: 'evidence/result', payload: { observation: { query_id: 'q', ok: false, error: { code: 'TIMEOUT' } } } }), /TIMEOUT/);
  assert.match(summarizeEvent({ kind: 'validation/finished', payload: { result: { status: 'INCONCLUSIVE', summary: '证据不足' } } }), /INCONCLUSIVE.*证据不足/);
});

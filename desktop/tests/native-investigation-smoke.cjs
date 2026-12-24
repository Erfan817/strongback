/** 启动真实 Electron、preload 与 Python Sidecar，验证本地调查创建和证据回放。 */
const { app } = require('electron');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');

const desktop = path.resolve(__dirname, '..');
const root = process.env.STRONGBACK_SMOKE_ROOT;
if (!root) throw new Error('请通过 npm run test:native 启动隔离验证');
app.setPath('userData', path.join(root, 'user'));
process.env.STRONGBACK_RUNS_DIR = path.join(root, 'runs');
process.env.STRONGBACK_MCP_CONFIG = path.join(root, 'no-mcp.json');
delete process.env.STRONGBACK_AUTO_RUN;
const screenshot = process.env.STRONGBACK_SMOKE_SCREENSHOT;
let failed = false;
let passed = false;
const timeout = setTimeout(() => {
  console.error('原生调查冒烟验证超时');
  failed = true;
  app.quit();
}, 60000);
timeout.unref();

async function until(window, expression) {
  const deadline = Date.now() + 30000;
  while (Date.now() < deadline) {
    if (window.isDestroyed()) throw new Error('验证窗口提前关闭');
    if (await window.webContents.executeJavaScript(expression)) return;
    await new Promise((resolve) => setTimeout(resolve, 50));
  }
  throw new Error('等待窗口调查状态超时');
}

app.on('browser-window-created', (_event, window) => {
  window.webContents.once('did-finish-load', async () => {
    try {
      const preferences = window.webContents.getLastWebPreferences();
      assert.equal(preferences.contextIsolation, true);
      assert.equal(preferences.nodeIntegration, false);
      assert.equal(preferences.sandbox, true);
      await until(window, `document.querySelector('.sidecar-ready') !== null && !document.querySelector('.primary-button').disabled`);
      const workspace = await window.webContents.executeJavaScript('window.strongbackHost.getDefaultWorkspace()');
      assert.equal(path.basename(workspace), 'local_incident');
      assert.equal(await window.webContents.executeJavaScript('typeof require'), 'undefined');
      await window.webContents.executeJavaScript(`document.querySelector('.primary-button').click()`);
      await until(window, `document.querySelector('[aria-label="调查报告"]')?.textContent.includes('修复后数值指标通过阈值检查') === true && document.querySelector('.offline-banner') !== null`);
      await window.webContents.executeJavaScript(`Array.from(document.querySelectorAll('.diagnostic-evidence-links button')).find(button => button.textContent === 'config-config-before').click()`);
      await until(window, `document.querySelector('.detail-payload')?.textContent.includes('config-config-before') === true`);
      const payload = await window.webContents.executeJavaScript(`document.querySelector('.detail-payload').textContent`);
      assert.equal(payload.includes('synthetic-before-password'), false);
      assert.equal(payload.includes('synthetic-after-password'), false);
      if (screenshot) fs.writeFileSync(screenshot, (await window.webContents.capturePage()).toPNG());
      // 创建不自动执行的兼容运行，验证主动 Replay 会关闭 SSE，而返回实时可补回迟到事件。
      const runtime = await window.webContents.executeJavaScript('window.strongbackHost.getRuntimeConfig()');
      const runId = 'replay-subscription-check';
      const response = await fetch(`${runtime.baseUrl}/api/runs`, {
        method: 'POST', headers: { Authorization: `Bearer ${runtime.token}`, 'Content-Type': 'application/json' },
        body: JSON.stringify({ run_id: runId, task: '验证离线订阅隔离', workspace }),
      });
      assert.equal(response.status, 201);
      const file = path.join(root, 'runs', runId, 'events.jsonl');
      const initial = JSON.parse(fs.readFileSync(file, 'utf8').trim());
      const append = (seq, kind, stage, payload) => {
        fs.appendFileSync(file, JSON.stringify({ ...initial, seq, kind, stage, payload }) + '\n');
      };
      append(2, 'stage/start', 'issue_diagnosis', {});
      // 重新进入当前视图会刷新历史运行列表，不改变工作区。
      window.webContents.reload();
      await until(window, `Array.from(document.querySelectorAll('.run-item')).some(item => item.textContent.includes('${runId}'))`);
      await window.webContents.executeJavaScript(`Array.from(document.querySelectorAll('.run-item')).find(item => item.textContent.includes('${runId}')).click()`);
      await until(window, `document.querySelector('.live-banner') !== null && document.querySelectorAll('.event-card').length === 2`);
      await window.webContents.executeJavaScript(`document.querySelector('.center-header-actions button').click()`);
      await until(window, `document.querySelector('.offline-banner') !== null && document.querySelectorAll('.event-card').length === 2`);
      append(3, 'model/reply', 'issue_diagnosis', { text: '迟到事件', tokens: 1 });
      // 留出三个服务端 SSE 轮询周期，观察迟到事件不会覆盖离线快照。
      await new Promise((resolve) => setTimeout(resolve, 300));
      assert.equal(await window.webContents.executeJavaScript(`document.querySelectorAll('.event-card').length`), 2);
      await window.webContents.executeJavaScript(`document.querySelector('.center-header-actions button').click()`);
      await until(window, `document.querySelector('.live-banner') !== null && document.querySelectorAll('.event-card').length === 3`);
      passed = true;
      console.log(JSON.stringify({ ok: true, nativeElectron: true, sandbox: true, screenshot: screenshot ?? null }));
    } catch (error) {
      console.error(error.stack);
      failed = true;
    } finally {
      clearTimeout(timeout);
      app.quit();
    }
  });
});

app.on('will-quit', () => {
  if (failed || !passed) app.exit(1);
});
require(path.join(desktop, 'dist-electron', 'main.js'));

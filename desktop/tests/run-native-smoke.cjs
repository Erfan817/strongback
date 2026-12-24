/** 在 Electron 完全退出后清理临时目录，并透传真实退出码。 */
const { spawn } = require('node:child_process');
const fs = require('node:fs');
const os = require('node:os');
const path = require('node:path');
const root = fs.mkdtempSync(path.join(os.tmpdir(), 'strongback-native-smoke-'));
const environment = { ...process.env, STRONGBACK_SMOKE_ROOT: root };
delete environment.ELECTRON_RUN_AS_NODE;
const child = spawn(require('electron'), [path.join(__dirname, 'native-investigation-smoke.cjs')], {
  env: environment, stdio: 'inherit', windowsHide: false,
});
child.on('error', (error) => {
  console.error('无法启动原生调查验证', error.message);
  process.exitCode = 1;
});
child.on('close', (code) => {
  fs.rm(root, { recursive: true, force: true, maxRetries: 20, retryDelay: 100 }, (error) => {
    if (error) console.error('原生冒烟临时目录清理失败', error.message);
    process.exitCode = error || code !== 0 ? 1 : 0;
  });
});

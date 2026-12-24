/** 离线验证默认调查示例复制及已有用户文件保护。 */
const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const os = require('node:os');
const path = require('node:path');
const { resolveDemoWorkspace } = require('../dist-electron/demo-workspace.js');

function fixture(context) {
  const root = fs.mkdtempSync(path.join(os.tmpdir(), 'strongback-desktop-'));
  context.after(() => fs.rmSync(root, { recursive: true, force: true }));
  return { root, packaged: true, repoRoot: path.join(root, 'repo'),
    resourcesRoot: path.join(root, 'resources'), userData: path.join(root, 'user') };
}

function writeFile(file, content) {
  fs.mkdirSync(path.dirname(file), { recursive: true });
  fs.writeFileSync(file, content);
}

test('开发态默认选择本地调查目录', (context) => {
  const options = fixture(context);
  const local = path.join(options.repoRoot, 'examples', 'local_incident');
  writeFile(path.join(local, 'plan.json'), '{}');
  assert.equal(resolveDemoWorkspace({ ...options, packaged: false }), local);
});

test('打包态复制两个演示且不覆盖已有用户文件', (context) => {
  const options = fixture(context);
  for (const name of ['local_incident', 'demo_py_workspace']) {
    writeFile(path.join(options.resourcesRoot, 'sidecar', 'examples', name, 'source.txt'), 'bundled');
  }
  const local = path.join(options.userData, 'local_incident');
  assert.equal(resolveDemoWorkspace(options), local);
  assert.equal(fs.readFileSync(path.join(local, 'source.txt'), 'utf8'), 'bundled');
  writeFile(path.join(local, 'source.txt'), 'user-edited');
  resolveDemoWorkspace(options);
  assert.equal(fs.readFileSync(path.join(local, 'source.txt'), 'utf8'), 'user-edited');
  assert.equal(fs.readFileSync(path.join(options.userData, 'demo_py_workspace', 'source.txt'), 'utf8'), 'bundled');
});

test('缺失内置资源时明确报错', (context) => {
  assert.throws(() => resolveDemoWorkspace(fixture(context)), /缺少内置本地调查示例/);
});

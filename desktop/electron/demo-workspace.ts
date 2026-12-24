/** 解析默认调查工作区，打包态保留已有用户副本并同时提供编码演示。 */

import fs from 'node:fs';
import path from 'node:path';

interface DemoWorkspaceOptions {
  packaged: boolean;
  repoRoot: string;
  resourcesRoot: string;
  userData: string;
}

export function resolveDemoWorkspace(options: DemoWorkspaceOptions): string {
  if (!options.packaged) {
    const local = path.join(options.repoRoot, 'examples', 'local_incident');
    return fs.existsSync(local) ? local : options.repoRoot;
  }
  for (const name of ['local_incident', 'demo_py_workspace']) {
    const target = path.join(options.userData, name);
    const source = path.join(options.resourcesRoot, 'sidecar', 'examples', name);
    if (!fs.existsSync(target) && fs.existsSync(source)) {
      fs.mkdirSync(options.userData, { recursive: true });
      fs.cpSync(source, target, { recursive: true });
    }
  }
  const local = path.join(options.userData, 'local_incident');
  if (!fs.existsSync(local)) {
    throw new Error('缺少内置本地调查示例，请检查安装资源');
  }
  return local;
}

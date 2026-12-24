/**
 * Python Sidecar 进程管理器（主进程侧）。
 * 启动 `python -m strongback serve --port 0 --parent-pid <electron_pid>`，
 * 解析 stdout 单行 `STRONGBACK_READY {"port": <int>, "pid": <int>}` 握手，
 * 退出时先 `POST /api/shutdown`，超时 2000ms 强杀进程树。
 */

import { app } from 'electron';
import { spawn, type ChildProcess } from 'node:child_process';
import { randomBytes } from 'node:crypto';
import { EventEmitter } from 'node:events';
import fs from 'node:fs';
import path from 'node:path';

export interface SidecarReadyInfo {
  port: number;
  pid: number;
}

export interface SidecarStatus {
  state: 'stopped' | 'starting' | 'ready' | 'error';
  port: number | null;
  pid: number | null;
  error: string | null;
}

const READY_PATTERN = /^STRONGBACK_READY (\{.*\})$/;
const STARTUP_TIMEOUT_MS = 15_000;
const SHUTDOWN_HTTP_TIMEOUT_MS = 2_000;
const FORCE_KILL_GRACE_MS = 1_000;

/** 计算仓库根目录：开发期为 desktop 上一级；打包后可执行文件所在目录的回退路径。 */
export function resolveRepoRoot(): string {
  const candidate = path.resolve(__dirname, '..', '..');
  if (fs.existsSync(path.join(candidate, 'src', 'strongback', '__main__.py'))) {
    return candidate;
  }
  return process.env.STRONGBACK_REPO_ROOT || process.cwd();
}

function resolvePythonExecutable(repoRoot: string): string {
  if (process.env.STRONGBACK_PYTHON) {
    return process.env.STRONGBACK_PYTHON;
  }
  const venvPython =
    process.platform === 'win32'
      ? path.join(repoRoot, '.venv', 'Scripts', 'python.exe')
      : path.join(repoRoot, '.venv', 'bin', 'python');
  if (fs.existsSync(venvPython)) {
    return venvPython;
  }
  return process.platform === 'win32' ? 'python' : 'python3';
}

interface SidecarLaunchConfig {
  /** 仅开发态使用：仓库根目录；打包态为 resources/sidecar。 */
  repoRoot: string;
  runsDir: string;
  skillsDir: string | null;
  knowledgeDir: string | null;
  knowledgeDb: string | null;
  pythonExecutable: string;
  /** 非空表示直接执行 PyInstaller 打包的 Sidecar 可执行文件。 */
  sidecarExecutable: string | null;
  mcpConfigPath: string;
  pythonPath: string | null;
  cwd: string;
}

/** 解析启动配置：开发态走仓库内 python -m strongback，打包态优先使用内置 Sidecar exe。 */
function resolveLaunchConfig(repoRootOverride?: string): SidecarLaunchConfig {
  if (app.isPackaged) {
    const resourcesRoot = path.join(process.resourcesPath, 'sidecar');
    const userData = app.getPath('userData');
    fs.mkdirSync(userData, { recursive: true });
    const exeName = process.platform === 'win32' ? 'strongback-sidecar.exe' : 'strongback-sidecar';
    const bundledExe = path.join(resourcesRoot, exeName);
    const useBundledExe = !process.env.STRONGBACK_PYTHON && fs.existsSync(bundledExe);
    return {
      repoRoot: resourcesRoot,
      runsDir: path.join(userData, 'runs'),
      skillsDir: path.join(resourcesRoot, 'skills'),
      knowledgeDir: path.join(resourcesRoot, 'knowledge'),
      knowledgeDb: path.join(userData, 'knowledge.db'),
      pythonExecutable: process.env.STRONGBACK_PYTHON
        ? process.env.STRONGBACK_PYTHON
        : useBundledExe
          ? bundledExe
          : process.platform === 'win32'
            ? 'python'
            : 'python3',
      sidecarExecutable: useBundledExe ? bundledExe : null,
      mcpConfigPath:
        process.env.STRONGBACK_MCP_CONFIG || path.join(userData, 'mcp_servers.json'),
      pythonPath: useBundledExe ? null : path.join(resourcesRoot, 'src'),
      cwd: userData,
    };
  }

  const repoRoot = repoRootOverride ?? resolveRepoRoot();
  return {
    repoRoot,
    runsDir: process.env.STRONGBACK_RUNS_DIR || path.join(repoRoot, 'runs'),
    skillsDir: null,
    knowledgeDir: null,
    knowledgeDb: null,
    pythonExecutable: resolvePythonExecutable(repoRoot),
    sidecarExecutable: null,
    mcpConfigPath: process.env.STRONGBACK_MCP_CONFIG || path.join(repoRoot, 'mcp_servers.json'),
    pythonPath: path.join(repoRoot, 'src'),
    cwd: repoRoot,
  };
}

function killProcessTree(pid: number): void {
  if (process.platform === 'win32') {
    spawn('taskkill', ['/PID', String(pid), '/T', '/F'], {
      windowsHide: true,
      stdio: 'ignore',
    });
    return;
  }
  try {
    process.kill(pid, 'SIGKILL');
  } catch {
    // 进程已退出时忽略
  }
}

export class SidecarManager extends EventEmitter {
  private proc: ChildProcess | null = null;
  private stopping = false;
  private readonly token: string;
  private readonly launch: SidecarLaunchConfig;
  private _status: SidecarStatus = { state: 'stopped', port: null, pid: null, error: null };
  private stderrTail: string[] = [];

  constructor(repoRoot?: string) {
    super();
    this.launch = resolveLaunchConfig(repoRoot);
    this.token = randomBytes(32).toString('hex');
  }

  get status(): SidecarStatus {
    return this._status;
  }

  get bearerToken(): string {
    return this.token;
  }

  get baseUrl(): string | null {
    return this._status.port !== null ? `http://127.0.0.1:${this._status.port}` : null;
  }

  private setStatus(next: SidecarStatus): void {
    this._status = next;
    this.emit('status', next);
  }

  /** 启动 Sidecar 并等待 STRONGBACK_READY 握手；失败时抛出带 stderr 摘要的错误。 */
  start(): Promise<SidecarReadyInfo> {
    if (this.proc && this._status.state === 'ready' && this._status.port !== null && this._status.pid !== null) {
      return Promise.resolve({ port: this._status.port, pid: this._status.pid });
    }
    if (this.proc) {
      return Promise.reject(new Error('Sidecar 已在启动或运行中'));
    }

    this.stopping = false;
    this.stderrTail = [];
    this.setStatus({ state: 'starting', port: null, pid: null, error: null });

    const launch = this.launch;
    const python = launch.pythonExecutable;
    const mcpConfig = launch.mcpConfigPath;
    const args = [
      ...(launch.sidecarExecutable ? [] : ['-m', 'strongback']),
      'serve',
      '--host',
      '127.0.0.1',
      '--port',
      '0',
      '--parent-pid',
      String(process.pid),
      '--runs-dir',
      launch.runsDir,
      ...(fs.existsSync(mcpConfig) ? ['--mcp-config', mcpConfig] : []),
      ...(launch.skillsDir ? ['--skills-dir', launch.skillsDir] : []),
      ...(launch.knowledgeDir ? ['--knowledge-dir', launch.knowledgeDir] : []),
      ...(launch.knowledgeDb ? ['--knowledge-db', launch.knowledgeDb] : []),
      // 可选：设置 STRONGBACK_AUTO_RUN=1 后新建任务由后台自动执行四阶段流水线
      ...(process.env.STRONGBACK_AUTO_RUN === '1' ? ['--auto-run'] : []),
    ];

    const childEnv: NodeJS.ProcessEnv = {
      ...process.env,
      PYTHONUTF8: '1',
      STRONGBACK_TOKEN: this.token,
    };
    if (launch.pythonPath) {
      childEnv.PYTHONPATH = launch.pythonPath;
    }

    const child = spawn(python, args, {
      cwd: launch.cwd,
      windowsHide: true,
      env: childEnv,
      stdio: ['ignore', 'pipe', 'pipe'],
    });
    this.proc = child;

    return new Promise<SidecarReadyInfo>((resolve, reject) => {
      let settled = false;
      let stdoutBuffer = '';

      const timer = setTimeout(() => {
        if (settled) return;
        settled = true;
        this.setStatus({
          state: 'error',
          port: null,
          pid: null,
          error: `Sidecar 启动超时（>${STARTUP_TIMEOUT_MS}ms）：${this.stderrSummary()}`,
        });
        reject(new Error(this._status.error ?? 'Sidecar 启动超时'));
      }, STARTUP_TIMEOUT_MS);

      child.stdout?.setEncoding('utf-8');
      child.stdout?.on('data', (chunk: string) => {
        stdoutBuffer += chunk;
        let newlineIndex = stdoutBuffer.indexOf('\n');
        while (newlineIndex !== -1) {
          const line = stdoutBuffer.slice(0, newlineIndex).trim();
          stdoutBuffer = stdoutBuffer.slice(newlineIndex + 1);
          newlineIndex = stdoutBuffer.indexOf('\n');

          const match = READY_PATTERN.exec(line);
          if (!match) continue;
          try {
            const parsed = JSON.parse(match[1]) as { port?: unknown; pid?: unknown };
            if (typeof parsed.port !== 'number' || typeof parsed.pid !== 'number') continue;
            if (settled) continue;
            settled = true;
            clearTimeout(timer);
            const info: SidecarReadyInfo = { port: parsed.port, pid: parsed.pid };
            this.setStatus({ state: 'ready', port: info.port, pid: info.pid, error: null });
            resolve(info);
          } catch (err) {
            this.stderrTail.push(`READY 行 JSON 解析失败: ${String(err)}`);
          }
        }
      });

      child.stderr?.setEncoding('utf-8');
      child.stderr?.on('data', (chunk: string) => {
        for (const line of chunk.split(/\r?\n/)) {
          if (line.trim()) this.stderrTail.push(line.trim());
        }
        if (this.stderrTail.length > 20) {
          this.stderrTail = this.stderrTail.slice(-20);
        }
      });

      child.on('error', (err) => {
        if (settled) return;
        settled = true;
        clearTimeout(timer);
        this.proc = null;
        const message = `无法启动 Python Sidecar（${python}）：${err.message}`;
        this.setStatus({ state: 'error', port: null, pid: null, error: message });
        reject(new Error(message));
      });

      child.on('exit', (code, signal) => {
        this.proc = null;
        if (!this.stopping && !settled) {
          settled = true;
          clearTimeout(timer);
          const message = `Sidecar 提前退出（code=${code ?? 'null'}, signal=${signal ?? 'null'}）：${this.stderrSummary()}`;
          this.setStatus({ state: 'error', port: null, pid: null, error: message });
          reject(new Error(message));
          return;
        }
        if (!this.stopping) {
          this.setStatus({
            state: 'error',
            port: null,
            pid: null,
            error: `Sidecar 异常退出（code=${code ?? 'null'}）：${this.stderrSummary()}`,
          });
        } else {
          this.setStatus({ state: 'stopped', port: null, pid: null, error: null });
        }
      });
    });
  }

  private stderrSummary(): string {
    const tail = this.stderrTail.slice(-5).join(' | ');
    return tail || '（无 stderr 输出）';
  }

  /** 优雅停机：先 POST /api/shutdown 等待最多 2 秒，超时则强杀进程树。 */
  async stop(): Promise<void> {
    const child = this.proc;
    if (!child || child.exitCode !== null) {
      this.setStatus({ state: 'stopped', port: null, pid: null, error: null });
      return;
    }
    this.stopping = true;
    const baseUrl = this.baseUrl;
    const pid = child.pid;

    const exitPromise = new Promise<void>((resolve) => {
      child.once('exit', () => resolve());
    });

    if (baseUrl) {
      const controller = new AbortController();
      const timeout = setTimeout(() => controller.abort(), SHUTDOWN_HTTP_TIMEOUT_MS);
      try {
        await fetch(`${baseUrl}/api/shutdown`, {
          method: 'POST',
          headers: {
            Authorization: `Bearer ${this.token}`,
            'Content-Type': 'application/json',
          },
          body: '{}',
          signal: controller.signal,
        });
      } catch {
        // 服务已退出或请求超时，进入强杀兜底
      } finally {
        clearTimeout(timeout);
      }
    }

    const graceful = await Promise.race([
      exitPromise.then(() => true),
      new Promise<boolean>((resolve) => setTimeout(() => resolve(false), SHUTDOWN_HTTP_TIMEOUT_MS)),
    ]);

    if (!graceful && pid !== undefined) {
      killProcessTree(pid);
      await Promise.race([
        exitPromise,
        new Promise<void>((resolve) => setTimeout(resolve, FORCE_KILL_GRACE_MS)),
      ]);
    }
    this.proc = null;
    this.setStatus({ state: 'stopped', port: null, pid: null, error: null });
  }
}

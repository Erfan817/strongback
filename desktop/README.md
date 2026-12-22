# Strongback Desktop

Electron + React + TypeScript + Vite 三栏 Agent Harness 工作台。

## 目录结构

```text
desktop/
├── electron/
│   ├── main.ts        # 主进程：安全 BrowserWindow、IPC、菜单与 Sidecar 生命周期
│   ├── sidecar.ts     # 启动 python -m strongback serve、解析 STRONGBACK_READY、优雅/强杀停机
│   ├── preload.ts     # contextBridge 最小暴露面（window.strongbackHost）
│   └── types.ts       # 主进程与渲染进程共享的 RuntimeInfo 契约
├── src/
│   ├── api.ts         # Sidecar REST + SSE 客户端（Bearer Token）
│   ├── runState.ts    # 与 store.py rebuild_state() 一致的前端事件还原器
│   ├── App.tsx        # 三栏工作台组合
│   └── components/    # Sidebar / CenterPanel / StageBar / ApprovalBar / TracePanel
├── dist-electron/     # tsc 编译产物（gitignore）
└── dist/              # Vite 渲染进程产物（gitignore）
```

## 常用命令（在 `desktop/` 目录执行）

```powershell
npm install
npm run typecheck        # 渲染进程 + 主进程双 tsconfig 检查
npm run build            # 编译 Electron 主进程并构建渲染进程
npm run dev              # 启动 Vite 开发服务器与 Electron
npm start                # 使用 dist/ 与 dist-electron/ 生产产物启动
npm run build:sidecar    # PyInstaller 构建 Sidecar 单文件 exe（需先 pip install pyinstaller）
npm run pack:win         # 生成 release/win-unpacked（免安装目录）
npm run dist:win         # 生成 Windows NSIS 安装包 release/Strongback-0.1.0-Setup.exe
```

打包态运行时布局：

- `resources/sidecar/strongback-sidecar.exe`：内置 Python Sidecar（PyInstaller `--onefile`），随安装包分发；
- `resources/sidecar/skills|knowledge|examples`：Skills、知识库与演示工作区只读资源；
- `%APPDATA%\strongback-desktop\`：用户数据目录，存放 `runs/`、`knowledge.db` 与首次启动复制出的 `demo_py_workspace/`。

Sidecar 开发态默认使用仓库根 `python`（若存在 `.venv` 则优先使用），可通过环境变量覆盖：

- `STRONGBACK_PYTHON`：Python 解释器绝对路径
- `STRONGBACK_REPO_ROOT`：仓库根目录（打包后回退场景使用）
- `STRONGBACK_AUTO_RUN=1`：启动 Sidecar 时附加 `--auto-run`，新建任务后在后台执行四阶段流水线
  （模型优先读取 `STRONGBACK_SCRIPT` 离线剧本，否则使用 `OPENAI_API_KEY` 配置的兼容端点；
  高危工具执行前会在中栏弹出审批条，由 `POST /api/runs/{id}/approve` 唤醒）

## 安全隔离

`BrowserWindow` 强制 `contextIsolation: true`、`nodeIntegration: false`、`sandbox: true`；
渲染进程禁止打开新窗口与站外导航，外链交由系统浏览器打开；所有文件系统与子进程操作仅存在于 `electron/` 主进程。

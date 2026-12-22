/**
 * Strongback Electron 主进程入口：
 * - 托管 Python Sidecar 生命周期（启动握手 / 状态广播 / 退出回收）
 * - 创建强制开启安全隔离的 BrowserWindow
 * - 通过 IPC 暴露最小运行时配置与原生目录选择器
 */

import { app, BrowserWindow, dialog, ipcMain, Menu, shell, type MenuItemConstructorOptions } from 'electron';
import path from 'node:path';
import fs from 'node:fs';
import { SidecarManager, resolveRepoRoot } from './sidecar';
import type { RuntimeInfo } from './types';

const DEV_SERVER_URL = process.env.VITE_DEV_SERVER_URL;

let mainWindow: BrowserWindow | null = null;
let sidecar: SidecarManager | null = null;
let isQuitting = false;

/** 打包态首次启动时把内置演示工作区复制到用户数据目录，避免写入安装目录失败。 */
function ensurePackagedDemoWorkspace(): string {
  const target = path.join(app.getPath('userData'), 'demo_py_workspace');
  if (!fs.existsSync(target)) {
    const source = path.join(process.resourcesPath, 'sidecar', 'examples', 'demo_py_workspace');
    if (fs.existsSync(source)) {
      fs.cpSync(source, target, { recursive: true });
    } else {
      fs.mkdirSync(target, { recursive: true });
    }
  }
  return target;
}

function defaultWorkspacePath(): string {
  if (app.isPackaged) {
    return ensurePackagedDemoWorkspace();
  }
  const repoRoot = resolveRepoRoot();
  const demo = path.join(repoRoot, 'examples', 'demo_py_workspace');
  return fs.existsSync(demo) ? demo : repoRoot;
}

function broadcastStatus(): void {
  if (!mainWindow || mainWindow.isDestroyed() || !sidecar) return;
  mainWindow.webContents.send('sidecar:status', sidecar.status);
}

function buildRuntimeInfo(): RuntimeInfo {
  const status = sidecar?.status ?? { state: 'stopped', port: null, pid: null, error: null };
  return {
    baseUrl: sidecar?.baseUrl ?? null,
    token: sidecar?.bearerToken ?? '',
    sidecar: status,
    version: app.getVersion(),
    platform: process.platform,
  };
}

function buildMenu(): void {
  const template: MenuItemConstructorOptions[] = [
    {
      label: '文件',
      submenu: [
        {
          label: '新建任务',
          accelerator: 'CmdOrCtrl+N',
          click: () => mainWindow?.webContents.send('menu:action', 'new-task'),
        },
        {
          label: '选择 Workspace…',
          accelerator: 'CmdOrCtrl+O',
          click: () => mainWindow?.webContents.send('menu:action', 'pick-workspace'),
        },
        { type: 'separator' },
        { role: 'quit', label: '退出' },
      ],
    },
    {
      label: '视图',
      submenu: [
        { role: 'reload', label: '重新加载' },
        { role: 'toggleDevTools', label: '开发者工具' },
        { type: 'separator' },
        { role: 'resetZoom', label: '重置缩放' },
        { role: 'zoomIn', label: '放大' },
        { role: 'zoomOut', label: '缩小' },
        { type: 'separator' },
        { role: 'togglefullscreen', label: '全屏' },
      ],
    },
  ];
  Menu.setApplicationMenu(Menu.buildFromTemplate(template));
}

function createWindow(): BrowserWindow {
  const win = new BrowserWindow({
    width: 1440,
    height: 900,
    minWidth: 1120,
    minHeight: 680,
    backgroundColor: '#0f1419',
    title: 'Strongback',
    show: false,
    webPreferences: {
      preload: path.join(__dirname, 'preload.js'),
      contextIsolation: true,
      nodeIntegration: false,
      sandbox: true,
      webSecurity: true,
    },
  });

  win.once('ready-to-show', () => win.show());

  // 禁止渲染进程打开新窗口或跳转到外部页面；外链交由系统浏览器
  win.webContents.setWindowOpenHandler(({ url }) => {
    if (url.startsWith('http://') || url.startsWith('https://')) {
      void shell.openExternal(url);
    }
    return { action: 'deny' };
  });
  win.webContents.on('will-navigate', (event, url) => {
    if (DEV_SERVER_URL && url.startsWith(DEV_SERVER_URL)) return;
    event.preventDefault();
    if (url.startsWith('http://') || url.startsWith('https://')) {
      void shell.openExternal(url);
    }
  });

  if (DEV_SERVER_URL) {
    void win.loadURL(DEV_SERVER_URL);
  } else {
    void win.loadFile(path.join(__dirname, '..', 'dist', 'index.html'));
  }

  win.on('closed', () => {
    if (mainWindow === win) mainWindow = null;
  });

  return win;
}

function registerIpc(): void {
  ipcMain.handle('runtime:getConfig', () => buildRuntimeInfo());
  ipcMain.handle('runtime:getDefaultWorkspace', () => defaultWorkspacePath());
  ipcMain.handle('dialog:pickDirectory', async () => {
    if (!mainWindow) return null;
    const result = await dialog.showOpenDialog(mainWindow, {
      title: '选择 Workspace 目录',
      properties: ['openDirectory'],
    });
    if (result.canceled || result.filePaths.length === 0) return null;
    return result.filePaths[0];
  });
}

async function startSidecarAndNotify(): Promise<void> {
  if (!sidecar) return;
  try {
    await sidecar.start();
  } catch (err) {
    console.error('[strongback] Sidecar 启动失败:', err);
  }
  broadcastStatus();
}

// 单实例锁：避免重复启动导致多个 Sidecar 进程
const gotLock = app.requestSingleInstanceLock();
if (!gotLock) {
  app.quit();
} else {
  app.on('second-instance', () => {
    if (mainWindow) {
      if (mainWindow.isMinimized()) mainWindow.restore();
      mainWindow.focus();
    }
  });

  app.whenReady().then(async () => {
    sidecar = new SidecarManager();
    sidecar.on('status', () => broadcastStatus());
    registerIpc();
    buildMenu();

    mainWindow = createWindow();
    await startSidecarAndNotify();

    app.on('activate', () => {
      if (BrowserWindow.getAllWindows().length === 0) {
        mainWindow = createWindow();
        broadcastStatus();
      }
    });
  });

  app.on('window-all-closed', () => {
    if (process.platform !== 'darwin') {
      app.quit();
    }
  });

  app.on('before-quit', (event) => {
    if (isQuitting || !sidecar || sidecar.status.state === 'stopped') return;
    event.preventDefault();
    isQuitting = true;
    void sidecar
      .stop()
      .catch((err) => console.error('[strongback] Sidecar 停机异常:', err))
      .finally(() => app.quit());
  });
}

/**
 * Electron preload 最小暴露面。
 * 渲染进程保持 contextIsolation: true / nodeIntegration: false / sandbox: true，
 * 仅可通过 window.strongbackHost 获取运行时配置、选择目录与订阅主进程状态。
 */

import { contextBridge, ipcRenderer, type IpcRendererEvent } from 'electron';
import type { RuntimeInfo, StrongbackHostAPI } from './types';

const api: StrongbackHostAPI = {
  getRuntimeConfig: () => ipcRenderer.invoke('runtime:getConfig') as Promise<RuntimeInfo>,
  pickWorkspaceDirectory: () => ipcRenderer.invoke('dialog:pickDirectory') as Promise<string | null>,
  getDefaultWorkspace: () => ipcRenderer.invoke('runtime:getDefaultWorkspace') as Promise<string>,
  onSidecarStatus: (listener) => {
    const handler = (_event: IpcRendererEvent, status: RuntimeInfo['sidecar']): void => {
      listener(status);
    };
    ipcRenderer.on('sidecar:status', handler);
    return () => {
      ipcRenderer.removeListener('sidecar:status', handler);
    };
  },
  onMenuAction: (listener) => {
    const handler = (_event: IpcRendererEvent, action: string): void => {
      listener(action);
    };
    ipcRenderer.on('menu:action', handler);
    return () => {
      ipcRenderer.removeListener('menu:action', handler);
    };
  },
};

contextBridge.exposeInMainWorld('strongbackHost', api);

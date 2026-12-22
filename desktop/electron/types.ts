/**
 * 主进程与渲染进程共享的最小契约类型（与 preload.ts 的 contextBridge 暴露面一一对应）。
 */

export interface RuntimeInfo {
  baseUrl: string | null;
  token: string;
  sidecar: {
    state: 'stopped' | 'starting' | 'ready' | 'error';
    port: number | null;
    pid: number | null;
    error: string | null;
  };
  version: string;
  platform: string;
}

export interface StrongbackHostAPI {
  getRuntimeConfig: () => Promise<RuntimeInfo>;
  pickWorkspaceDirectory: () => Promise<string | null>;
  getDefaultWorkspace: () => Promise<string>;
  onSidecarStatus: (listener: (status: RuntimeInfo['sidecar']) => void) => () => void;
  onMenuAction: (listener: (action: string) => void) => () => void;
}

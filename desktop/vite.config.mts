import react from '@vitejs/plugin-react';
import { defineConfig } from 'vite';

// 渲染进程构建：产物输出到 dist/，使用相对 base 以便 Electron 通过 file:// 加载
export default defineConfig({
  base: './',
  plugins: [react()],
  server: {
    host: '127.0.0.1',
    port: 5173,
    strictPort: true,
  },
  build: {
    outDir: 'dist',
    emptyOutDir: true,
  },
});

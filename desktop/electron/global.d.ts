import type { StrongbackHostAPI } from './types';

declare global {
  interface Window {
    strongbackHost: StrongbackHostAPI;
  }
}

export {};

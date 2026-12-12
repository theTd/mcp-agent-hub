import preact from '@preact/preset-vite';
import { fileURLToPath } from 'node:url';
import { defineConfig } from 'vitest/config';
import { terminalPalette } from './scripts/terminal-palette';

export default defineConfig({
  plugins: [preact(), terminalPalette()],
  server: { fs: { allow: [fileURLToPath(new URL('../', import.meta.url))] } },
  test: {
    environment: 'jsdom',
    globals: true,
    include: ['test/**/*.test.{ts,tsx}'],
    restoreMocks: true,
  },
});

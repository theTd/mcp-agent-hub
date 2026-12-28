import fs from 'node:fs';
import path from 'node:path';
import process from 'node:process';
import { fileURLToPath } from 'node:url';

import preact from '@preact/preset-vite';
import { defineConfig, type Plugin, type ViteDevServer } from 'vite';
import { terminalPalette } from './scripts/terminal-palette';

const __dirname = path.dirname(fileURLToPath(import.meta.url));
const repoRoot = path.resolve(__dirname, '..');
const staticDist = path.resolve(repoRoot, 'static/dist');
const wave0Entry = path.resolve(__dirname, 'src/wave0.ts');

// The console HTML and its legacy assets stay where the Hub serves them from (`--assets`), so the
// dev server renders the real page instead of a copy that drifts.
const staticRoot = path.resolve(repoRoot, 'static');
const consoleHtmlPath = path.resolve(staticRoot, 'index.html');
const consoleStyleDir = path.resolve(staticRoot, 'css');
const consoleScriptDir = path.resolve(staticRoot, 'js');

const DEFAULT_HUB_DEV_PORT = 4455;
/** The old Python Hub may still be at work here. A development page never talks to it. */
const LEGACY_HUB_PORT = 4444;
const WAVE0_MODULE_PATH = '/static/dist/wave0.mjs';
const WAVE0_DEV_MODULE_SOURCE = 'export * from "/src/wave0.ts";\n';

/**
 * The Hub owns every `/static`, `/api`, `/mcp` and `/health` response; Vite only replaces the
 * Wave 0 entry with the TypeScript source so HMR edits apply live.
 */
function readHubDevPort(raw: string | undefined): number {
  const text = (raw ?? '').trim();
  if (text === '') return DEFAULT_HUB_DEV_PORT;
  if (!/^\d+$/.test(text)) {
    throw new Error(`HUB_DEV_PORT must be a numeric loopback port (1..65535), received "${raw}".`);
  }
  const port = Number(text);
  if (!Number.isSafeInteger(port) || port < 1 || port > 65535) {
    throw new Error(`HUB_DEV_PORT must be within 1..65535, received "${raw}".`);
  }
  if (port === LEGACY_HUB_PORT) {
    throw new Error(`HUB_DEV_PORT must not be ${LEGACY_HUB_PORT}: that is the old Hub's port.`);
  }
  return port;
}

/** Drop the built Wave 0 stylesheet link so Vite injects the source CSS through HMR instead. */
function stripWave0Stylesheet(html: string): string {
  return html.replace(/[ \t]*<link\b[^>]*>\r?\n?/gi, tag => {
    const isStylesheet = /\brel\s*=\s*["']stylesheet["']/i.test(tag);
    const href = /\bhref\s*=\s*["']([^"']*)["']/i.exec(tag)?.[1] ?? '';
    const target = href.trim().replace(/^\.?\//, '').toLowerCase();
    return isStylesheet && target === 'static/dist/wave0.css' ? '' : tag;
  });
}

function isConsoleSource(file: string): boolean {
  const resolved = path.resolve(file);
  if (resolved === consoleHtmlPath) return true;
  if (path.dirname(resolved) === consoleStyleDir && resolved.endsWith('.css')) return true;
  return path.dirname(resolved) === consoleScriptDir && resolved.endsWith('.js');
}

function wave0DevPlugin(hubPort: number): Plugin {
  return {
    name: 'hub-wave0-dev',
    apply: 'serve',
    // Registering the middleware inside configureServer (instead of a returned post hook) keeps it
    // ahead of Vite's proxy middleware: the Wave 0 entry must resolve to TypeScript, not to the Hub.
    configureServer(server: ViteDevServer) {
      server.middlewares.use((request, response, next) => {
        const pathname = (request.url ?? '/').split('?', 1)[0] ?? '/';
        if (request.method !== 'GET' && request.method !== 'HEAD') {
          next();
          return;
        }
        if (pathname === WAVE0_MODULE_PATH) {
          response.statusCode = 200;
          response.setHeader('Content-Type', 'application/javascript; charset=utf-8');
          response.setHeader('Cache-Control', 'no-cache');
          response.end(WAVE0_DEV_MODULE_SOURCE);
          return;
        }
        if (pathname === '/' || pathname === '/ui' || pathname === '/index.html') {
          fs.promises
            .readFile(consoleHtmlPath, 'utf8')
            .then(html => server.transformIndexHtml(pathname, stripWave0Stylesheet(html)))
            .then(transformed => {
              response.statusCode = 200;
              response.setHeader('Content-Type', 'text/html; charset=utf-8');
              response.setHeader('Cache-Control', 'no-cache');
              response.end(transformed);
            })
            .catch(next);
          return;
        }
        next();
      });

      server.watcher.add([consoleHtmlPath, consoleStyleDir, consoleScriptDir]);
      const reload = (file: string): void => {
        if (isConsoleSource(file)) server.ws.send({ type: 'full-reload' });
      };
      server.watcher.on('change', reload);
      server.watcher.on('add', reload);
      server.watcher.on('unlink', reload);
      server.config.logger.info(`[hub-wave0] proxying /static, /api, /mcp and /health to http://127.0.0.1:${hubPort}`);
    },
  };
}

const hubPort = readHubDevPort(process.env.HUB_DEV_PORT);
const proxyTarget = `http://127.0.0.1:${hubPort}`;

// changeOrigin stays off for every proxied prefix: the Hub's loopback and same-origin guards must
// see the Host and Origin the browser sent, not a rewritten loopback authority.
const hubProxy = {
  '/static': { target: proxyTarget, changeOrigin: false },
  '/api': { target: proxyTarget, changeOrigin: false },
  '/mcp': { target: proxyTarget, changeOrigin: false },
  '/health': { target: proxyTarget, changeOrigin: false },
};

export default defineConfig({
  plugins: [preact(), terminalPalette(), wave0DevPlugin(hubPort)],
  server: { proxy: hubProxy },
  publicDir: false,
  build: {
    outDir: staticDist,
    emptyOutDir: true,
    copyPublicDir: false,
    target: 'es2022',
    sourcemap: false,
    minify: 'esbuild',
    cssMinify: 'esbuild',
    cssCodeSplit: false,
    manifest: false,
    modulePreload: false,
    rollupOptions: {
      input: wave0Entry,
      // No tree shaking of the seam signatures the console loads by name.
      preserveEntrySignatures: 'strict',
      output: {
        format: 'es',
        inlineDynamicImports: true,
        entryFileNames: 'wave0.mjs',
        chunkFileNames: 'unexpected-[name].mjs',
        assetFileNames: asset =>
          asset.names?.some(name => name.endsWith('.css')) || asset.name?.endsWith('.css')
            ? 'wave0.css'
            : 'unexpected-[name][extname]',
      },
    },
  },
});

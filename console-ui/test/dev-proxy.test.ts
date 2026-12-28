// @vitest-environment node
/** `vite dev` talks to the Rust Hub and never to the old one that may still be running. */
import { afterEach, expect, it, vi } from 'vitest';

async function targets(port?: string) {
  vi.resetModules();
  vi.stubEnv('HUB_DEV_PORT', port ?? '');
  const { default: config } = await import('../vite.config');
  return [...new Set(Object.values((config as any).server.proxy).map((entry: any) => entry.target))];
}

afterEach(() => vi.unstubAllEnvs());

it('defaults to the Rust Hub and refuses the port of the old one', async () => {
  await expect(targets()).resolves.toEqual(['http://127.0.0.1:4455']);
  await expect(targets('51234')).resolves.toEqual(['http://127.0.0.1:51234']);
  await expect(targets('4444')).rejects.toThrow('4444');
}, 20_000); // It loads the whole Vite configuration three times.

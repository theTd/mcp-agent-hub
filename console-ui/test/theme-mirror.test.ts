/**
 * The theme mirror: a page with no local choice seeds from the desktop, every click is serialised so
 * a slow POST can never overwrite a newer one, and a source-mode hub (404) stays silent.
 */
import { afterEach, describe, expect, it, vi } from 'vitest';

import {
  createHttpThemeMirror,
  createThemeController,
  THEME_KEY,
  THEME_MIRROR_PATH,
  type ThemeMirror,
  type ThemeStorage,
} from '../src/theme';

function memoryStorage(seed: Record<string, string> = {}): ThemeStorage & { dump(): Record<string, string> } {
  const map = new Map(Object.entries(seed));
  return {
    getItem: (key) => map.get(key) ?? null,
    setItem: (key, value) => {
      map.set(key, value);
    },
    removeItem: (key) => {
      map.delete(key);
    },
    dump: () => Object.fromEntries(map),
  };
}

function deferred<T>(): { promise: Promise<T>; resolve: (value: T) => void } {
  let resolve!: (value: T) => void;
  const promise = new Promise<T>((settle) => {
    resolve = settle;
  });
  return { promise, resolve };
}

function makeRoot(): HTMLElement {
  const root = document.createElement('div');
  document.body.appendChild(root);
  return root;
}

function reply(status: number, body: unknown): Response {
  return {
    status,
    ok: status >= 200 && status < 300,
    json: async () => body,
  } as unknown as Response;
}

afterEach(() => {
  document.body.textContent = '';
  vi.restoreAllMocks();
});

describe('theme mirror seeding', () => {
  it('seeds from the desktop when nothing is stored, without writing it back', async () => {
    const storage = memoryStorage();
    const writes: string[] = [];
    const controller = createThemeController({
      root: makeRoot(),
      storage,
      media: null,
      mirror: { read: async () => ({ preference: 'light' }), write: async (pref) => { writes.push(pref); } },
    });

    await controller.init();
    expect(controller.getState().preference).toBe('light');
    expect(controller.getState().resolved).toBe('light');
    expect(storage.getItem(THEME_KEY)).toBe('light');
    expect(writes).toEqual([]);
  });

  it('drops a seed the person already overwrote', async () => {
    const storage = memoryStorage();
    const seed = deferred<{ preference?: string } | null>();
    const writes: string[] = [];
    const mirror: ThemeMirror = {
      read: () => seed.promise,
      write: async (pref) => { writes.push(pref); },
    };
    const controller = createThemeController({ root: makeRoot(), storage, media: null, mirror });

    const init = controller.init();
    // The click lands while the GET is still out: the desktop's older answer must not win.
    await controller.setPreference('dark');
    seed.resolve({ preference: 'light' });
    await init;

    expect(controller.getState().preference).toBe('dark');
    expect(storage.getItem(THEME_KEY)).toBe('dark');
    expect(writes).toEqual(['dark']);
  });

  it('lets a stored local choice win over the desktop', async () => {
    const storage = memoryStorage({ [THEME_KEY]: 'light' });
    const read = vi.fn(async () => ({ preference: 'dark' }));
    const controller = createThemeController({
      root: makeRoot(),
      storage,
      media: null,
      mirror: { read, write: async () => undefined },
    });

    await controller.init();
    expect(controller.getState().preference).toBe('light');
    expect(read).not.toHaveBeenCalled();
  });

  it('survives an unreachable hub with the local preference intact', async () => {
    const controller = createThemeController({
      root: makeRoot(),
      storage: memoryStorage(),
      media: null,
      mirror: { read: async () => { throw new Error('offline'); }, write: async () => undefined },
    });
    await controller.init();
    expect(controller.getState().preference).toBe('system');
    expect(controller.getError()).toBeNull();
  });
});

describe('theme mirror writes', () => {
  it('serialises POSTs and lets the newest preference win', async () => {
    const first = deferred<unknown>();
    const writes: string[] = [];
    const mirror: ThemeMirror = {
      read: async () => null,
      write: (pref) => {
        writes.push(pref);
        return writes.length === 1 ? first.promise : Promise.resolve(null);
      },
    };
    const controller = createThemeController({ root: makeRoot(), storage: memoryStorage(), media: null, mirror });
    await controller.init();

    const light = controller.setPreference('light');
    const dark = controller.setPreference('dark');
    const system = controller.setPreference('system');
    // Only one POST is in flight, ever.
    expect(writes).toEqual(['light']);

    first.resolve(null);
    await Promise.all([light, dark, system]);
    // The middle click was coalesced, not replayed out of order: the bridge ends on the newest value.
    expect(writes).toEqual(['light', 'system']);
    expect(controller.getState().preference).toBe('system');
  });

  it('stays silent when the hub has no bridge, and stops asking', async () => {
    const writes: string[] = [];
    const controller = createThemeController({
      root: makeRoot(),
      storage: memoryStorage(),
      media: null,
      mirror: {
        read: async () => null,
        write: async (pref) => {
          writes.push(pref);
          throw Object.assign(new Error('no bridge'), { status: 404 });
        },
      },
    });
    await controller.init();

    await controller.setPreference('light');
    await controller.setPreference('dark');
    expect(controller.getError()).toBeNull();
    expect(controller.getState().preference).toBe('dark');
    // A 404 is final for this page: the next click does not knock again.
    expect(writes).toEqual(['light']);
  });

  it('leaves a refused token to the page, which asks for it itself', async () => {
    const write = vi.fn(async () => { throw Object.assign(new Error('refused'), { status: 401 }); });
    const controller = createThemeController({
      root: makeRoot(), storage: memoryStorage(), media: null, mirror: { read: async () => null, write },
    });
    await controller.init();
    await controller.setPreference('light');
    expect(controller.getError()).toBeFalsy();
    await controller.setPreference('dark');
    expect(write).toHaveBeenCalledTimes(2);
  });

  it('reports a real mirror failure without touching the local theme', async () => {
    const controller = createThemeController({
      root: makeRoot(),
      storage: memoryStorage(),
      media: null,
      mirror: {
        read: async () => null,
        write: async () => { throw Object.assign(new Error('boom'), { status: 503 }); },
      },
    });
    await controller.init();
    await controller.setPreference('light');

    expect(controller.getError()).toBeTruthy();
    expect(controller.getState().preference).toBe('light');
    expect(controller.getState().resolved).toBe('light');
  });

  it('still sends the newer preference after the first POST fails', async () => {
    const first = deferred<unknown>();
    const writes: string[] = [];
    const mirror: ThemeMirror = {
      read: async () => null,
      write: (pref) => {
        writes.push(pref);
        // The first POST is still out when the second click lands; it is the one that fails.
        return writes.length === 1
          ? first.promise.then(() => { throw Object.assign(new Error('bridge down'), { status: 503 }); })
          : Promise.resolve(null);
      },
    };
    const controller = createThemeController({ root: makeRoot(), storage: memoryStorage(), media: null, mirror });
    await controller.init();
    expect(controller.getError()).toBeNull();

    const light = controller.setPreference('light');
    const dark = controller.setPreference('dark');
    // Still one POST in flight, and the newest click is queued behind it.
    expect(writes).toEqual(['light']);

    first.resolve(null);
    await Promise.all([light, dark]);

    // The failure did not swallow the newer choice: `dark` went out and the error is gone.
    expect(writes).toEqual(['light', 'dark']);
    expect(controller.getError()).toBeNull();
    expect(controller.getState().preference).toBe('dark');
    expect(controller.getState().resolved).toBe('dark');
  });
});

describe('http mirror', () => {
  it('speaks the bridge protocol: GET for the seed, JSON POST for a choice', async () => {
    const calls: Array<{ url: string; init: RequestInit }> = [];
    const fetchImpl = (async (url: string, init: RequestInit) => {
      calls.push({ url: String(url), init });
      return reply(200, { preference: 'light' });
    }) as unknown as typeof fetch;
    const mirror = createHttpThemeMirror({ fetchImpl });

    expect(await mirror.read()).toEqual({ preference: 'light' });
    await mirror.write('dark');

    expect(calls[0]?.url).toBe(THEME_MIRROR_PATH);
    expect(calls[0]?.init.method).toBe('GET');
    expect(calls[0]?.init.credentials).toBe('same-origin');
    expect(calls[1]?.url).toBe(THEME_MIRROR_PATH);
    expect(calls[1]?.init.method).toBe('POST');
    expect(calls[1]?.init.body).toBe(JSON.stringify({ preference: 'dark' }));
  });

  it('treats a 404 read as "no mirror" and keeps the status on a failed write', async () => {
    const missing = createHttpThemeMirror({ fetchImpl: (async () => reply(404, null)) as unknown as typeof fetch });
    expect(await missing.read()).toBeNull();
    await expect(missing.write('light')).rejects.toMatchObject({ status: 404 });

    const offline = createHttpThemeMirror({
      fetchImpl: (async () => { throw new TypeError('failed to fetch'); }) as unknown as typeof fetch,
    });
    expect(await offline.read()).toBeNull();
  });

  it('carries the base URL for a tunnelled console', async () => {
    const urls: string[] = [];
    const mirror = createHttpThemeMirror({
      baseUrl: 'http://127.0.0.1:8765',
      fetchImpl: (async (url: string) => {
        urls.push(String(url));
        return reply(200, { preference: 'system' });
      }) as unknown as typeof fetch,
    });
    await mirror.read();
    expect(urls).toEqual([`http://127.0.0.1:8765${THEME_MIRROR_PATH}`]);
  });
});

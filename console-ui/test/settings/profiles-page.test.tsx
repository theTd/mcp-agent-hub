/**
 * Page 1 — `profiles`: the master/detail split, the commit-on-save draft, the switch guard and the
 * two-step delete. Everything here talks to the page directly, with the shell replaced by one spy
 * bridge, so a failure points at the page instead of the workbench.
 */
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { useState } from 'preact/hooks';

import { ProfilesPage } from '../../src/settings/ProfilesPage';
import type { SettingsPorts, SettingsSnapshot } from '../../src/settings/types';
import { baseSnapshot, harness, makeBridge, profileRecipe } from './fixtures';
import {
  action, all, bodyText, button, click, fieldControl, flush, makeHost, mount, setValue, text, unmount, within,
} from './dom';

let host: HTMLDivElement;

beforeEach(() => {
  host = makeHost();
  localStorage.clear();
});

afterEach(() => {
  unmount(host);
  vi.restoreAllMocks();
});

function mountProfiles(options: {
  snapshot?: Partial<SettingsSnapshot>;
  errorMessage?: string | null;
  overrides?: Partial<SettingsPorts>;
} = {}) {
  const h = harness({ snapshot: options.snapshot, overrides: options.overrides });
  const snapshot = h.snapshot();
  const bridge = makeBridge();
  const rescan = vi.fn(async () => h.snapshot());

  mount(host, (
    <ProfilesPage
      data={{
        profiles: snapshot.profiles,
        engines: snapshot.engines,
        defaultCwd: snapshot.defaultCwd,
        hubPort: snapshot.hubPort,
      }}
      loading={false}
      error={null}
      onRetry={() => undefined}
      active
      anchor={null}
      ports={h.ports}
      bridge={bridge}
      rescan={rescan}
      errorMessage={options.errorMessage ?? null}
    />
  ));

  return { ...h, bridge, rescan };
}

/** The page as the workbench renders it: every load/save arrives as a new prop identity. */
function mountProfilesLive(options: { snapshot?: Partial<SettingsSnapshot> } = {}) {
  const h = harness({ snapshot: options.snapshot });
  const bridge = makeBridge();
  const api: { push: (patch: Partial<SettingsSnapshot>) => void } = { push: () => undefined };

  function Host(): preact.JSX.Element {
    const [snapshot, setSnapshot] = useState<SettingsSnapshot>(() => h.snapshot());
    api.push = (patch) => setSnapshot((prev) => baseSnapshot({ ...prev, ...patch }));
    return (
      <ProfilesPage
        data={{
          profiles: snapshot.profiles,
          engines: snapshot.engines,
          defaultCwd: snapshot.defaultCwd,
          hubPort: snapshot.hubPort,
        }}
        loading={false}
        error={null}
        onRetry={() => undefined}
        active
        anchor={null}
        ports={h.ports}
        bridge={bridge}
        rescan={async () => h.snapshot()}
        errorMessage={null}
      />
    );
  }

  mount(host, <Host />);
  return { ...h, bridge, push: (patch: Partial<SettingsSnapshot>) => api.push(patch) };
}

describe('ProfilesPage · master and detail', () => {
  it('seeds the first enabled profile and keeps its ID read-only', async () => {
    mountProfiles();
    await flush();

    expect(all(host, '.swb-master-row')).toHaveLength(2);
    expect(all(host, '.swb-master-row')[0].getAttribute('aria-selected')).toBe('true');
    expect(bodyText(host)).toContain('2 个可调用配方');

    expect((fieldControl(host, '显示名称') as HTMLInputElement).value).toBe('代码审查员');

    const id = fieldControl(host, 'Profile ID') as HTMLInputElement;
    expect(id.value).toBe('code-reviewer');
    expect(id.readOnly).toBe(true);
  });

  it('marks the page dirty on an edit and sends the semantic payload on save', async () => {
    const h = mountProfiles();
    await flush();

    expect(action(host, 'save').disabled).toBe(true);

    setValue(fieldControl(host, '显示名称'), '代码审查 v2');
    await flush();
    expect(action(host, 'save').disabled).toBe(false);
    expect(text(host, '.swb-detail-name')).toBe('代码审查 v2');

    click(action(host, 'save'));
    await flush();

    expect(h.calls.saveProfile).toHaveBeenCalledTimes(1);
    const [payload, options] = h.calls.saveProfile.mock.calls[0] as [Record<string, unknown>, { createOnly?: boolean }];
    expect(payload).toMatchObject({ id: 'code-reviewer', name: '代码审查 v2', engine: 'claude', kind: 'tui' });
    expect(options).toEqual({ createOnly: false });
    expect(h.bridge.announce).toHaveBeenCalledWith('Profile「代码审查 v2」已保存');
    expect(h.bridge.refresh).toHaveBeenCalled();
    expect(button(host, '已保存')).toBeTruthy();
  });

  it('surfaces a 409 as an ID error instead of a generic banner', async () => {
    const saveProfile = vi.fn(async () => {
      throw Object.assign(new Error('profile_exists'), { status: 409 });
    });
    const h = mountProfiles({ overrides: { saveProfile: saveProfile as never } });
    await flush();

    click(action(host, 'new-profile'));
    await flush();
    // Valid locally — the ID only collides on the server, which is exactly what a 409 means.
    setValue(fieldControl(host, 'Profile ID'), 'taken-elsewhere');
    await flush();
    click(action(host, 'save'));
    await flush();

    expect(saveProfile).toHaveBeenCalledTimes(1);
    expect(bodyText(host)).toContain('ID「taken-elsewhere」已存在，请换一个');
    expect(h.bridge.fail).toHaveBeenCalledWith('ID「taken-elsewhere」已存在，请换一个');
  });
});

describe('ProfilesPage · draft safety', () => {
  it('asks before a row switch discards an edited draft', async () => {
    mountProfiles();
    await flush();

    setValue(fieldControl(host, '显示名称'), '改了一半');
    await flush();

    click(all(host, '.swb-master-row')[1]);
    await flush();

    expect(within(host, '.swb-confirm-row').getAttribute('aria-label')).toBe('放弃未保存的修改');
    expect(all(host, '.swb-master-row')[0].getAttribute('aria-selected')).toBe('true');

    click(action(host, 'cancel-switch'));
    await flush();
    expect(host.querySelector('.swb-confirm-row')).toBeNull();
    expect((fieldControl(host, '显示名称') as HTMLInputElement).value).toBe('改了一半');

    click(all(host, '.swb-master-row')[1]);
    await flush();
    click(action(host, 'confirm-switch'));
    await flush();

    expect(host.querySelector('.swb-confirm-row')).toBeNull();
    expect((fieldControl(host, '显示名称') as HTMLInputElement).value).toBe('OMP 执行器');
    expect(text(host, '.swb-detail-sub')).toBe('omp-runner');
  });

  it('duplicates the selected profile under a free copy id', async () => {
    const h = mountProfiles();
    await flush();

    click(action(host, 'duplicate-profile'));
    await flush();

    expect((fieldControl(host, 'Profile ID') as HTMLInputElement).value).toBe('code-reviewer-copy');
    expect((fieldControl(host, 'Profile ID') as HTMLInputElement).readOnly).toBe(false);
    expect((fieldControl(host, '显示名称') as HTMLInputElement).value).toBe('代码审查员 副本');
    expect(h.bridge.setDirty).toHaveBeenCalledWith(true);
  });

  it('deletes only on the second click of the armed button', async () => {
    const h = mountProfiles();
    await flush();

    click(action(host, 'delete-profile'));
    await flush();
    expect(h.calls.deleteProfile).not.toHaveBeenCalled();
    expect(bodyText(host)).toContain('确认删除?');

    click(action(host, 'delete-profile'));
    await flush();
    expect(h.calls.deleteProfile).toHaveBeenCalledWith('code-reviewer');
    expect(h.bridge.announce).toHaveBeenCalledWith('已删除 代码审查员');
  });
});

describe('ProfilesPage · master tools', () => {
  it('filters rows by name, id or engine', async () => {
    mountProfiles();
    await flush();

    const search = within(host, 'input[aria-label="搜索 Profile"]') as HTMLInputElement;
    setValue(search, 'omp');
    await flush();
    expect(all(host, '.swb-master-row')).toHaveLength(1);
    expect(text(host, '.swb-master-name-text')).toBe('OMP 执行器');
    expect(text(host, '.swb-master-count')).toBe('共 1 个');

    setValue(search, 'nothing-matches');
    await flush();
    expect(all(host, '.swb-master-row')).toHaveLength(0);
    expect(bodyText(host)).toContain('还没有 Profile。');
  });

  it('reports how many models a rescan found', async () => {
    const h = mountProfiles();
    await flush();

    click(action(host, 'rescan'));
    await flush();

    expect(h.rescan).toHaveBeenCalledTimes(1);
    expect(bodyText(host)).toContain('发现 4 个模型');
    expect(h.bridge.announce).toHaveBeenCalledWith('已重新扫描：发现 4 个模型');
  });

  it('shows a shell-level save error above the foot', async () => {
    mountProfiles({ errorMessage: '保存失败：网络断了' });
    await flush();

    expect(text(host, '.swb-form-error')).toContain('保存失败：网络断了');
  });
});

describe('ProfilesPage · drafts vs. snapshots and inherited defaults', () => {
  it('keeps a dirty draft when a fresh snapshot arrives', async () => {
    const h = mountProfilesLive();
    await flush();

    setValue(fieldControl(host, '显示名称'), '改了一半');
    await flush();

    h.push({ profiles: { ...h.snapshot().profiles } });
    await flush();

    expect((fieldControl(host, '显示名称') as HTMLInputElement).value).toBe('改了一半');
    expect(text(host, '.swb-detail-name')).toBe('改了一半');
  });

  it('seeds an inherited model and thinking level as empty, and a rename never pins them', async () => {
    const engines = baseSnapshot().engines;
    const h = mountProfiles({
      snapshot: {
        engines,
        profiles: {
          inherited: profileRecipe({
            id: 'inherited',
            name: '继承者',
            engine: 'claude',
            default_model: 'claude/sonnet-4.6',
            default_thinking_level: 'high',
            default_model_source: 'engine',
            default_thinking_source: 'engine',
          }),
        },
      },
    });
    await flush();

    // The stored values came from the catalog, not from the profile: the editor shows 继承.
    expect((fieldControl(host, '默认模型') as HTMLSelectElement).value).toBe('');
    expect((fieldControl(host, '默认思考等级') as HTMLSelectElement).value).toBe('');

    setValue(fieldControl(host, '显示名称'), '继承者 v2');
    await flush();
    click(action(host, 'save'));
    await flush();

    const payload = h.calls.saveProfile.mock.calls[0][0] as Record<string, unknown>;
    expect(payload.name).toBe('继承者 v2');
    expect(payload.default_model).toBeNull();
    expect(payload.default_thinking_level).toBeNull();
  });

  it('keeps an explicit model override that the profile really stores', async () => {
    const engines = baseSnapshot().engines;
    mountProfiles({
      snapshot: {
        engines,
        profiles: {
          pinned: profileRecipe({
            id: 'pinned',
            name: '固定模型',
            engine: 'claude',
            default_model: 'claude/haiku-4',
            default_model_source: 'profile',
          }),
        },
      },
    });
    await flush();

    const select = fieldControl(host, '默认模型') as HTMLSelectElement;
    expect(select.value).toBe('claude/haiku-4');
    expect(select.options[0].textContent).toBe('引擎默认（Sonnet 4.6）');
    expect(select.selectedOptions[0].textContent).toBe('Haiku 4 (claude/haiku-4)（已停用）');
    expect((fieldControl(host, '默认思考等级') as HTMLSelectElement).value).toBe('');
  });
});

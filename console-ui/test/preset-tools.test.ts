import { expect, it } from 'vitest';
import { exportPreset, importPreset, modelChecks } from '../src/settings/preset-tools';

it('exports rules only and imports a draft, never policy, IDs, or activation', () => {
  const draft = { name: '实验', instructions: 'line 1\nline 2', description: 'a', id: 'local', active: true };
  const encoded = exportPreset(draft);
  expect(JSON.parse(encoded)).not.toHaveProperty('id');
  expect(importPreset(encoded)).toEqual({ name: draft.name, description: 'a', instructions: draft.instructions });
  expect(() => importPreset('{}')).toThrow();
  expect(() => importPreset('not json')).toThrow();
});

it('checks qualified names, prefixes, disabled engines, aliases and effort suffixes', () => {
  expect(modelChecks('X=omp/clay/flash/max, codex/off codex/new agy/neon omi/none X/max codex/off', {
    omp: { available_models: ['clay/flash'] }, codex: { disabled_models: ['off'] }, agy: { enabled: false },
  })).toEqual([['omp/clay/flash', '目录中可用'], ['codex/off', '已禁用'], ['codex/new', '目录未发现'], ['agy/neon', '引擎不可用']]);
});

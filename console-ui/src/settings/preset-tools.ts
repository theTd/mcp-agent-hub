import type { EngineInfo, RoutingPreset } from './types';

export type PresetFile = Pick<RoutingPreset, 'name' | 'description' | 'instructions'>;

export function exportPreset({ name, description, instructions }: PresetFile): string {
  return JSON.stringify({ format: 'agent-hub.routing-preset.v1', name, description, instructions }, null, 2);
}

export function importPreset(text: string): PresetFile {
  let value;
  try {
    value = JSON.parse(text.replace(/^\uFEFF/, ''));
  } catch {
    throw new Error('无法解析 JSON 文件');
  }
  if (value?.format !== 'agent-hub.routing-preset.v1' || typeof value.name !== 'string'
      || !value.name.trim() || typeof value.description !== 'string' || typeof value.instructions !== 'string') {
    throw new Error('请选择 Agent Hub 导出的 v1 路由预设');
  }
  return { name: value.name.trim(), description: value.description, instructions: value.instructions };
}

export function modelChecks(text: string, engines: Record<string, EngineInfo>) {
  const results = new Map<string, string>();
  for (const match of text.matchAll(/(?:^|[^\w/:.-])([\w-]+)\/([\w.-]+(?:\/[\w.-]+)*)/g)) {
    const engineId = match[1]!;
    if (!Object.hasOwn(engines, engineId)) continue;
    const engine = engines[engineId]!;
    let model = match[2]!.replace(/\.+$/, '');
    const models = engine.models ?? [];
    const known = new Set([...models.map(m => m.id), ...(engine.all_discovered_models ?? []),
      ...(engine.available_models ?? []), ...(engine.disabled_models ?? [])]);
    if (!known.has(model)) model = model.replace(/\/(low|med|medium|high|xhigh|max)$/, '');
    const info = models.find(m => m.id === model);
    let message = '目录中可用';
    if (engine.enabled === false || engine.installed === false) message = '引擎不可用';
    else if (!known.size) message = '目录为空，无法判断';
    else if (!known.has(model)) message = '目录未发现';
    else if (info?.enabled === false || engine.disabled_models?.includes(model) ||
      (info?.group && engine.disabled_model_groups?.includes(info.group)) ||
      (engine.available_models && !engine.available_models.includes(model))) message = '已禁用';
    results.set(engineId + '/' + model, message);
  }
  return [...results];
}

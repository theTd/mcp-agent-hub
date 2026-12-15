import { useEffect, useRef, useState } from 'preact/hooks';
import type { PresetState } from './settings/types';
import './routing-switcher.css';

interface Props {
  state: PresetState;
  activate(id: string, version: number): Promise<void>;
  manage(): void;
}

export function RoutingSwitcher({ state, activate, manage }: Props) {
  const [open, setOpen] = useState(false);
  const [busy, setBusy] = useState(false);
  const root = useRef<HTMLDivElement>(null);
  const trigger = useRef<HTMLButtonElement>(null);
  const current = state.items.find(p => p.id === state.active);
  const previous = state.items.find(p => p.id === state.previous);
  useEffect(() => {
    if (!open) return;
    const doc = root.current!.ownerDocument;
    const outside = (e: Event) => {
      if (!root.current?.contains(e.target as Node)) setOpen(false);
    };
    doc.addEventListener('pointerdown', outside);
    doc.addEventListener('focusin', outside);
    return () => {
      doc.removeEventListener('pointerdown', outside);
      doc.removeEventListener('focusin', outside);
    };
  }, [open]);

  function choose(id: string) {
    setOpen(false);
    if (busy || id === state.active) return;
    setBusy(true);
    void activate(id, state.version).finally(() => setBusy(false));
  }

  return <div class="route-switch" ref={root} onKeyDown={e => {
    if (e.key === 'Escape' && open) {
      e.stopPropagation();
      setOpen(false);
      trigger.current?.focus();
    }
  }}>
    <button class="btn" ref={trigger} disabled={busy} aria-expanded={open}
      title={`全局路由预设 · ${current?.name}`} onClick={() => setOpen(!open)}>
      <span>路由</span><strong>{busy ? '切换中…' : current?.name}</strong> ▾
    </button>
    {open && <section class="route-options" aria-label="全局路由预设">
      <header>全局路由预设 <small>v{state.revision}</small></header>
      <div>{state.items.map(p => <button key={p.id} aria-pressed={p.id === state.active}
        onClick={() => choose(p.id)}>
        <span>{p.id === state.active ? '✓ ' : ''}{p.name}</span>
        {p.description && <small>{p.description}</small>}
      </button>)}</div>
      {previous && <button onClick={() => choose(previous.id)}>↶ 切回「{previous.name}」</button>}
      <button onClick={() => { setOpen(false); manage(); }}>管理路由预设…</button>
    </section>}
  </div>;
}

import { expect, it, vi } from 'vitest';
import { RoutingSwitcher } from '../src/RoutingSwitcher';
import { flush, makeHost, mount, unmount, within } from './settings/dom';

it('shows the active route, switches back using the displayed version and opens management', async () => {
  const host = makeHost();
  const activate = vi.fn(async () => {});
  const manage = vi.fn();
  const items = ['A', 'B'].map(id => ({ id, name: id, description: '', instructions: '', version: 1 }));
  mount(host, <RoutingSwitcher state={{items, active:'B', previous:'A', version:5, revision:2}}
    activate={activate} manage={manage} />);
  try {
    const trigger = within(host, '[aria-expanded]');
    expect(trigger.textContent).toContain('B');
    trigger.click();
    await flush();
    expect(within(host, '[aria-pressed=true]').textContent).toContain('B');
    within(host, 'section > button').click();
    await flush();
    expect(activate).toHaveBeenCalledWith('A', 5);
    trigger.click();
    await flush();
    within(host, 'section > button:last-child').click();
    expect(manage).toHaveBeenCalledOnce();
  } finally {
    unmount(host);
  }
});

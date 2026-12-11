/**
 * Parity with the shared fixture: every one of the 23 cases must produce exactly the `console`
 * block Slice 0A publishes, while the console adds its own presentation on top.
 */
import { readFileSync } from 'node:fs';
import path from 'node:path';
import process from 'node:process';

import { describe, expect, it } from 'vitest';

import {
  canonicalVersion,
  compareVersions,
  deriveUpdateButton,
  errorHintText,
  formatMiB,
  formatMiBPair,
  GENERIC_UPDATE_ERROR,
  versionLabel,
  type DesktopUpdateStatus,
} from '../src/update-state';

interface FixtureCase {
  id: string;
  now_ms: number;
  mode: 'portable' | 'source';
  status: Record<string, unknown>;
  expected: {
    tray: Record<string, unknown> | null;
    console: { state: string; label: string | null; primary: unknown; skip: unknown };
  };
}

interface Fixture {
  schema_version: number;
  defaults: Record<string, unknown>;
  cases: FixtureCase[];
}

const fixture = JSON.parse(
  readFileSync(path.resolve(process.cwd(), '../desktop/update-ui-states.json'), 'utf8'),
) as Fixture;

function consoleOf(id: string): FixtureCase['expected']['console'] {
  return fixture.cases.find((entry) => entry.id === id)?.expected.console as FixtureCase['expected']['console'];
}

function statusOf(id: string): DesktopUpdateStatus {
  const entry = fixture.cases.find((item) => item.id === id) as FixtureCase;
  return { ...(fixture.defaults as DesktopUpdateStatus), ...(entry.status as DesktopUpdateStatus) };
}

describe('shared fixture', () => {
  it('covers all 23 cases and every case carries a console expectation', () => {
    expect(fixture.cases).toHaveLength(23);
    for (const entry of fixture.cases) {
      expect(entry.expected.console, entry.id).toBeTruthy();
    }
  });
});

describe('deriveUpdateButton matches every fixture case', () => {
  for (const entry of fixture.cases) {
    it(entry.id, () => {
      const status = { ...fixture.defaults, ...entry.status } as DesktopUpdateStatus;
      const button = deriveUpdateButton(status, { kind: 'desktop' }, { nowMs: entry.now_ms });
      expect({
        state: button.state,
        label: button.label,
        primary: button.primary,
        skip: button.skip,
      }).toEqual(entry.expected.console);
    });
  }
});

describe('console-only presentation', () => {
  it('hides the whole surface when no bridge is there', () => {
    const button = deriveUpdateButton(null, { kind: 'desktop' });
    expect(button.visible).toBe(false);
    expect(button.state).toBe('unsupported');
    expect(deriveUpdateButton(statusOf('idle'), { kind: 'unsupported' }).visible).toBe(false);
  });

  it('prefers the exact bytes for the percentage the tray rounds', () => {
    expect(deriveUpdateButton(statusOf('downloading_59'), { kind: 'desktop' }).progressPercent).toBe(59);
    expect(deriveUpdateButton(statusOf('downloading_60'), { kind: 'desktop' }).progressPercent).toBe(60);
    expect(deriveUpdateButton(statusOf('downloading_69'), { kind: 'desktop' }).progressPercent).toBe(69);
    expect(deriveUpdateButton(statusOf('downloading_unknown_total'), { kind: 'desktop' }).progressPercent).toBeNull();
    const line = deriveUpdateButton(statusOf('downloading_59'), { kind: 'desktop' }).progressText;
    expect(line).toContain('59%');
    expect(line).toContain('MiB');
  });

  it('shows the newer feed release next to a staged build without changing the primary action', () => {
    const button = deriveUpdateButton(statusOf('ready_plus_newer_available'), { kind: 'desktop' }, { nowMs: fixture.cases[0]?.now_ms ?? 0 });
    expect(button.secondaryAvailable?.version).toBe('2.1.0+feed.8');
    expect(button.primary?.action).toBe('apply');
    expect(deriveUpdateButton(statusOf('ready_auto_apply_on'), { kind: 'desktop' }).secondaryAvailable).toBeNull();
  });

  it('skips the prerelease the bridge would skip, not its release', () => {
    const status: DesktopUpdateStatus = {
      ...(fixture.defaults as DesktopUpdateStatus),
      activity: 'available',
      available_version: '2.0.0-rc.2+build.8',
      current_version: '1.9.0',
    };
    const button = deriveUpdateButton(status, { kind: 'desktop' });
    expect(button.skip?.version).toBe('2.0.0-rc.2');
    expect(button.primary?.version).toBe('2.0.0-rc.2+build.8');
  });

  it('offers a newer prerelease beside the staged one', () => {
    const status: DesktopUpdateStatus = {
      ...(fixture.defaults as DesktopUpdateStatus),
      activity: 'staged',
      current_version: '1.9.0',
      staged_version: '2.0.0-rc.1',
      stage_id: 'stage-rc1',
      available_version: '2.0.0-rc.2',
    };
    const button = deriveUpdateButton(status, { kind: 'desktop' });
    expect(button.state).toBe('ready');
    expect(button.secondaryAvailable?.version).toBe('2.0.0-rc.2');
    expect(button.secondaryAvailable?.skip.version).toBe('2.0.0-rc.2');
  });

  it('de-duplicates the skipped list and keeps it stable', () => {
    const button = deriveUpdateButton({
      ...statusOf('idle'),
      skipped_versions: ['2.0.0', '1.9.0', '2.0.0'],
    }, { kind: 'desktop' });
    expect(button.skippedVersions).toEqual(['2.0.0', '1.9.0']);
    expect(button.canClear).toBe(true);
  });

  it('carries the friendly hint and never the raw error code', () => {
    const button = deriveUpdateButton({ ...statusOf('failed'), error_code: 'update_network_failed' }, { kind: 'desktop' });
    expect(button.errorHint).toBe('网络连接中断，请稍后重试');
    expect(button.errorHint).not.toContain('update_network_failed');
    expect(errorHintText('not_a_real_code')).toBe(GENERIC_UPDATE_ERROR);
    expect(errorHintText('constructor')).toBe(GENERIC_UPDATE_ERROR);
    expect(errorHintText(null)).toBe(GENERIC_UPDATE_ERROR);
  });

  it('has no primary action while a native dialog owns the decision', () => {
    const button = deriveUpdateButton(statusOf('busy_native_dialog'), { kind: 'desktop' });
    expect(button.state).toBe('busy');
    expect(button.primary).toBeNull();
    expect(button.canCheck).toBe(false);
  });

  it('never shows ready on a half-reported stage', () => {
    const button = deriveUpdateButton(statusOf('half_stage'), { kind: 'desktop' });
    expect(button.state).toBe('idle');
    expect(button.skip).toBeNull();
  });
});

describe('version helpers', () => {
  it('keeps the prerelease but drops build metadata, exactly like the bridge key', () => {
    expect(canonicalVersion('2.1.0+feed.8')).toBe('2.1.0');
    expect(canonicalVersion('2.0.0+portable.1')).toBe('2.0.0');
    expect(canonicalVersion('1.2.3-rc.1+build.9')).toBe('1.2.3-rc.1');
    expect(canonicalVersion('v2.0.0-rc.2')).toBe('2.0.0-rc.2');
    // Only the lowercase `v` prefix is stripped: `V2.0.0` is not a SemVer string at all.
    expect(canonicalVersion('V2.0.0-rc.2')).toBe('V2.0.0-rc.2');
    expect(canonicalVersion(null)).toBe('');
    expect(canonicalVersion('   ')).toBe('');
  });

  it('compares releases by their numeric core', () => {
    expect(compareVersions('2.1.0+feed.8', '2.0.0+portable.1')).toBe(1);
    expect(compareVersions('2.0.0', '2.0.0+portable.1')).toBe(0);
    expect(compareVersions('1.9.9', '2.0.0')).toBe(-1);
  });

  it('orders prereleases with full SemVer 2.0 precedence', () => {
    // A release outranks every prerelease of the same core.
    expect(compareVersions('2.0.0', '2.0.0-rc.2')).toBe(1);
    expect(compareVersions('2.0.0-rc.2', '2.0.0')).toBe(-1);
    // Numeric identifiers compare numerically …
    expect(compareVersions('2.0.0-rc.10', '2.0.0-rc.2')).toBe(1);
    expect(compareVersions('2.0.0-rc.2', '2.0.0-rc.1')).toBe(1);
    // … and always rank below alphanumeric ones.
    expect(compareVersions('2.0.0-1', '2.0.0-alpha')).toBe(-1);
    expect(compareVersions('2.0.0-alpha', '2.0.0-alpha.1')).toBe(-1);
    expect(compareVersions('2.0.0-alpha.1', '2.0.0-alpha.beta')).toBe(-1);
    expect(compareVersions('2.0.0-beta.11', '2.0.0-beta.2')).toBe(1);
    // Both sides canonicalise first, so a `v` prefix or build metadata changes nothing.
    expect(compareVersions('v2.0.0-rc.2+ci.7', '2.0.0-rc.1')).toBe(1);
  });

  it('compares numeric identifiers past 2^53 with BigInt, not Number', () => {
    // `Number('9007199254740993')` is 9007199254740992: a `Number` parser calls these two equal.
    expect(compareVersions('2.0.0-rc.9007199254740993', '2.0.0-rc.9007199254740992')).toBe(1);
    expect(compareVersions('2.0.0-rc.9007199254740992', '2.0.0-rc.9007199254740993')).toBe(-1);
    expect(compareVersions('2.0.0-rc.9007199254740993', '2.0.0-rc.9007199254740993')).toBe(0);
    // The numeric core is parsed the same way: a 64-bit build number is not a rounded double.
    expect(compareVersions('9007199254740993.0.0', '9007199254740992.0.0')).toBe(1);
    expect(compareVersions('18446744073709551616.0.0', '18446744073709551615.0.0')).toBe(1);
  });

  it('offers a >2^53 prerelease beside the staged one instead of hiding it', () => {
    const status: DesktopUpdateStatus = {
      ...(fixture.defaults as DesktopUpdateStatus),
      activity: 'staged',
      current_version: '1.0.3',
      staged_version: '2.0.0-rc.9007199254740992',
      stage_id: 'stage-rc-big',
      available_version: '2.0.0-rc.9007199254740993',
    };
    const button = deriveUpdateButton(status, { kind: 'desktop' });
    expect(button.state).toBe('ready');
    expect(button.label).toBe('重启并升级到 v2.0.0-rc.9007199254740992…');
    expect(button.secondaryAvailable?.version).toBe('2.0.0-rc.9007199254740993');
    expect(button.secondaryAvailable?.skip.version).toBe('2.0.0-rc.9007199254740993');
  });

  it('formats MiB without pretending precision it does not have', () => {
    expect(formatMiB(0)).toBe('0 MiB');
    expect(formatMiB(59)).toBe('0.0 MiB');
    expect(formatMiB(5 * 1024 * 1024)).toBe('5.0 MiB');
    expect(formatMiB(120 * 1024 * 1024)).toBe('120 MiB');
  });

  it('prints one unit for the two-number progress readout', () => {
    expect(formatMiBPair(41_200_000, 63_900_000)).toBe('39.3 / 60.9 MiB');
    expect(formatMiBPair(41_200_000, 0)).toBe('39.3 MiB');
    expect(formatMiBPair(undefined, undefined)).toBe('0 MiB');
  });

  it('never doubles the v on a labelled version', () => {
    expect(versionLabel('2.0.0-rc.1')).toBe('v2.0.0-rc.1');
    expect(versionLabel('v2.0.0')).toBe('v2.0.0');
    expect(versionLabel(null)).toBe('');
  });
});

describe('freshness window', () => {
  it('keeps 已是最新 for one poll interval only', () => {
    expect(deriveUpdateButton(statusOf('up_to_date_fresh'), { kind: 'desktop' }, {
      nowMs: (fixture.cases.find((entry) => entry.id === 'up_to_date_fresh') as FixtureCase).now_ms,
    }).state).toBe('up_to_date');
    expect(deriveUpdateButton(statusOf('up_to_date_tray_only'), { kind: 'desktop' }, {
      nowMs: (fixture.cases.find((entry) => entry.id === 'up_to_date_tray_only') as FixtureCase).now_ms,
    }).state).toBe('idle');
  });

  it('trusts the fixture clock over the wall clock', () => {
    expect(consoleOf('up_to_date_fresh').label).toBe('已是最新');
  });
});

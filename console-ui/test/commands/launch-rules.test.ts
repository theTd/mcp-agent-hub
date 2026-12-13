/**
 * The launcher's pure rules, pinned at the two places review caught them drifting.
 *
 * 1. The Doubao bridge refuses a bare shell interpreter registered as an MCP `command`; the check
 *    mirrors `session_mcp_bridge._is_forbidden_shell` (whole string *and* first token, by basename),
 *    so `powershell.exe -Command …` cannot slip through as "not a bare shell".
 * 2. The reviewer switch is tri-state: `null` inherits and omits the key, `false` is the only value
 *    that may send `enabled: false`, `true` is an explicit opt-in that may carry notes and a cap.
 */
import { describe, expect, it } from 'vitest';

import {
  buildLaunch,
  effectiveReviewerEnabled,
  emptyDraft,
  engineRules,
  reviewerRequest,
} from '../../src/commands/types';
import type {
  EngineCatalog,
  LaunchDraft,
  LaunchProfile,
  ReviewerConfig,
} from '../../src/commands/types';

const ENGINES: EngineCatalog = {
  doubao: { engine: 'doubao', enabled: true, models: [{ id: 'doubao-pro' }] },
  codex: {
    engine: 'codex',
    enabled: true,
    models: [{ id: 'gpt-6.2-sol', thinking_levels: ['low', 'medium', 'high'], default_thinking_level: 'medium' }],
  },
};

const DOUBAO: LaunchProfile = { id: 'doubao-tui', name: 'Doubao', engine: 'doubao', kind: 'tui', enabled: true };
const CODEX: LaunchProfile = { id: 'codex-tui', name: 'Codex', engine: 'codex', kind: 'tui', enabled: true };

const REVIEWER_ON: ReviewerConfig = {
  enabled: true,
  default_enabled: true,
  engines: { codex: true },
};

function doubaoDraft(patch: Partial<LaunchDraft> = {}): LaunchDraft {
  return { ...emptyDraft(), profileId: 'doubao-tui', ...patch };
}

function mcpError(profile: LaunchProfile, command: string, engines: EngineCatalog = ENGINES): string | undefined {
  const built = buildLaunch(
    { ...emptyDraft(), profileId: profile.id, mcpServers: JSON.stringify({ docs: { command } }) },
    profile,
    engines,
    null,
  );
  return built.errors.mcp_servers;
}

describe('Doubao bridge bare-shell gate', () => {
  it('rejects a shell interpreter followed by arguments', () => {
    for (const command of [
      'powershell',
      'powershell.exe -NoProfile -Command "Get-Process"',
      'BASH -lc "echo hi"',
      'cmd.exe /c dir',
      'pwsh -File script.ps1',
    ]) {
      expect(mcpError(DOUBAO, command), command).toMatch(/shell/);
    }
  });

  it('rejects an absolute shell path with arguments', () => {
    const command = 'C:\\Windows\\System32\\WindowsPowerShell\\v1.0\\powershell.exe -c whoami';
    expect(mcpError(DOUBAO, command)).toMatch(/shell/);
    expect(mcpError(DOUBAO, '/usr/bin/bash -lc "id"')).toMatch(/shell/);
  });

  it('accepts a real MCP server program, with or without arguments', () => {
    expect(mcpError(DOUBAO, 'node')).toBeUndefined();
    expect(mcpError(DOUBAO, 'node server.js --stdio')).toBeUndefined();
    expect(mcpError(DOUBAO, 'uvx some-mcp-server')).toBeUndefined();
    expect(mcpError(DOUBAO, 'C:\\Program Files\\nodejs\\node.exe server.js')).toBeUndefined();
  });

  it('does not apply the bridged rule to engines without the bridge', () => {
    expect(mcpError(CODEX, 'powershell -c whoami')).toBeUndefined();
  });
});

describe('reviewer request tri-state', () => {
  const rules = engineRules(CODEX, ENGINES);

  it('omits the key while inheriting, even on a default-on config', () => {
    const draft = { ...emptyDraft(), reviewerOverride: null };
    expect(reviewerRequest(draft, rules)).toBeNull();
    expect(effectiveReviewerEnabled(draft, CODEX, REVIEWER_ON)).toBe(true);
  });

  it('sends enabled:false for an explicit opt-out only', () => {
    expect(reviewerRequest({ ...emptyDraft(), reviewerOverride: false }, rules)).toEqual({ enabled: false });
  });

  it('sends an explicit enable with its notes and cap', () => {
    const draft = {
      ...emptyDraft(),
      reviewerOverride: true,
      reviewerNotes: '  只允许 src  ',
      maxAutoApprovals: '3',
    };
    expect(reviewerRequest(draft, rules)).toEqual({ enabled: true, notes: '只允许 src', max_auto_approvals: 3 });
  });

  it('treats reviewer notes as an explicit opt-in', () => {
    const draft = { ...emptyDraft(), reviewerOverride: null, reviewerNotes: 'only src' };
    expect(reviewerRequest(draft, rules)).toEqual({ enabled: true, notes: 'only src' });
  });

  it('builds a request with no approval_reviewer until someone decides', () => {
    const built = buildLaunch({ ...emptyDraft(), profileId: 'codex-tui' }, CODEX, ENGINES, REVIEWER_ON);
    expect(built.errors).toEqual({});
    expect(built.request.approval_reviewer).toBeNull();

    const optedOut = buildLaunch(
      { ...emptyDraft(), profileId: 'codex-tui', reviewerOverride: false },
      CODEX,
      ENGINES,
      REVIEWER_ON,
    );
    expect(optedOut.request.approval_reviewer).toEqual({ enabled: false });
  });

  it('does not carry a reviewer block for an engine without the reviewer', () => {
    const native = { id: 'shell-native', name: 'Shell', engine: 'doubao', kind: 'native', enabled: true };
    const built = buildLaunch(
      { ...emptyDraft(), profileId: native.id, reviewerOverride: true, reviewerNotes: 'x' },
      native,
      ENGINES,
      REVIEWER_ON,
    );
    expect(built.request.approval_reviewer).toBeNull();
  });
});

describe('Doubao draft keeps MCP overrides scoped', () => {
  it('keeps a valid bridge draft launchable', () => {
    const built = buildLaunch(
      doubaoDraft({ mcpServers: JSON.stringify({ docs: { command: 'node', args: ['server.js'] } }) }),
      DOUBAO,
      ENGINES,
      null,
    );
    expect(built.errors).toEqual({});
    expect(built.request.mcp_servers).toEqual({ docs: { command: 'node', args: ['server.js'] } });
  });
});

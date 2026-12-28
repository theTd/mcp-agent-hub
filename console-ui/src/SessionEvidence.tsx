import type { ComponentChildren } from 'preact';
import { useEffect, useRef, useState } from 'preact/hooks';
import { routingCriticReason, routingVerdictLabel } from './review-labels';

/** What the critic said about the dispatch of one turn. */
interface RoutingReview {
  status: string;
  verdict?: string | null;
  reason?: string | null;
  recommendation?: string | null;
  basis?: string | null;
  reason_code?: string | null;
  disposition?: { value?: string | null; reason?: string | null } | null;
}

/** The working tree as it is now. It does not say who changed it. */
interface GitStatus {
  ok: boolean;
  branch?: string | null;
  changed_files: { path: string; status: string }[] | null;
  truncated?: boolean;
}

export interface SessionEvidenceApi {
  routingReview?(id: string, turnId: string | null | undefined, signal: AbortSignal): Promise<unknown>;
  gitStatus?(id: string, signal: AbortSignal): Promise<unknown>;
}

/** One reading taken only when a person asks for it. `subject` is what it is about. */
function OnDemand({ label, subject, read, children }: {
  label: string; subject: string; read(signal: AbortSignal): Promise<unknown>;
  children(value: unknown): ComponentChildren;
}) {
  const [result, setResult] = useState<{ subject: string; value?: unknown; error?: string; loading?: boolean }>();
  const request = useRef<AbortController>();
  useEffect(() => () => request.current?.abort(), [subject]);
  const current = result?.subject === subject ? result : undefined;

  function load() {
    request.current?.abort();
    const controller = new AbortController();
    request.current = controller;
    const settle = (next: { value?: unknown; error?: string }) => {
      if (!controller.signal.aborted) setResult({ subject, ...next });
    };
    setResult({ subject, loading: true });
    read(controller.signal).then((value) => settle({ value }),
      (error) => settle({ error: error instanceof Error ? error.message : String(error) }));
  }

  return <div class="insp-on-demand">
    <button type="button" class="btn btn-sm" disabled={current?.loading} onClick={load}>
      {current?.loading ? '读取中…' : current ? `重新${label}` : label}</button>
    <div aria-live="polite">
      {current?.error && <p class="insp-inline-error">{current.error}</p>}
      {current && !current.loading && !current.error && children(current.value)}
    </div>
  </div>;
}

export function RoutingReviewReading({ id, turnId, api }: {
  id: string; turnId?: string | null; api: SessionEvidenceApi;
}) {
  if (!api.routingReview || !turnId) return null;
  return <OnDemand label="查询本轮路由审查" subject={`${id} ${turnId}`} read={(signal) => api.routingReview!(id, turnId, signal)}>
    {(value) => {
      const review = value as RoutingReview | null;
      if (!review) return <p class="insp-muted">本轮没有路由审查记录</p>;
      const rows = review.status === 'complete' ? [
        ['结论', routingVerdictLabel(review.verdict)], ['理由', review.reason],
        ['建议', review.recommendation], ['依据', review.basis],
      ] : [['结论', '没有完成审查'], ['原因', routingCriticReason(review.reason_code)]];
      if (review.disposition?.value) {
        rows.push(['派发方答复', review.disposition.value === 'kept_with_reason' ? '保留原派发' : review.disposition.value],
          ['答复理由', review.disposition.reason]);
      }
      return <dl>{rows.map(([label, text]) => text && <><dt>{label}</dt><dd>{text}</dd></>)}</dl>;
    }}
  </OnDemand>;
}

export function GitReading({ id, api }: { id: string; api: SessionEvidenceApi }) {
  if (!api.gitStatus) return null;
  return <OnDemand label="读取工作目录当前改动" subject={id} read={(signal) => api.gitStatus!(id, signal)}>
    {(value) => {
      const git = value as GitStatus | null;
      if (!git?.ok || !git.changed_files) return <p class="insp-muted">改动情况未知：没能读取这个目录的 Git 状态</p>;
      return <>
        <p class="insp-muted">{git.branch ? `分支 ${git.branch}。` : '没有当前分支。'}{git.changed_files.length
          ? '以下是目录现在的改动，不一定来自这个会话。' : '没有看到改动，被忽略的文件不在此列。'}</p>
        <ul class="insp-files">{git.changed_files.map((file) => <li key={file.path} title={file.path}>
          <code class="insp-git-status">{file.status}</code> {file.path}</li>)}</ul>
        {git.truncated && <p class="insp-muted">改动太多，只列出一部分</p>}
      </>;
    }}
  </OnDemand>;
}

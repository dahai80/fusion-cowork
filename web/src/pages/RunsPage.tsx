import { createPoller } from '@fusion/web-sdk';
import { DataTable, EmptyState, ErrorState, SkeletonLines, StatusBadge, StreamingMarkdown } from '@fusion/web-ui';
import { useAutoRetry } from '@fusion/web-ui';
import type { StatusKind } from '@fusion/web-ui';
import { useEffect, useState } from 'react';
import {
    type FileReadResult,
    type RunArtifact,
    type RunListItem,
    type RunReview,
    type RunStep,
    api,
    statusKind,
} from '../api';
import { useT } from '../i18n';
import { isPipelineRun } from '../pipeline';
import { sdk } from '../sdk';

const POLL_MS = 5000; // spec §6.3: monitoring poll 5s

function fmtTime(ts: number | null | undefined, lang: 'zh' | 'en'): string {
    if (!ts) return '—';
    return new Date(ts * 1000).toLocaleString(lang === 'en' ? 'en-US' : 'zh-CN');
}

// issue #187: HITL timeout countdown (server-side hitl_deadline, auto-deny when it expires)
// issue #224: exported for RunViewPage reuse
export function HitlCountdown({ deadline }: { deadline: number }) {
    const [now, setNow] = useState(Math.floor(Date.now() / 1000));
    useEffect(() => {
        const timer = window.setInterval(() => setNow(Math.floor(Date.now() / 1000)), 1000);
        return () => window.clearInterval(timer);
    }, []);
    const left = Math.max(0, deadline - now);
    const mm = Math.floor(left / 60);
    const ss = left % 60;
    return (
        <span className="font-mono text-[11px] text-warning">
            {mm}:{ss.toString().padStart(2, '0')}
        </span>
    );
}

export function RunsPage() {
    const t = useT();
    const lang = sdk.i18n.lang();
    const [reloadKey, setReloadKey] = useState(0);
    const [statusFilter, setStatusFilter] = useState('');
    const { data, error, loading, attempt, manualRetry } = useAutoRetry(() => api.runs(), [reloadKey]);

    // Live refresh while a run is active (poller pauses with tab hidden — SDK visibility-aware)
    useEffect(() => {
        const hasActive = (data?.runs ?? []).some((r) => r.status === 'running' || r.status === 'pending');
        if (!hasActive) return;
        const poller = createPoller({
            intervalMs: POLL_MS,
            onTick: async () => {
                setReloadKey((k) => k + 1);
            },
        });
        poller.start();
        return () => poller.stop();
    }, [data]);

    async function cancel(row: RunListItem) {
        try {
            await api.cancelRun(row.run_id);
            setReloadKey((k) => k + 1);
        } catch (e) {
            console.error('[cowork-web] cancel failed', e);
            sdk.toast.show({ level: 'error', message: t('取消失败', 'Cancel failed') }); // i18n: user-facing
        }
    }

    // W8: run redirection — pause holds at the next node checkpoint, resume continues
    async function pauseRun(row: RunListItem) {
        try {
            await api.pauseRun(row.run_id);
            setReloadKey((k) => k + 1);
        } catch (e) {
            console.error('[cowork-web] pause failed', e);
            sdk.toast.show({ level: 'error', message: t('暂停失败', 'Pause failed') }); // i18n: user-facing
        }
    }

    async function resumeRun(row: RunListItem) {
        try {
            await api.resumeRun(row.run_id);
            setReloadKey((k) => k + 1);
        } catch (e) {
            console.error('[cowork-web] resume failed', e);
            sdk.toast.show({ level: 'error', message: t('恢复失败', 'Resume failed') }); // i18n: user-facing
        }
    }

    // issue #751: one-step triage — open a pre-filled work item from the run's attribution record
    async function openWorkItem(row: RunListItem) {
        try {
            const item = await api.createWorkItemFromRun(row.run_id);
            sdk.toast.show({ level: 'success', message: t('已创建任务账单', 'Work item created') }); // i18n: user-facing
            window.location.hash = `#/workitems?item=${encodeURIComponent(item.work_item_id)}`;
        } catch (e) {
            console.error('[cowork-web] work-item intake failed', e);
            sdk.toast.show({ level: 'error', message: t('创建任务账单失败', 'Work item creation failed') }); // i18n: user-facing
        }
    }

    if (loading && !data) return <SkeletonLines rows={5} />;
    if (error)
        return (
            <ErrorState
                message={error.message}
                retryLabel={t('重试', 'Retry')} // i18n: user-facing
                onRetry={manualRetry}
                retrying={attempt > 0 ? attempt : undefined}
            />
        );

    // W4: client-side status filter over the runs list (all data already fetched)
    const rows = (data?.runs ?? []).filter((r) => !statusFilter || r.status === statusFilter);
    return (
        <div className="flex flex-col gap-4">
            <div className="flex items-end justify-between">
                <div>
                    <div className="text-lg font-medium text-text-primary">
                        {t('运行记录', 'Runs') /* i18n: user-facing */}
                    </div>
                    <div className="text-xs text-text-muted">
                        {t('工作流运行状态与步骤结果', 'Workflow run status and step results') /* i18n: user-facing */}
                    </div>
                </div>
                <select
                    className="rounded-md border border-border bg-bg px-2 py-1 text-sm text-text-primary"
                    value={statusFilter}
                    onChange={(e) => setStatusFilter(e.target.value)}
                >
                    <option value="">{t('全部状态', 'All statuses') /* i18n: user-facing */}</option>
                    {['running', 'pending', 'paused', 'completed', 'completed_with_denials', 'failed', 'cancelled'].map(
                        (s) => (
                            <option key={s} value={s}>
                                {s}
                            </option>
                        )
                    )}
                </select>
            </div>
            <DataTable<RunListItem>
                columns={[
                    {
                        key: 'run_id',
                        header: 'Run ID',
                        sortable: true,
                        render: (r) => <span className="font-mono text-xs">{r.run_id}</span>,
                    },
                    { key: 'workflow_name', header: t('工作流', 'Workflow'), sortable: true }, // i18n: user-facing
                    {
                        key: 'status',
                        header: t('状态', 'Status'), // i18n: user-facing
                        sortable: true,
                        render: (r) => <StatusBadge status={statusKind(r.status) as StatusKind} label={r.status} />,
                    },
                    {
                        key: 'attribution',
                        header: t('根因', 'Root cause'), // i18n: user-facing
                        render: (r) =>
                            r.attribution ? (
                                <span
                                    className="text-xs text-text-muted"
                                    title={r.attribution.error || undefined}
                                >
                                    {r.attribution.root_node_name || r.attribution.root_node_id}
                                    {r.attribution.failure_class ? ` (${r.attribution.failure_class})` : ''}
                                    {r.attribution.downstream_count > 0
                                        ? ` +${r.attribution.downstream_count}`
                                        : ''}
                                </span>
                            ) : (
                                <span className="text-xs text-text-muted">—</span>
                            ),
                    },
                    {
                        key: 'created_at',
                        header: t('开始时间', 'Started'), // i18n: user-facing
                        sortable: true,
                        render: (r) => <span className="font-mono text-xs">{fmtTime(r.created_at, lang)}</span>,
                    },
                    {
                        key: 'actions',
                        header: '',
                        render: (r) => (
                            <div className="flex justify-end gap-2">
                                {r.status === 'running' ? (
                                    <button
                                        type="button"
                                        className="rounded-md border border-border px-2 py-1 text-xs text-text-primary hover:bg-bg-muted"
                                        onClick={() => void pauseRun(r)}
                                    >
                                        {t('暂停', 'Pause') /* i18n: user-facing */}
                                    </button>
                                ) : null}
                                {r.status === 'paused' ? (
                                    <button
                                        type="button"
                                        className="rounded-md border border-border px-2 py-1 text-xs text-text-primary hover:bg-bg-muted"
                                        onClick={() => void resumeRun(r)}
                                    >
                                        {t('恢复', 'Resume') /* i18n: user-facing */}
                                    </button>
                                ) : null}
                                {r.status === 'running' || r.status === 'pending' || r.status === 'paused' ? (
                                    <button
                                        type="button"
                                        className="rounded-md border border-error px-2 py-1 text-xs text-error hover:bg-error/10"
                                        onClick={() => void cancel(r)}
                                    >
                                        {t('停止', 'Stop') /* i18n: user-facing */}
                                    </button>
                                ) : null}
                                {r.status === 'failed' && r.attribution ? (
                                    <button
                                        type="button"
                                        className="rounded-md border border-border px-2 py-1 text-xs text-text-primary hover:bg-bg-muted"
                                        onClick={() => void openWorkItem(r)}
                                    >
                                        {t('开任务', 'Open work item') /* i18n: user-facing */}
                                    </button>
                                ) : null}
                                {isPipelineRun(r.workflow_name) ? (
                                    <button
                                        type="button"
                                        className="rounded-md border border-border px-2 py-1 text-xs text-text-primary hover:bg-bg-muted"
                                        onClick={() => {
                                            window.location.hash = `#/pipeline/${r.run_id}`;
                                        }}
                                    >
                                        {t('管线视图', 'Pipeline view') /* i18n: user-facing */}
                                    </button>
                                ) : null}
                                <button
                                    type="button"
                                    className="rounded-md border border-border px-2 py-1 text-xs text-text-primary hover:bg-bg-muted"
                                    onClick={() => {
                                        window.location.hash = `#/runs/${r.run_id}`;
                                    }}
                                >
                                    {t('打开', 'Open') /* i18n: user-facing */}
                                </button>
                            </div>
                        ),
                    },
                ]}
                rows={rows}
                rowKey={(r) => r.run_id}
                emptyState={
                    <EmptyState
                        title={t('暂无运行', 'No runs yet')} // i18n: user-facing
                        description={t(
                            '在工作流列表或画布中点击「运行」开始一次执行', // i18n: user-facing
                            'Hit "Run" on the workflow list or canvas to start one'
                        )}
                    />
                }
            />
        </div>
    );
}

// #138 G7/C2: per-node waterfall detail drawer — progressive disclosure of input/output/error
// issue #224: exported for RunViewPage reuse
export function StepDrawer({ step }: { step: RunStep }) {
    const t = useT();
    const fmt = (v: Record<string, unknown> | undefined) =>
        v && Object.keys(v).length > 0 ? JSON.stringify(v, null, 4) : '';
    const input = fmt(step.input_data);
    const output = fmt(step.output_data);
    return (
        <div className="border-t border-border px-2 py-2">
            {input ? (
                <div>
                    <div className="text-[10px] text-text-muted">{t('输入', 'Input') /* i18n: user-facing */}</div>
                    <pre className="mt-0.5 max-h-40 overflow-auto whitespace-pre-wrap font-mono text-[11px] text-text-primary">
                        {input}
                    </pre>
                </div>
            ) : null}
            {output ? (
                <div className="mt-1.5">
                    <div className="text-[10px] text-text-muted">{t('输出', 'Output') /* i18n: user-facing */}</div>
                    <pre className="mt-0.5 max-h-60 overflow-auto whitespace-pre-wrap font-mono text-[11px] text-text-primary">
                        {output}
                    </pre>
                </div>
            ) : null}
            {step.error ? (
                <div className="mt-1.5">
                    <div className="text-[10px] text-error">{t('错误', 'Error') /* i18n: user-facing */}</div>
                    <pre className="mt-0.5 max-h-40 overflow-auto whitespace-pre-wrap font-mono text-[11px] text-error">
                        {step.error}
                    </pre>
                </div>
            ) : null}
        </div>
    );
}

// #142: unified diff per-line coloring (+ green / - red / @@ hunk locator / header lines gray)
function DiffView({ content }: { content: string }) {
    const lines = content.split('\n').slice(0, 400);
    return (
        <pre className="max-h-72 overflow-auto font-mono text-[11px] leading-4">
            {lines.map((ln, i) => (
                <div
                    key={i}
                    className={
                        ln.startsWith('+++') || ln.startsWith('---') || ln.startsWith('diff ')
                            ? 'text-text-muted'
                            : ln.startsWith('@@')
                              ? 'text-accent'
                              : ln.startsWith('+')
                                ? 'bg-success/10 text-success'
                                : ln.startsWith('-')
                                  ? 'bg-error/10 text-error'
                                  : 'text-text-secondary'
                    }
                >
                    {ln || ' '}
                </div>
            ))}
        </pre>
    );
}

// #150: citation provenance card — clicking a chip fetches the source file content (read-only inside sandbox)
function CitationCards({ citations }: { citations: NonNullable<RunArtifact['citations']> }) {
    const t = useT();
    const [openPath, setOpenPath] = useState('');
    const [file, setFile] = useState<FileReadResult | null>(null);
    const [error, setError] = useState('');
    if (citations.length === 0) return null;

    async function open(path: string) {
        if (openPath === path && file) {
            setOpenPath('');
            setFile(null);
            return;
        }
        setOpenPath(path);
        setError('');
        try {
            setFile(await api.readFile(path));
        } catch (e) {
            console.error('[cowork-web] citation file read failed', e);
            setError(e instanceof Error ? e.message : String(e));
            setFile(null);
        }
    }

    return (
        <div className="mt-1 border-t border-border pt-1">
            <div className="mb-1 text-[10px] text-text-muted">
                {t('引用来源', 'Citations') /* i18n: user-facing */} ({citations.length})
            </div>
            <div className="flex flex-wrap gap-1">
                {citations.map((c, i) => (
                    <button
                        key={`${c.path || c.message_id || i}`}
                        type="button"
                        title={c.path || c.message_id || ''}
                        className={`rounded border px-1.5 py-0.5 text-[10px] ${
                            openPath === c.path
                                ? 'border-accent text-text-primary'
                                : 'border-border text-text-secondary hover:bg-bg-muted'
                        }`}
                        onClick={() => c.path && void open(c.path)}
                    >
                        📄 {c.name || c.path?.split('/').pop() || c.message_id}
                    </button>
                ))}
            </div>
            {error ? <div className="mt-1 text-[10px] text-error">{error}</div> : null}
            {openPath && file ? (
                <div className="mt-1 rounded border border-border bg-bg p-1">
                    <div className="mb-1 font-mono text-[10px] text-text-muted">
                        {file.path} [{file.line_start}-{file.line_end}/{file.total_lines}]
                    </div>
                    <pre className="max-h-40 overflow-auto whitespace-pre-wrap font-mono text-[10px] text-text-secondary">
                        {file.content}
                    </pre>
                </div>
            ) : null}
        </div>
    );
}

// issue #224: exported for RunViewPage reuse
export function RunArtifactPane({
    runId,
    active,
    reviewStatus,
}: {
    runId: string;
    active: boolean;
    reviewStatus: RunReview['status'] | null;
}) {
    const t = useT();
    const [reloadKey, setReloadKey] = useState(0);
    const [selectedId, setSelectedId] = useState('');
    const { data, error } = useAutoRetry(() => api.runArtifacts(runId), [runId, reloadKey]);

    useEffect(() => {
        if (!active) return;
        const timer = window.setInterval(() => setReloadKey((k) => k + 1), POLL_MS);
        return () => window.clearInterval(timer);
    }, [active]);

    const artifacts = data?.artifacts ?? [];
    const selected = artifacts.find((a) => a.artifact_id === (selectedId || artifacts[0]?.artifact_id));
    if (error)
        return (
            <div className="rounded-md border border-border p-2">
                <ErrorState
                    message={error.message}
                    retryLabel={t('重试', 'Retry')} // i18n: user-facing
                    onRetry={() => setReloadKey((k) => k + 1)}
                />
            </div>
        );

    return (
        <div className="rounded-md border border-border p-2">
            <div className="mb-2 flex items-center justify-between">
                <div className="text-xs font-medium text-text-primary">
                    {t('产出预览', 'Artifacts') /* i18n: user-facing */}
                </div>
                {reviewStatus ? (
                    <span className="text-[10px] text-text-muted">
                        {
                            reviewStatus === 'pending_review'
                                ? t('待审查 — 通过后才算交付', 'Pending review — approve to deliver') // i18n: user-facing
                                : reviewStatus === 'approved'
                                  ? t('已交付', 'Delivered') // i18n: user-facing
                                  : t('已退回', 'Rejected') /* i18n: user-facing */
                        }
                    </span>
                ) : null}
            </div>
            {artifacts.length === 0 ? (
                <EmptyState title={t('暂无产出', 'No artifacts yet') /* i18n: user-facing */} />
            ) : (
                <div className="flex flex-col gap-2">
                    <div className="flex flex-wrap gap-1">
                        {artifacts.map((a) => (
                            <button
                                key={a.artifact_id}
                                type="button"
                                className={`rounded border px-1.5 py-0.5 text-[10px] ${
                                    selected?.artifact_id === a.artifact_id
                                        ? 'border-accent text-text-primary'
                                        : 'border-border text-text-secondary hover:bg-bg-muted'
                                }`}
                                onClick={() => setSelectedId(a.artifact_id)}
                            >
                                {a.name}
                            </button>
                        ))}
                    </div>
                    {selected ? (
                        <div className="rounded border border-border bg-bg p-2">
                            <div className="mb-1 flex items-center justify-between text-[10px] text-text-muted">
                                <span className="font-mono">{selected.path || selected.artifact_id}</span>
                                {selected.truncated ? (
                                    <span>{t('已截断', 'truncated') /* i18n: user-facing */}</span>
                                ) : null}
                            </div>
                            {selected.type === 'markdown' ? (
                                <StreamingMarkdown
                                    text={selected.content}
                                    className="max-h-72 overflow-auto text-xs text-text-secondary"
                                />
                            ) : selected.type === 'diff' ? (
                                // #142: file-artifact unified diff card — edit-style steps / .diff/.patch files
                                <DiffView content={selected.content} />
                            ) : (
                                <pre className="max-h-72 overflow-auto whitespace-pre-wrap font-mono text-xs text-text-secondary">
                                    {selected.content || selected.path}
                                </pre>
                            )}
                            {selected.citations && selected.citations.length > 0 ? (
                                <CitationCards citations={selected.citations} />
                            ) : null}
                        </div>
                    ) : null}
                </div>
            )}
        </div>
    );
}

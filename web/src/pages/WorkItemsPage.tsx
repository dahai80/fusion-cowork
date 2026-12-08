import { ErrorState, SkeletonLines } from '@fusion/web-ui';
import { useAutoRetry } from '@fusion/web-ui';
import { useState } from 'react';
import { api } from '../api';
import type { WorkItem, WorkItemBill } from '../api';
import { useT } from '../i18n';

// issue #738: 「任务账单」— requirement-level work items spanning runs with
// acceptance write-back. Layout follows the approved prototype
// architecture/task-efficiency-review/index.html (software-factory sample
// SW-104): header card (outcome/evidence) + bill rows [stage, attempt,
// tokens, estimate, result] with all attempts summed, rework included.

const OUTCOMES = ['approved', 'release_gate', 'customer_accepted'] as const;

function outcomeLabel(outcome: string, t: (zh: string, en: string) => string): string {
    if (outcome === 'approved') return t('验收通过', 'Approved');
    if (outcome === 'release_gate') return t('发布门禁通过', 'Release gate passed');
    if (outcome === 'customer_accepted') return t('客户验收', 'Customer accepted');
    return outcome;
}

function BillTable({ bill, t }: { bill: WorkItemBill; t: (zh: string, en: string) => string }) {
    return (
        <div className="rounded-lg border border-border bg-bg-elevated p-3">
            <div className="pb-2 text-sm font-medium text-text-primary">
                {t('任务账单', 'Task bill') /*// i18n: user-facing*/}
            </div>
            <table className="w-full border-collapse text-left text-xs">
                <thead>
                    <tr className="text-text-secondary">
                        <th className="pb-1 font-normal">{t('阶段', 'Stage')}</th>
                        <th className="pb-1 font-normal">{t('尝试', 'Attempt')}</th>
                        <th className="pb-1 font-normal">Tokens</th>
                        <th className="pb-1 font-normal">{t('费用（估算）', 'Cost (est.)')}</th>
                        <th className="pb-1 font-normal">{t('结果', 'Result')}</th>
                    </tr>
                </thead>
                <tbody>
                    {bill.rows.map((r, i) => (
                        <tr key={`${r.run_id}-${r.node_id}-${r.attempt}-${i}`}>
                            <td className="py-0.5 text-text-primary">{r.stage || '—'}</td>
                            <td className="py-0.5 text-text-secondary">#{r.attempt}</td>
                            <td className="py-0.5 text-text-secondary">{r.tokens.toLocaleString()}</td>
                            <td className="py-0.5 text-text-secondary">${r.spend_estimate.toFixed(4)}</td>
                            <td
                                className={
                                    r.status === 'failed'
                                        ? 'py-0.5 text-red-700 dark:text-red-400'
                                        : 'py-0.5 text-text-secondary'
                                }
                            >
                                {r.status || '—'}
                            </td>
                        </tr>
                    ))}
                </tbody>
            </table>
            <div className="pt-2 text-xs text-text-muted">
                {t(
                    `共 ${bill.totals.attempts} 次尝试 · ${bill.totals.total_tokens.toLocaleString()} tokens · 估算 $${bill.totals.spend_estimate.toFixed(4)}（返工已计入，失败运行保留在账内）`,
                    `${bill.totals.attempts} attempts · ${bill.totals.total_tokens.toLocaleString()} tokens · est. $${bill.totals.spend_estimate.toFixed(4)} (rework included, failed runs retained)`
                )}
            </div>
            <div className="pt-1 text-xs text-text-muted">
                {bill.totals.amounts_are_estimates
                    ? t(
                          '以上金额为估算，不是已支付成本。',
                          'Amounts above are estimates, not paid cost.'
                      ) /*// i18n: user-facing*/
                    : null}
                {
                    bill.totals.paid
                        ? t('验收已记录。', 'Acceptance recorded.') /*// i18n: user-facing*/
                        : t('尚未记录验收。', 'No acceptance recorded yet.') /*// i18n: user-facing*/
                }
            </div>
        </div>
    );
}

export function WorkItemsPage() {
    const t = useT();
    const list = useAutoRetry(() => api.workItems(), []);
    // issue #751: deep link from the runs list (?item=WI-...) pre-selects the triage target
    const initialItem = new URLSearchParams(window.location.hash.split('?')[1] || '').get('item') || '';
    const [selected, setSelected] = useState<string>(initialItem);
    const detail = useAutoRetry(() => (selected ? api.workItem(selected) : Promise.resolve(null)), [selected]);
    const [newTitle, setNewTitle] = useState('');
    const [newRuns, setNewRuns] = useState('');
    const [attachRun, setAttachRun] = useState('');
    const [outcome, setOutcome] = useState<string>('approved');
    const [evidence, setEvidence] = useState('');
    const [busy, setBusy] = useState(false);
    const [err, setErr] = useState('');

    const act = async (fn: () => Promise<unknown>) => {
        setBusy(true);
        setErr('');
        try {
            await fn();
            list.manualRetry();
            if (selected) detail.manualRetry();
        } catch (e) {
            setErr(e instanceof Error ? e.message : String(e));
        } finally {
            setBusy(false);
        }
    };

    if (list.loading && !list.data) return <SkeletonLines rows={6} />;
    if (list.error || !list.data)
        return <ErrorState message={list.error?.message ?? 'no data'} onRetry={list.manualRetry} />;

    const d = detail.data;

    return (
        <div className="mx-auto max-w-3xl space-y-3">
            <div className="rounded-lg border border-border bg-bg-elevated p-3">
                <div className="pb-2 flex items-center justify-between">
                    <div className="text-sm font-medium text-text-primary">
                        {t('任务账单', 'Task bill') /*// i18n: user-facing*/}
                    </div>
                    <div className="text-xs text-text-muted">{list.data.count}</div>
                </div>
                <div className="flex flex-wrap gap-2 pb-2">
                    <input
                        className="min-w-40 flex-1 rounded-lg border border-border bg-bg-elevated px-2 py-1 text-xs text-text-primary"
                        placeholder={t('需求标题', 'Requirement title')}
                        value={newTitle}
                        onChange={(e) => setNewTitle(e.target.value)}
                    />
                    <input
                        className="min-w-40 flex-1 rounded-lg border border-border bg-bg-elevated px-2 py-1 text-xs text-text-primary"
                        placeholder={t('运行 ID（逗号分隔，可空）', 'Run IDs (comma-separated, optional)')}
                        value={newRuns}
                        onChange={(e) => setNewRuns(e.target.value)}
                    />
                    <button
                        type="button"
                        disabled={busy || !newTitle.trim()}
                        className="rounded-lg bg-indigo-600 px-3 py-1 text-xs font-medium text-white disabled:opacity-50"
                        onClick={() =>
                            act(async () => {
                                await api.createWorkItem(newTitle.trim(), '', newRuns.split(/[,\\s]+/).filter(Boolean));
                                setNewTitle('');
                                setNewRuns('');
                            })
                        }
                    >
                        {t('登记需求', 'Register')}
                    </button>
                </div>
                <table className="w-full border-collapse text-left text-xs">
                    <thead>
                        <tr className="text-text-secondary">
                            <th className="pb-1 font-normal">ID</th>
                            <th className="pb-1 font-normal">{t('需求', 'Requirement')}</th>
                            <th className="pb-1 font-normal">{t('运行', 'Runs')}</th>
                            <th className="pb-1 font-normal">{t('验收', 'Acceptance')}</th>
                        </tr>
                    </thead>
                    <tbody>
                        {list.data.items.map((it: WorkItem) => (
                            <tr key={it.work_item_id} className={it.work_item_id === selected ? 'bg-bg-muted' : ''}>
                                <td className="py-0.5 text-text-secondary">{it.work_item_id}</td>
                                <td className="py-0.5">
                                    <button
                                        type="button"
                                        className="text-text-primary underline-offset-2 hover:underline"
                                        onClick={() => setSelected(it.work_item_id)}
                                    >
                                        {it.title}
                                    </button>
                                </td>
                                <td className="py-0.5 text-text-secondary">{it.runs.length}</td>
                                <td className="py-0.5 text-text-secondary">
                                    {it.acceptance ? outcomeLabel(it.acceptance.outcome, t) : t('待验收', 'Pending')}
                                </td>
                            </tr>
                        ))}
                    </tbody>
                </table>
            </div>

            {selected && detail.loading && !d ? <SkeletonLines rows={4} /> : null}
            {selected && detail.error ? (
                <ErrorState message={detail.error?.message ?? 'no data'} onRetry={detail.manualRetry} />
            ) : null}
            {d ? (
                <>
                    <div className="rounded-lg border border-border bg-bg-elevated p-3">
                        <div className="flex items-center justify-between pb-1">
                            <div className="text-sm font-medium text-text-primary">{d.item.title}</div>
                            <div className="text-xs text-text-muted">{d.item.work_item_id}</div>
                        </div>
                        <div className="text-xs text-text-secondary">
                            {t('状态', 'Status')}: {d.item.status} · {t('运行', 'Runs')}: {d.item.runs.length}
                            {d.item.acceptance
                                ? ` · ${t('验收', 'Acceptance')}: ${outcomeLabel(d.item.acceptance.outcome, t)}`
                                : ''}
                        </div>
                        {d.item.acceptance?.evidence ? (
                            <div className="pt-1 text-xs text-text-muted">
                                {t('验收证据', 'Evidence')}: {d.item.acceptance.evidence}
                            </div>
                        ) : null}
                        {d.runs_missing.length ? (
                            <div className="pt-1 text-xs text-text-muted">
                                {t('缺失运行', 'Missing runs')}: {d.runs_missing.join(', ')}
                            </div>
                        ) : null}
                        <div className="flex flex-wrap items-center gap-2 pt-2">
                            <input
                                className="min-w-40 flex-1 rounded-lg border border-border bg-bg-elevated px-2 py-1 text-xs text-text-primary"
                                placeholder={t('挂接运行 ID', 'Attach run ID')}
                                value={attachRun}
                                onChange={(e) => setAttachRun(e.target.value)}
                            />
                            <button
                                type="button"
                                disabled={busy || !attachRun.trim()}
                                className="rounded-lg border border-border px-3 py-1 text-xs text-text-primary disabled:opacity-50"
                                onClick={() =>
                                    act(async () => {
                                        await api.attachWorkItemRun(d.item.work_item_id, attachRun.trim());
                                        setAttachRun('');
                                    })
                                }
                            >
                                {t('挂接', 'Attach')}
                            </button>
                        </div>
                        <div className="flex flex-wrap items-center gap-2 pt-2">
                            <select
                                className="rounded-lg border border-border bg-bg-elevated px-2 py-1 text-xs text-text-primary"
                                value={outcome}
                                onChange={(e) => setOutcome(e.target.value)}
                            >
                                {OUTCOMES.map((o) => (
                                    <option key={o} value={o}>
                                        {outcomeLabel(o, t)}
                                    </option>
                                ))}
                            </select>
                            <input
                                className="min-w-40 flex-1 rounded-lg border border-border bg-bg-elevated px-2 py-1 text-xs text-text-primary"
                                placeholder={t('验收证据（PR / 流水线 / 记录）', 'Evidence (PR / pipeline / record)')}
                                value={evidence}
                                onChange={(e) => setEvidence(e.target.value)}
                            />
                            <button
                                type="button"
                                disabled={busy}
                                className="rounded-lg bg-indigo-600 px-3 py-1 text-xs font-medium text-white disabled:opacity-50"
                                onClick={() =>
                                    act(async () => {
                                        await api.recordWorkItemAcceptance(
                                            d.item.work_item_id,
                                            outcome,
                                            evidence.trim()
                                        );
                                        setEvidence('');
                                    })
                                }
                            >
                                {t('记录验收', 'Record acceptance')}
                            </button>
                        </div>
                    </div>
                    <BillTable bill={d.bill} t={t} />
                </>
            ) : null}
            {err ? <div className="text-xs text-red-700 dark:text-red-400">{err}</div> : null}
        </div>
    );
}

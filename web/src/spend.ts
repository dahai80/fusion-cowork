// issue #779/#782: render a SpendEstimate as one honest confirm-card line.
// estimable=false is never hidden — the degradation reason is the message
// (no_token_history / price_not_configured / ...), mirroring the backend
// contract of never fabricating a number.

import type { SpendEstimate } from './api';

function fmtInt(n: number): string {
    return n.toLocaleString('en-US');
}

export function spendEstimateLine(
    est: SpendEstimate | null | undefined,
    t: (zh: string, en: string) => string
): string {
    if (!est) return '';
    if (!est.estimable) {
        if (est.reason === 'no_workflow_id' || est.reason === 'engine_unavailable') return '';
        if (est.reason === 'price_not_configured') {
            const tok = est.tokens;
            if (tok) return spendEstimateLine({ ...est, estimable: true }, t);
        }
        return t('暂无历史数据, 无法预估花费', 'No history yet — spend cannot be estimated');
    }
    const tok = est.tokens;
    if (!tok) return '';
    let line = `${t('预计 ≈', 'Est. ≈')}${fmtInt(tok.mean)}${t(' tokens', ' tokens')}`;
    if (tok.min !== tok.max) {
        line += ` (${fmtInt(tok.min)}–${fmtInt(tok.max)})`;
    }
    if (est.spend_estimable && (est.spend_usd ?? 0) > 0) {
        line += ` · ≈$${(est.spend_usd ?? 0).toFixed(2)}`;
    } else if (!est.spend_estimable) {
        // backend contract: estimable=true + spend_estimable=false means
        // FUSION_COWORK_SPEND_USD_PER_MTOK is unset — token count is real,
        // the cost estimate is honestly unavailable
        line += t(' (未配置单价, 无法估算费用)', ' (no unit price configured — cost not estimated)');
    }
    return line;
}

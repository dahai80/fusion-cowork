import { describe, expect, it } from 'bun:test';
import type { SpendEstimate } from '../src/api';
import { spendEstimateLine } from '../src/spend';

// issue #779/#782: SpendEstimate → honest confirm-card line. Degradation
// reasons are surfaced, never hidden behind a fabricated number.

const t = (zh: string, _en: string) => zh;

describe('spendEstimateLine', () => {
    it('empty for null/undefined', () => {
        expect(spendEstimateLine(null, t)).toBe('');
        expect(spendEstimateLine(undefined, t)).toBe('');
    });

    it('blank for server-side blanks (no id / engine)', () => {
        const est = { estimable: false, reason: 'no_workflow_id', samples: 0 } as SpendEstimate;
        expect(spendEstimateLine(est, t)).toBe('');
    });

    it('honest message when no token history', () => {
        const est = { estimable: false, reason: 'no_token_history', samples: 0 } as SpendEstimate;
        expect(spendEstimateLine(est, t)).toContain('无法预估');
    });

    it('tokens shown even when price not configured', () => {
        const est = {
            estimable: true,
            reason: 'price_not_configured',
            samples: 3,
            tokens: { mean: 5000, min: 4000, max: 6000 },
            spend_usd: 0,
            spend_estimable: false,
        } as SpendEstimate;
        const line = spendEstimateLine(est, t);
        expect(line).toContain('5,000');
        expect(line).toContain('无法估算费用');
        expect(line).not.toContain('$');
    });

    it('full estimate with range and USD', () => {
        const est = {
            estimable: true,
            samples: 2,
            tokens: { mean: 5000, min: 4000, max: 6000 },
            spend_usd: 0.01,
            spend_estimable: true,
        } as SpendEstimate;
        const line = spendEstimateLine(est, t);
        expect(line).toContain('5,000');
        expect(line).toContain('4,000–6,000');
        expect(line).toContain('$0.01');
    });

    it('omits range and USD when single sample / zero spend', () => {
        const est = {
            estimable: true,
            samples: 1,
            tokens: { mean: 1000, min: 1000, max: 1000 },
            spend_usd: 0,
            spend_estimable: true,
        } as SpendEstimate;
        const line = spendEstimateLine(est, t);
        expect(line).toContain('1,000');
        expect(line).not.toContain('(');
        expect(line).not.toContain('$');
    });
});

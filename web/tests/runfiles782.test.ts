import { describe, expect, it } from 'bun:test';
import { breadcrumbEntries, formatEntrySize, parentPath, previewSupported } from '../src/runfiles';

// issue #776/#782: run workspace Files panel pure helpers — breadcrumbs,
// size formatting, and client-side preview gating. Anti-traversal lives on
// the server (safe_resolve); the UI only renders server responses.

describe('breadcrumbEntries', () => {
    it('returns empty for root', () => {
        expect(breadcrumbEntries('')).toEqual([]);
    });

    it('builds cumulative paths', () => {
        expect(breadcrumbEntries('sub/deep/file.txt')).toEqual([
            { name: 'sub', path: 'sub' },
            { name: 'deep', path: 'sub/deep' },
            { name: 'file.txt', path: 'sub/deep/file.txt' },
        ]);
    });

    it('ignores stray slashes', () => {
        expect(breadcrumbEntries('a//b')).toEqual([{ name: 'a', path: 'a' }, { name: 'b', path: 'a/b' }]);
    });
});

describe('parentPath', () => {
    it('returns root parent for top-level entries', () => {
        expect(parentPath('a.txt')).toBe('');
    });
    it('returns the directory prefix', () => {
        expect(parentPath('sub/deep/a.txt')).toBe('sub/deep');
    });
});

describe('formatEntrySize', () => {
    it('dirs and invalid sizes are dashes', () => {
        expect(formatEntrySize(0, true)).toBe('—');
        expect(formatEntrySize(-1, false)).toBe('—');
        expect(formatEntrySize(Number.NaN, false)).toBe('—');
    });
    it('formats human units', () => {
        expect(formatEntrySize(512, false)).toBe('512 B');
        expect(formatEntrySize(2048, false)).toBe('2.0 KB');
        expect(formatEntrySize(3 * 1024 * 1024, false)).toBe('3.0 MB');
    });
});

describe('previewSupported', () => {
    it('accepts common text extensions', () => {
        expect(previewSupported('a.md')).toBe(true);
        expect(previewSupported('b.JSON')).toBe(true);
        expect(previewSupported('run.log')).toBe(true);
    });
    it('rejects binaries and extensionless names', () => {
        expect(previewSupported('model.bin')).toBe(false);
        expect(previewSupported('Makefile')).toBe(false);
    });
});

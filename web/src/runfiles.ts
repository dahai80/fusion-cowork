// issue #776/#782: pure helpers for the run workspace Files panel.
// Backend safe_resolve owns anti-traversal; the UI renders server responses
// as-is and formats entries for display. Kept pure so bun:test covers the
// logic without DOM.

export interface Crumb {
    name: string;
    path: string;
}

export function breadcrumbEntries(path: string): Crumb[] {
    // '' -> [] (root label is rendered by the caller); 'a/b' -> [{a}, {a/b}]
    const crumbs: Crumb[] = [];
    let acc = '';
    for (const seg of path.split('/')) {
        if (!seg) continue;
        acc = acc ? `${acc}/${seg}` : seg;
        crumbs.push({ name: seg, path: acc });
    }
    return crumbs;
}

export function parentPath(path: string): string {
    const idx = path.lastIndexOf('/');
    return idx < 0 ? '' : path.slice(0, idx);
}

export function formatEntrySize(size: number, isDir: boolean): string {
    if (isDir) return '—';
    if (!Number.isFinite(size) || size < 0) return '—';
    if (size < 1024) return `${size} B`;
    if (size < 1024 * 1024) return `${(size / 1024).toFixed(1)} KB`;
    if (size < 1024 * 1024 * 1024) return `${(size / (1024 * 1024)).toFixed(1)} MB`;
    return `${(size / (1024 * 1024 * 1024)).toFixed(1)} GB`;
}

const TEXT_PREVIEW_EXTENSIONS = new Set([
    '.txt',
    '.md',
    '.json',
    '.csv',
    '.log',
    '.yaml',
    '.yml',
    '.xml',
    '.html',
    '.py',
    '.ts',
    '.js',
    '.sh',
]);

export function previewSupported(name: string): boolean {
    // server refuses binary previews honestly (NUL heuristic) — this check
    // just avoids obvious dead-ends client-side
    const idx = name.lastIndexOf('.');
    if (idx < 0) return false;
    return TEXT_PREVIEW_EXTENSIONS.has(name.slice(idx).toLowerCase());
}

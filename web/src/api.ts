import { apiBase, runtimeApiKey, sdk } from './sdk';

// Typed client over the web API surface (port 11461 direct, or through the
// gateway /shell/fusion-cowork/ proxy when embedded). All calls go through
// sdk.http so auth is handled by the host bridge / same-origin gateway
// injection — this module holds no keys (spec S8).

export interface NodeInfo {
    name: string;
    display_name: string;
    category: string;
    description: string;
    icon: string;
    default_label: string;
    params_schema: Record<string, unknown>;
}

export interface WorkflowListItem {
    id: string;
    name: string;
    description: string;
    updated_at: number;
    node_count: number;
}

export interface WorkflowRecord {
    id: string;
    name: string;
    description: string;
    updated_at: number;
    workflow: {
        id?: string;
        name?: string;
        nodes: CanvasNodeDef[];
        edges: CanvasEdgeDef[];
    };
}

export interface CanvasNodeDef {
    id: string;
    name: string;
    category?: string;
    position?: { x: number; y: number };
    config?: { label?: string; params?: Record<string, unknown> };
}

export interface CanvasEdgeDef {
    source_id: string;
    target_id: string;
    source_output?: string;
    target_input?: string;
    label?: string;
}

export interface RunReview {
    status: 'pending_review' | 'approved' | 'rejected';
    note: string;
    reviewed_at: number | null;
}

export interface RunListItem {
    run_id: string;
    workflow_id: string;
    workflow_name: string;
    status: string;
    created_at: number;
    finished_at: number | null;
    error: string | null;
    review: RunReview | null;
    source?: string | null;
    labels?: Record<string, string> | null;
    // issue #223: owning workspace ("" = no bound directory)
    space_id?: string;
    // issue #751: compact attribution digest (failed runs with an attribution/v1 record)
    attribution?: AttributionDigest | null;
}

// issue #223: home directory-selection aggregation — Space cards + member/task counts + recent activity
export interface WorkspaceInfo {
    id: string;
    name: string;
    description: string;
    owner_id: string;
    status: string;
    created_at?: string;
    updated_at?: string;
    member_count: number;
    task_count: number;
    last_run_at?: number | null;
}

// issue #251: system working-directory enumeration — new directory names must come from real server directories; supports subdirectory drill-down
export interface SystemDirectory {
    name: string;
    path: string;
    relative: string;
}

export interface SystemDirListing {
    root: string;
    root_name: string;
    relative: string;
    directories: SystemDirectory[];
    available: boolean;
}

export interface RunStep {
    node_id: string;
    node_name: string;
    node_display_name: string;
    status: string;
    execution_time: number;
    summary: string;
    error: string | null;
    output_data: Record<string, unknown>;
    input_data?: Record<string, unknown>;
    tokens?: { prompt_tokens: number; completion_tokens: number; total_tokens: number } | null;
    // issue #227: user-correction marker step — rendered as a correction row in the timeline, not a node execution
    user_correction?: boolean;
}

// issue #224: full shape needed by the run view — runs_get returns the full record
// (workflow_def for topological layering, space_id for the workspace drawer, directives for directive echo)
export interface RunWorkflowDef {
    name?: string;
    nodes?: { id: string; name: string; config?: { label?: string } }[];
    edges?: { source_id: string; target_id: string }[];
}

export interface RunRecord extends RunListItem {
    steps: RunStep[];
    result: { summary?: string } | null;
    hitl_pending?: boolean;
    hitl_deadline?: number | null;
    space_id?: string;
    workflow_def?: RunWorkflowDef | null;
    directives?: { action: string; payload?: Record<string, unknown>; at?: number }[];
    paused_reason?: string;
    // issue #558 (#132): edge-level failure attribution candidates (only attached to terminally failed runs)
    failure_attribution?: {
        handoff_candidates?: { from_node: string; to_node: string; step: number; distance: number; reason: string }[];
        decisive_moment?: Record<string, unknown>;
        responsible_agent?: string;
    };
}

// issue #233: artifact cards — fusion-artifacts-engine v0.6.0 card contract
// (payload stays a lightweight ref; card fields are re-fetched at render time to guarantee freshness)
export interface ArtifactCardData {
    artifact_id: string;
    name: string;
    type: string;
    kind: string;
    current_version: number;
    summary: string;
    source_module: string;
    is_starred: boolean;
    deep_link: string;
    ref_text: string;
}

// issue #150: citation tracing — structured references (file paths / space message ids)
export interface CitationRef {
    type: string;
    path?: string;
    name?: string;
    message_id?: string;
}

// issue #148: chat-first delegate result — run_id for auto direct execution / plan pending approval
export interface ChatDelegateResult {
    mode: 'auto' | 'plan';
    workflow_id: string;
    run_id?: string;
    plan: {
        name: string;
        description: string;
        steps: { node: string; display: string; label: string }[];
        warnings?: string[];
    };
}

// issue #757: unified Ask/Delegate result — cowork DAG plan/auto-run or studio agent run
export interface AskDelegateResult {
    route: 'cowork' | 'studio';
    mode?: 'auto' | 'plan';
    workflow_id?: string;
    run_id?: string;
    plan?: ChatDelegateResult['plan'];
    studio?: {
        status: string;
        run_id: string;
        summary: string;
        result?: unknown;
    };
}

export interface FileReadResult {
    path: string;
    name: string;
    content: string;
    line_start: number;
    line_end: number;
    total_lines: number;
    truncated: boolean;
}

export interface RunArtifact {
    artifact_id: string;
    node_id: string;
    node_name: string;
    name: string;
    type: string;
    path: string;
    content: string;
    truncated: boolean;
    citations?: CitationRef[];
}

// issue #776/#782: run workspace file browser (backend safe_resolve does the
// anti-traversal enforcement; the UI only renders what the server returned)
export interface RunFileEntry {
    name: string;
    path: string;
    is_dir: boolean;
    size: number;
    modified: number;
}

export interface RunFileListing {
    execution_id: string;
    path: string;
    entries: RunFileEntry[];
    truncated: boolean;
    root: string;
}

export interface RunFileContent {
    execution_id: string;
    path: string;
    content: string;
    truncated: boolean;
    size: number;
}

// issue #779/#782: pre-run spend estimate — estimable=false carries an honest
// reason (no_workflow_id / engine_unavailable / no_token_history /
// price_not_configured), never a fabricated number
export interface SpendEstimate {
    estimable: boolean;
    reason?: string;
    samples: number;
    workflow_id?: string;
    tokens?: { mean: number; min: number; max: number };
    spend_usd?: number;
    spend_estimable?: boolean;
}

export interface TemplateInfo {
    id: string;
    name: string;
    description?: string;
    category?: string;
    tags?: string[];
    needs_ai?: boolean;
}

export interface SchedulerTask {
    id: string;
    name: string;
    workflow_id: string;
    trigger_type: string;
    trigger_config: Record<string, unknown>;
    status: string;
    created_at: number;
    last_run: number | null;
    next_run: number | null;
    run_count: number;
    fail_count: number;
    description: string;
    tags: string[];
}

export type SessionSource = 'engine' | 'space' | 'scheduler';

export interface SessionInfo {
    id: string;
    workflow_id: string;
    workflow_name: string;
    status: string;
    initial_input: Record<string, unknown>;
    execution_id: string;
    created_at: number;
    updated_at: number;
    completed_at: number | null;
    metadata: Record<string, unknown>;
    source: SessionSource;
    title: string;
    space_id: string;
    space_name: string;
    href: string;
}

export interface SpaceInfo {
    id: string;
    name: string;
    description: string;
    owner_id: string;
    status: string;
    created_at?: string;
}

export interface SpaceMemberInfo {
    user_id: string;
    display_name?: string;
    role?: string;
}

export interface SpaceMessage {
    id: string;
    user_id: string;
    agent_id?: string | null;
    role?: string;
    content: string;
    content_type?: string;
    attachments?: Array<string | Record<string, unknown>>;
    parent_msg_id?: string | null;
    thread_id?: string | null;
    metadata?: Record<string, unknown>;
    created_at?: string;
}

export interface ArtifactReview {
    status: 'approved' | 'rejected';
    reviewed_by: string;
    reviewed_at: string;
    note: string;
}

export interface SpaceArtifact {
    id: string;
    name: string;
    artifact_type: string;
    content: string;
    owner_user_id?: string;
    created_at?: string;
    metadata?: string | Record<string, unknown>;
}

export interface UsageInfo {
    tenant_id: string;
    usage: { spaces: number; messages: number; artifacts: number; agents: number };
    quotas: Record<string, number>;
    unlimited: boolean;
}

// issue #738: requirement-level work items spanning runs, with acceptance write-back
export interface WorkItemAcceptance {
    outcome: string;
    evidence: string;
    accepted_by: string;
    accepted_at: string;
}

export interface WorkItem {
    work_item_id: string;
    title: string;
    source: string;
    status: string;
    runs: string[];
    evidence: Record<string, unknown> | null;
    acceptance: WorkItemAcceptance | null;
    created_at: number;
    updated_at: number;
}

// issue #751: compact routable attribution digest on runs-list rows (None = no record)
export interface AttributionDigest {
    root_node_id: string | null;
    root_node_name: string | null;
    failure_class: string | null;
    error: string;
    downstream_count: number;
    upstream_healthy: boolean | null;
}

export interface WorkItemBillRow {
    run_id: string;
    node_id: string;
    stage: string;
    attempt: number;
    tokens: number;
    spend_estimate: number;
    status: string;
}

export interface WorkItemBill {
    schema: string;
    work_item_id: string;
    rows: WorkItemBillRow[];
    totals: {
        attempts: number;
        total_tokens: number;
        spend_estimate: number;
        amounts_are_estimates: boolean;
        paid: boolean;
        failed_runs_retained: number;
    };
    acceptance: WorkItemAcceptance | null;
}

export interface MobileOverview {
    runs: { run_id: string; workflow_name: string; status: string; created_at: number; error: string | null }[];
    pending_approvals: GuardApproval[];
    generated_at: number;
}

export interface SpaceNotification {
    id: string;
    space_id: string;
    user_id: string;
    notification_type: string;
    title: string;
    content?: string;
    read?: number;
    created_at?: string;
}

export interface PermissionMatrix {
    roles: string[];
    matrix: Record<string, Record<string, boolean>>;
}

export interface KbSearchResult {
    document_id?: string;
    document_name?: string;
    content?: string;
    score?: number;
}

export interface KbStatusInfo {
    kb_id?: string | null;
    bound?: boolean;
    document_count?: number;
}

export interface KbDocumentInfo {
    id?: string;
    document_id?: string;
    file_name?: string;
    name?: string;
    created_at?: string;
}

export interface ModelInfo {
    id: string;
    engine_type?: string;
}

export interface PluginInfo {
    id: string;
    name: string;
    category: string;
    version: string;
    description?: string;
    enabled?: boolean;
    installed?: boolean;
}

export interface RpcResponse<T> {
    jsonrpc: string;
    id?: unknown;
    result?: T;
    error?: { code: number; message: string; data?: unknown };
}

// issue #142: approval diff blocks — SequenceMatcher opcode slices; non-equal blocks can be accepted/rejected independently
export interface DiffBlock {
    index: number;
    tag: 'equal' | 'replace' | 'delete' | 'insert';
    old: string;
    new: string;
    old_start?: number;
    new_start?: number;
}

export interface ApprovalEvidence {
    node_id: string;
    node_name?: string;
    output?: Record<string, unknown>;
}

export interface GuardApproval {
    action_id: string;
    tool_name: string;
    source?: string;
    params?: Record<string, unknown>;
    ts?: number;
    workflow?: string;
    node_id?: string;
    execution_id?: string;
    diff_blocks?: DiffBlock[];
    artifacts?: ApprovalEvidence[];
}

export interface ClusterNodeInfo {
    node_id: string;
    host?: string;
    port?: number;
    role?: string;
    vram_total_mb?: number;
    vram_used_mb?: number;
    last_heartbeat_at?: number;
    tags?: string[];
}

export interface ClusterStateInfo {
    cluster_enabled: boolean;
    nodes: ClusterNodeInfo[];
    vram: Record<string, number>;
    total_allocated_mb: number;
}

async function get<T>(path: string): Promise<T> {
    return (await sdk.http.get<T>(path)).data;
}

async function post<T>(path: string, body?: unknown): Promise<T> {
    return (await sdk.http.post<T>(path, body)).data;
}

async function put<T>(path: string, body?: unknown): Promise<T> {
    return (await sdk.http.put<T>(path, body)).data;
}

async function del<T>(path: string): Promise<T> {
    return (await sdk.http.delete<T>(path)).data;
}

async function patch<T>(path: string, body?: unknown): Promise<T> {
    return (await sdk.http.request<T>(path, { method: 'PATCH', body })).data;
}

// issue #156: admin key lives only in browser-local storage (localStorage) and is sent per request via x-admin-key.
// sdk.http does not accept custom headers, so the admin console uses a separate same-origin fetch (the embedded shell does not host the admin console).
const ADMIN_KEY_STORAGE = 'fusion-cowork-admin-key';

export function adminKey(): string {
    try {
        return localStorage.getItem(ADMIN_KEY_STORAGE) ?? '';
    } catch {
        return '';
    }
}

export function saveAdminKey(key: string): void {
    try {
        if (key) localStorage.setItem(ADMIN_KEY_STORAGE, key);
        else localStorage.removeItem(ADMIN_KEY_STORAGE);
    } catch {
        // storage unavailable — header simply omitted
    }
}

async function adminRequest<T>(path: string, method: 'GET' | 'POST' = 'GET', body?: unknown): Promise<T> {
    const headers: Record<string, string> = {};
    if (body !== undefined) headers['content-type'] = 'application/json';
    const key = runtimeApiKey();
    if (key) headers['x-api-key'] = key;
    const admin = adminKey();
    if (admin) headers['x-admin-key'] = admin;
    const res = await fetch(apiBase() + path, {
        method,
        headers,
        body: body === undefined ? undefined : JSON.stringify(body),
    });
    if (!res.ok) throw new Error(`admin request failed: ${res.status}`);
    return (await res.json()) as T;
}

export interface AdminMember {
    user_id: string;
    role: string;
    tenant_id?: string;
    space_count?: number;
}

export interface AdminUsage {
    spaces: { spaces: number; messages: number; artifacts: number; agents: number };
    runs: { total: number; by_status: Record<string, number> };
    tokens: number;
}

export interface AdminAuditExport {
    resourceLogs: {
        scopeLogs: {
            scope: { name: string };
            logRecords: { severityText: string; body: { stringValue: string }; attributes: unknown[] }[];
        }[];
    }[];
}

export const adminApi = {
    members: () => adminRequest<{ mode: string; members: AdminMember[] }>('/api/admin/members'),
    usage: () => adminRequest<AdminUsage>('/api/admin/usage'),
    auditExport: (since = 0, limit = 200) =>
        adminRequest<AdminAuditExport>(`/api/admin/audit/export?since=${since}&limit=${limit}`),
    pushTest: () => adminRequest<{ enabled: boolean; delivered: boolean }>('/api/admin/push/test', 'POST', {}),
};

export interface SkillParamInfo {
    name: string;
    label: string;
    label_en: string;
    type: string;
    required: boolean;
    default: unknown;
    options: string[];
    placeholder: string;
}

export interface SkillPackageInfo {
    name: string;
    title: string;
    title_en: string;
    description: string;
    description_en: string;
    category: string;
    aliases: string[];
    params: SkillParamInfo[];
    instructions: string;
    output_template: string;
    handler: string;
    workflow: Record<string, unknown>;
    source: string;
    editable?: boolean;
}

export interface SkillRunResult {
    status?: string;
    summary?: string;
    data?: Record<string, unknown>;
    error?: string;
    errors?: string[];
}

// issue #170: Extensions console — Skills tab (JSON user packs) + Knowledge tab (fusion-rag).
export interface ExtensionSkill {
    name: string;
    description: string;
    type: string;
    category: string;
    capability: string;
    cap_status: string;
}

export interface ExtensionSkillInstallResult {
    installed: boolean;
    name?: string;
    capability?: string;
    problems?: string[];
}

export interface ExtensionSkillTestResult {
    ok: boolean;
    result?: unknown;
    duration_ms?: number;
    error?: string;
}

export interface RagHealth {
    ok: boolean;
    version?: string;
    status?: string;
    error?: string;
}

export interface RagKbRow {
    kb_id: string;
    name: string;
    description: string;
    document_count?: number | null;
    capability: string | null;
    cap_status: string | null;
}

export interface RagKbList {
    bases: RagKbRow[];
    total: number;
    page: number;
    page_size: number;
    error?: string;
}

// issue #228: capability marketplace — workspace pool of skills/connectors/subagents.
export type CapabilityType = 'skill' | 'connector' | 'subagent';

export interface CapabilityScope {
    id: string;
    sensitive: boolean;
}

export interface CapabilityUsageStats {
    count: number;
    last_used_at: number | null;
}

export interface CapabilityAuditEntry {
    run_id: string;
    workflow: string;
    node: string;
    detail: string;
    verdict: string;
    actor: string;
    ts: number;
}

export interface CapabilityItem {
    id: string;
    type: CapabilityType;
    name: string;
    title: string;
    title_en?: string;
    description: string;
    description_en?: string;
    source: string;
    installed: boolean;
    enabled: boolean;
    installed_at?: number | null;
    usage: CapabilityUsageStats;
    audit_count: number;
    granted_scopes: string[];
    connected: boolean;
    requires_approval: boolean;
    sensitive_scopes: string[];
    scopes: CapabilityScope[];
    auth?: { kind: string; configured: boolean };
    detail_route?: string;
    spawn_policy?: { mode?: string; requires_approval?: boolean; timeout_s?: number };
    detail?: Record<string, unknown>;
    [key: string]: unknown;
}

export interface CapabilitySource {
    name: string;
    available: boolean;
    error?: string;
}

export interface CapabilityCatalog {
    workspace_id: string;
    skills: CapabilityItem[];
    connectors: CapabilityItem[];
    subagents: CapabilityItem[];
    sources: CapabilitySource[];
    count: number;
}

export interface CapabilityUsageRecord {
    workspace_id: string;
    id: string;
    usage: CapabilityUsageStats;
    audit: CapabilityAuditEntry[];
}

export interface CapabilityMutation {
    workspace_id: string;
    capability: CapabilityItem;
}

export interface SearchItem {
    title: string;
    route: string;
    kind: string;
    capability_id?: string;
}

export interface RagDocument {
    file_name?: string;
    doc_path?: string;
    name?: string;
    chunk_count?: number;
    chunks?: number;
    char_count?: number;
}

export interface RagHit {
    text: string;
    doc_path: string;
    score?: number;
}

export interface BrowserStatus {
    running: boolean;
    port?: number;
    profile_dir?: string;
    pid?: number;
    url?: string;
    headless?: boolean;
    cookies_imported?: number;
}

export interface FusionBrowserStatus {
    running: boolean;
    pid?: number | null;
    socket_path?: string | null;
    binary?: string | null;
    mode?: string;
    sessions?: Record<string, { session_id: string; run_id?: string; profile_id?: string }>;
    profiles?: Record<string, string>;
    allowed_origins?: string[];
}

async function authHeaders(json = false): Promise<Record<string, string>> {
    const headers: Record<string, string> = {};
    if (json) headers['content-type'] = 'application/json';
    const key = runtimeApiKey();
    if (key) headers['x-api-key'] = key;
    return headers;
}

export const api = {
    nodes: () => get<{ nodes: NodeInfo[]; count: number }>('/api/nodes'),
    workflows: () => get<{ workflows: WorkflowListItem[]; count: number }>('/api/workflows'),
    workflow: (id: string) => get<WorkflowRecord>(`/api/workflows/${encodeURIComponent(id)}`),
    createWorkflow: (record: { id?: string; name: string; description: string; workflow: unknown }) =>
        post<WorkflowRecord>('/api/workflows', record),
    updateWorkflow: (id: string, record: { name: string; description: string; workflow: unknown }) =>
        sdk.http.put<WorkflowRecord>(`/api/workflows/${encodeURIComponent(id)}`, record).then((r) => r.data),
    deleteWorkflow: (id: string) => sdk.http.delete(`/api/workflows/${encodeURIComponent(id)}`),
    startRun: (body: {
        workflow?: unknown;
        workflow_id?: string;
        name?: string;
        memory?: boolean;
        inputs?: Record<string, unknown>;
        source?: string;
        labels?: Record<string, string>;
        space_id?: string;
    }) => post<{ run_id: string; status: string }>('/api/runs', body),
    runs: (spaceId = '') =>
        get<{ runs: RunListItem[]; count: number }>(
            `/api/runs${spaceId ? `?space_id=${encodeURIComponent(spaceId)}` : ''}`
        ),
    run: (id: string) => get<RunRecord>(`/api/runs/${encodeURIComponent(id)}`),
    runArtifacts: (id: string) =>
        get<{ artifacts: RunArtifact[]; count: number; review: RunReview | null }>(
            `/api/runs/${encodeURIComponent(id)}/artifacts`
        ),
    reviewRun: (id: string, approved: boolean, note = '') =>
        post<{ run_id: string; review: RunReview; workflow?: unknown }>(`/api/runs/${encodeURIComponent(id)}/review`, {
            approved,
            note,
        }),
    cancelRun: (id: string) => post<{ status: string }>(`/api/runs/${encodeURIComponent(id)}/cancel`),
    pauseRun: (id: string) => post<{ status: string }>(`/api/runs/${encodeURIComponent(id)}/pause`),
    resumeRun: (id: string) => post<{ status: string }>(`/api/runs/${encodeURIComponent(id)}/resume`),
    // issue #776/#782: run workspace files — 404 no_workspace / 400 bad_path come back as errors
    runFiles: (id: string, path = '') =>
        get<RunFileListing>(
            `/api/runs/${encodeURIComponent(id)}/files${path ? `?path=${encodeURIComponent(path)}` : ''}`
        ),
    runFileContent: (id: string, path: string) =>
        get<RunFileContent>(`/api/runs/${encodeURIComponent(id)}/files/content?path=${encodeURIComponent(path)}`),
    // issue #779/#782: pre-run spend estimate for the run confirm card
    estimateSpend: (workflowId: string) => post<SpendEstimate>('/api/ai/estimate-spend', { workflow_id: workflowId }),
    // issue #226: rerun terminal runs from a given step — the new run links back to the original run
    resumeRunFrom: (id: string, nodeId: string) =>
        post<{ run_id: string; resumed_from: string; resume_of: string; snapshot_steps: number }>(
            `/api/runs/${encodeURIComponent(id)}/resume-from`,
            { node_id: nodeId }
        ),
    // issue #233: artifact card proxy — fusion-artifacts-engine v0.6.0 contract fields
    artifactCard: (id: string) => get<{ artifact: ArtifactCardData }>(`/api/artifacts/refs/${encodeURIComponent(id)}`),
    directive: (
        id: string,
        body: {
            action: 'set_params' | 'insert_node' | 'skip_remaining' | 'inject' | 'override_output';
            node_id?: string;
            params?: Record<string, unknown>;
            node?: Record<string, unknown>;
            after_node_id?: string;
            input?: Record<string, unknown>;
            // issue #227/#224: directive injection into a running run — sent by the interrupt composer
            instruction?: string;
            merge?: Record<string, unknown>;
        }
    ) =>
        post<{ status: string; run_id: string; action: string }>(`/api/runs/${encodeURIComponent(id)}/directive`, body),
    templates: (category = '') =>
        get<{ templates: TemplateInfo[]; count: number }>(`/api/templates?category=${encodeURIComponent(category)}`),
    template: (id: string) => get<TemplateInfo>(`/api/templates/${encodeURIComponent(id)}`),
    // issue #294: one-click launch templates — params collected via schema form, server replaces ${param.X} before starting the run
    launchTemplate: (id: string, params: Record<string, unknown>) =>
        post<{ run_id: string; status: string }>(`/api/templates/${encodeURIComponent(id)}/launch`, { params }),
    // issue #400: intake mode — requirement in, slug/private repo/registry derived
    // issue #413: review_arch — architecture review gate B opt-in at intake
    launchTemplateIntake: (
        id: string,
        body: { requirement: string; slug_hint?: string; dry_run?: boolean; review_arch?: boolean }
    ) =>
        post<{
            status: string;
            run_id?: string;
            plan: { slug: string; suggested_from: string; repo: string; dry_run: boolean };
        }>(`/api/templates/${encodeURIComponent(id)}/launch-intake`, body),
    // issue #261: template assets — publish/import/delete/export
    publishTemplate: (body: { name: string; description?: string; category?: string; workflow: unknown }) =>
        post<{ id: string; name: string }>('/api/templates', body),
    importTemplate: (body: unknown) => post<{ id: string; name: string }>('/api/templates/import', body),
    deleteTemplate: (id: string) => sdk.http.delete(`/api/templates/${encodeURIComponent(id)}`),
    templateExport: async (id: string): Promise<string> => {
        const res = await fetch(`${apiBase()}/api/templates/${encodeURIComponent(id)}/export`, {
            headers: await authHeaders(),
        });
        if (!res.ok) throw new Error(`export failed: ${res.status}`);
        const blob = await res.blob();
        return URL.createObjectURL(blob);
    },
    // issue #263: repo onboarding wizard
    wizardRepos: (org: string) =>
        get<{ repos: { name: string; full_name: string; private: boolean; default_branch: string }[]; count: number }>(
            `/api/wizard/repos?org=${encodeURIComponent(org)}`
        ),
    wizardPreview: (body: {
        org: string;
        repos: string[];
        codeowners?: Record<string, string[]>;
        protected_checks?: string[];
    }) =>
        post<{ plans: { repo: string; branch: string; actions: { op: string; target: string; detail: string }[] }[] }>(
            '/api/wizard/preview',
            body
        ),
    wizardApply: (body: {
        org: string;
        repos: string[];
        codeowners?: Record<string, string[]>;
        protected_checks?: string[];
    }) =>
        post<{ results: { repo: string; branch: string; applied: { op: string; target: string }[] }[] }>(
            '/api/wizard/apply',
            body
        ),
    wizardTeardown: (body: { org: string; repos: string[] }) =>
        post<{ results: { repo: string; removed: { op: string; target: string }[]; note?: string }[] }>(
            '/api/wizard/teardown',
            body
        ),
    // Web capability completion: permission rules / benchmark / system / team / sessions / db
    permissionRules: () =>
        get<{ level: string; rules: { tool_name: string; allowed: boolean; scope: string }[] }>(
            '/api/permissions/rules'
        ),
    addPermissionRule: (body: { tool_name: string; allowed: boolean; scope?: string }) =>
        post<{ tool_name: string; allowed: boolean; scope: string }>('/api/permissions/rules', body),
    deletePermissionRules: (toolName: string) =>
        sdk.http.delete(`/api/permissions/rules/${encodeURIComponent(toolName)}`),
    setPermissionLevel: (level: string) => put<{ level: string }>('/api/permissions/level', { level }),
    benchmarkRun: (body: {
        specs: { node: string; params?: Record<string, unknown> }[];
        repeats?: number;
        wait?: boolean;
    }) => post<{ started: boolean; finished?: boolean }>('/api/benchmark/run', body),
    benchmarkStatus: () =>
        get<{
            running: boolean;
            results: { node_name: string; status: string; latency_ms: number; error: string }[];
            summary: Record<string, unknown>;
            error: string;
        }>('/api/benchmark/status'),
    systemInfo: () =>
        get<{
            version: string;
            python: string;
            platform: string;
            node_count: number;
            disk_free_gb: number | null;
            disk_total_gb: number | null;
            pid: number;
        }>('/api/system/info'),
    systemClean: (dryRun: boolean) =>
        post<{ dry_run: boolean; outputs: Record<string, string> }>('/api/system/clean', { dry_run: dryRun }),
    teamStatus: () => get<{ running: boolean; queued?: number }>('/api/team/status'),
    teamRoster: () => get<{ agents: Record<string, unknown>[]; count: number; db: string }>('/api/team/roster'),
    teamRegister: (body: { agent_id: string; workflow_id?: string; name?: string; team?: string; enabled?: boolean }) =>
        post<Record<string, unknown>>('/api/team/roster', body),
    teamRemove: (agentId: string) => sdk.http.delete(`/api/team/roster/${encodeURIComponent(agentId)}`),
    teamSend: (body: { sender: string; recipient: string; body: string; kind?: string; team?: string }) =>
        post<Record<string, unknown>>('/api/team/send', body),
    teamInbox: (agentId: string, unread = 1) =>
        get<{ agent_id: string; messages: Record<string, unknown>[]; count: number }>(
            `/api/team/inbox?agent_id=${encodeURIComponent(agentId)}&unread=${unread}`
        ),
    teamPool: (start: boolean) =>
        start
            ? post<{ running: boolean }>('/api/team/pool/start', {})
            : post<{ running: boolean }>('/api/team/pool/stop', {}),
    forkSession: (id: string, fromStep = 0) =>
        post<{ session_id: string }>(`/api/sessions/${encodeURIComponent(id)}/fork`, { from_step: fromStep }),
    // flywheel compile: trajectory JSONL -> executable workflow (one condition-extraction LLM call)
    compileTrajectory: (body: { session_id: string; run_id?: string; workflow_name?: string; model?: string }) =>
        post<{
            plan: { steps?: unknown[] } | unknown[];
            node_ids: string[];
            steps_used: number;
            workflow: { name?: string };
        }>('/api/trajectory/compile', body),
    cleanupSessions: (days: number) => post<{ removed: number; days: number }>('/api/sessions/cleanup', { days }),
    dbBackup: (body: { dsn?: string; dest?: string }) => post<{ path: string }>('/api/admin/db/backup', body),
    speechConfig: () => get<{ url: string; token: string; ingress_enabled: boolean }>('/api/speech/config'),
    speechHealth: () =>
        get<{ status: string; version?: string; stt_model?: string; tts_model?: string; error?: string }>(
            '/api/speech/health'
        ),
    schedulerTasks: () => get<{ tasks: SchedulerTask[]; count: number }>('/api/scheduler/tasks'),
    createSchedulerTask: (body: {
        name: string;
        workflow_id: string;
        cron?: string;
        interval_minutes?: number;
        description?: string;
    }) => post<{ id: string; status: string }>('/api/scheduler/tasks', body),
    pauseSchedulerTask: (id: string) =>
        post<{ id: string; status: string }>(`/api/scheduler/tasks/${encodeURIComponent(id)}/pause`),
    resumeSchedulerTask: (id: string) =>
        post<{ id: string; status: string }>(`/api/scheduler/tasks/${encodeURIComponent(id)}/resume`),
    runNowSchedulerTask: (id: string) =>
        post<{ id: string; triggered: boolean; workflow_id: string; run_count: number }>(
            `/api/scheduler/tasks/${encodeURIComponent(id)}/run-now`
        ),
    deleteSchedulerTask: (id: string) => sdk.http.delete(`/api/scheduler/tasks/${encodeURIComponent(id)}`),
    generateWorkflow: (body: { prompt: string; model?: string; context?: Record<string, unknown> }) =>
        post<{ workflow: { name?: string; description?: string; nodes: CanvasNodeDef[]; edges: CanvasEdgeDef[] } }>(
            '/api/ai/generate-workflow',
            body
        ),
    // issue #148: chat-first delegation — simple tasks execute directly (auto), complex tasks return a plan pending approval (plan)
    chatDelegate: (body: { prompt: string; model?: string; memory?: boolean }) =>
        post<ChatDelegateResult>('/api/ai/chat-delegate', body),
    // issue #757: unified Ask/Delegate — router picks cowork DAG vs studio agent
    askDelegate: (body: { prompt: string; model?: string; memory?: boolean; route?: 'auto' | 'cowork' | 'studio' }) =>
        post<AskDelegateResult>('/api/ai/ask-delegate', body),
    // issue #150: citation tracing — read referenced file contents (within sandbox scope)
    readFile: (path: string) => get<FileReadResult>(`/api/files/read?path=${encodeURIComponent(path)}`),
    // issue #149: in-place AI revision of artifacts
    spaceAiRevise: (id: string, aid: string, body: { selection: string; instruction: string; model?: string }) =>
        post<{ selection: string; revised: string; diff_blocks: DiffBlock[]; model: string }>(
            `/api/space/spaces/${encodeURIComponent(id)}/artifacts/${encodeURIComponent(aid)}/ai_revise`,
            body
        ),
    spaceApplyRevision: (
        id: string,
        aid: string,
        body: { selection: string; revised: string; model?: string; accepted_blocks?: number[] }
    ) =>
        post<{ id: string; applied: boolean; revision_count: number }>(
            `/api/space/spaces/${encodeURIComponent(id)}/artifacts/${encodeURIComponent(aid)}/apply_revision`,
            body
        ),
    sessions: (status = '', source = '') =>
        get<{ sessions: SessionInfo[]; count: number }>(
            `/api/sessions?status=${encodeURIComponent(status)}&source=${encodeURIComponent(source)}`
        ),
    session: (id: string) => get<SessionInfo>(`/api/sessions/${encodeURIComponent(id)}`),
    // space surface (mounted sub-app /api/space)
    spaces: () => get<SpaceInfo[]>('/api/space/spaces'),
    createSpace: (body: { name: string; description?: string }) => post<SpaceInfo>('/api/space/spaces', body),
    deleteSpace: (id: string) => sdk.http.delete(`/api/space/spaces/${encodeURIComponent(id)}`),
    // issue #223: home directory aggregation + inviting members within a workspace
    workspaces: () => get<{ workspaces: WorkspaceInfo[]; available: boolean }>('/api/workspaces'),
    // issue #251: system working-directory enumeration — new directory names must be chosen here; path= subdirectory drill-down
    systemDirectories: (path = '') =>
        get<SystemDirListing>(`/api/workspaces/system-dirs${path ? `?path=${encodeURIComponent(path)}` : ''}`),
    addSpaceMember: (id: string, body: { user_id: string; role?: string; display_name?: string }) =>
        post<SpaceMemberInfo>(`/api/space/spaces/${encodeURIComponent(id)}/members`, body),
    spaceMembers: (id: string) => get<SpaceMemberInfo[]>(`/api/space/spaces/${encodeURIComponent(id)}/members`),
    spaceAgents: (id: string) =>
        get<Array<{ id: string; name?: string }>>(`/api/space/spaces/${encodeURIComponent(id)}/agents`),
    spaceMessages: (id: string) => get<SpaceMessage[]>(`/api/space/spaces/${encodeURIComponent(id)}/messages`),
    sendSpaceMessage: (id: string, content: string, model = '', parentMsgId?: string) =>
        post<SpaceMessage>(`/api/space/spaces/${encodeURIComponent(id)}/messages`, {
            user_id: 'local_user',
            content,
            model: model || undefined,
            parent_msg_id: parentMsgId || undefined,
        }),
    spaceArtifacts: (id: string) => get<SpaceArtifact[]>(`/api/space/spaces/${encodeURIComponent(id)}/artifacts`),
    spaceArtifact: (id: string, aid: string) =>
        get<SpaceArtifact>(`/api/space/spaces/${encodeURIComponent(id)}/artifacts/${encodeURIComponent(aid)}`),
    createSpaceArtifact: (id: string, body: { name: string; artifact_type?: string; content?: string }) =>
        post<SpaceArtifact>(`/api/space/spaces/${encodeURIComponent(id)}/artifacts`, body),
    reviewArtifact: (id: string, aid: string, approved: boolean, note = '') =>
        post<{ artifact_id: string; review: ArtifactReview }>(
            `/api/space/spaces/${encodeURIComponent(id)}/artifacts/${encodeURIComponent(aid)}/review`,
            { approved, note }
        ),
    usage: () => get<UsageInfo>('/api/usage'),
    workItems: () => get<{ items: WorkItem[]; count: number }>('/api/work-items'),
    workItem: (id: string) =>
        get<{ item: WorkItem; bill: WorkItemBill; runs_missing: string[] }>(
            `/api/work-items/${encodeURIComponent(id)}`
        ),
    createWorkItem: (title: string, source = '', runIds: string[] = []) =>
        post<WorkItem>('/api/work-items', { title, source, run_ids: runIds }),
    createWorkItemFromRun: (runId: string, nodeId = '') =>
        post<WorkItem>('/api/work-items/from-run', { run_id: runId, node_id: nodeId }),
    attachWorkItemRun: (id: string, runId: string) =>
        post<WorkItem>(`/api/work-items/${encodeURIComponent(id)}/runs`, { run_id: runId }),
    recordWorkItemAcceptance: (id: string, outcome: string, evidence = '', acceptedBy = '') =>
        post<WorkItem>(`/api/work-items/${encodeURIComponent(id)}/acceptance`, {
            outcome,
            evidence,
            accepted_by: acceptedBy,
        }),
    mobileOverview: () => get<MobileOverview>('/api/mobile/overview'),
    deliver: (runId: string, targetDeviceId = '') =>
        post<{ delivered: boolean; run_id: string; receiver: string }>('/api/deliver', {
            run_id: runId,
            target_device_id: targetDeviceId || undefined,
        }),
    updateSpaceMemberRole: (id: string, userId: string, role: string) =>
        sdk.http
            .put<{ user_id: string; role: string }>(
                `/api/space/spaces/${encodeURIComponent(id)}/members/${encodeURIComponent(userId)}`,
                { role }
            )
            .then((r) => r.data),
    spacePermissions: (id: string) => get<PermissionMatrix>(`/api/space/spaces/${encodeURIComponent(id)}/permissions`),
    spaceNotifications: (unreadOnly = false) =>
        get<SpaceNotification[]>(`/api/space/notifications?unread_only=${unreadOnly}`),
    markSpaceNotificationRead: (nid: string) =>
        post<{ marked: boolean }>(`/api/space/notifications/${encodeURIComponent(nid)}/read`),
    kbSearch: (id: string, q: string, topK = 5) =>
        get<KbSearchResult[]>(
            `/api/space/spaces/${encodeURIComponent(id)}/kb/search?q=${encodeURIComponent(q)}&top_k=${topK}`
        ),
    kbStatus: (id: string) => get<KbStatusInfo>(`/api/space/spaces/${encodeURIComponent(id)}/kb/status`),
    kbDocuments: (id: string) => get<KbDocumentInfo[]>(`/api/space/spaces/${encodeURIComponent(id)}/kb/documents`),
    kbBind: (id: string) =>
        post<{ kb_id: string }>(`/api/space/spaces/${encodeURIComponent(id)}/kb/bind`, { operator_id: 'local_user' }),
    kbUnbind: (id: string) =>
        post<{ unbound: boolean }>(`/api/space/spaces/${encodeURIComponent(id)}/kb/unbind`, {
            operator_id: 'local_user',
        }),
    models: () =>
        get<{ models: ModelInfo[]; count: number; total?: number; stale?: boolean; unavailable?: boolean }>(
            '/api/models'
        ),
    pendingApprovals: () => get<{ approvals: GuardApproval[] }>('/api/permissions/pending'),
    confirmApproval: (
        actionId: string,
        approved: boolean,
        scope?: string,
        acceptedBlocks?: number[],
        once?: boolean,
        editedParams?: Record<string, unknown>,
        comment?: string
    ) =>
        post<{
            action_id: string;
            approved: boolean;
            confirmed: boolean;
            once?: boolean;
            reason?: string;
            edited_params?: Record<string, unknown>;
        }>(`/api/permissions/pending/${encodeURIComponent(actionId)}/confirm`, {
            approved,
            ...(scope ? { scope } : {}),
            ...(acceptedBlocks ? { accepted_blocks: acceptedBlocks } : {}),
            ...(once ? { once: true } : {}),
            ...(editedParams ? { edited_params: editedParams } : {}),
            // issue #328: reject review findings — merged into producing-node inputs when the revision loop reruns
            ...(comment ? { comment } : {}),
        }),
    spaceInstructions: (spaceId: string) =>
        get<{ space_id: string; instructions: string }>(
            `/api/space/spaces/${encodeURIComponent(spaceId)}/instructions`
        ),
    saveSpaceInstructions: (spaceId: string, instructions: string) =>
        put<{ space_id: string; instructions: string }>(
            `/api/space/spaces/${encodeURIComponent(spaceId)}/instructions`,
            { instructions }
        ),
    clusterState: () => get<ClusterStateInfo>('/api/cluster/state'),
    skillPackages: () => get<{ skills: SkillPackageInfo[]; count: number }>('/api/skills'),
    skillPackage: (name: string) => get<SkillPackageInfo>(`/api/skills/${encodeURIComponent(name)}`),
    runSkillPackage: async (name: string, params: Record<string, unknown>): Promise<SkillRunResult> => {
        const res = await fetch(`${apiBase()}/api/skills/${encodeURIComponent(name)}/run`, {
            method: 'POST',
            headers: await authHeaders(true),
            body: JSON.stringify({ params }),
        });
        const body = (await res.json().catch(() => ({}))) as SkillRunResult;
        if (!res.ok && !body.error) body.error = `run failed: ${res.status}`;
        return body;
    },
    // issue #255: markdown skill pack CRUD (user-directory packs editable, built-in packs read-only)
    skillSource: (name: string) =>
        get<{ name: string; editable: boolean; markdown: string }>(`/api/skills/${encodeURIComponent(name)}/source`),
    saveSkillPackage: (markdown: string) =>
        put<SkillPackageInfo & { saved: boolean; editable: boolean; problems?: string[] }>('/api/skills', {
            markdown,
        }),
    deleteSkillPackage: (name: string) =>
        del<{ deleted: boolean; name: string }>(`/api/skills/${encodeURIComponent(name)}`),
    browserStatus: () => get<BrowserStatus>('/api/browser/status'),
    // issue #170: Extensions console
    extensionSkills: () => get<{ skills: ExtensionSkill[]; count: number }>('/api/extensions/skills'),
    installExtensionSkill: (doc: Record<string, unknown>) =>
        post<ExtensionSkillInstallResult>('/api/extensions/skills', doc),
    testExtensionSkill: async (name: string, args: string): Promise<ExtensionSkillTestResult> => {
        const res = await fetch(`${apiBase()}/api/extensions/skills/${encodeURIComponent(name)}/test`, {
            method: 'POST',
            headers: await authHeaders(true),
            body: JSON.stringify({ args }),
        });
        const body = (await res.json().catch(() => ({}))) as ExtensionSkillTestResult;
        if (!res.ok && !body.error) body.error = `test failed: ${res.status}`;
        body.ok = res.ok && body.ok !== false;
        return body;
    },
    removeExtensionSkill: (name: string) =>
        del<{ deleted: boolean; capability_removed: boolean }>(`/api/extensions/skills/${encodeURIComponent(name)}`),
    // issue #228: capability marketplace
    capabilities: (workspaceId = '', q = '', type = '') => {
        const params = new URLSearchParams();
        if (workspaceId) params.set('workspace_id', workspaceId);
        if (q) params.set('q', q);
        if (type) params.set('type', type);
        const qs = params.toString();
        return get<CapabilityCatalog>(`/api/capabilities${qs ? `?${qs}` : ''}`);
    },
    installCapability: (type: CapabilityType, id: string, workspaceId = '') =>
        post<{ installed: boolean } & CapabilityMutation>(
            `/api/capabilities/${type}/${encodeURIComponent(id)}/install`,
            { workspace_id: workspaceId }
        ),
    uninstallCapability: (type: CapabilityType, id: string, workspaceId = '') =>
        del<{ uninstalled: boolean; workspace_id: string; id: string }>(
            `/api/capabilities/${type}/${encodeURIComponent(id)}?workspace_id=${encodeURIComponent(workspaceId)}`
        ),
    setCapabilityEnabled: (type: CapabilityType, id: string, enabled: boolean, workspaceId = '') =>
        patch<CapabilityMutation>(`/api/capabilities/${type}/${encodeURIComponent(id)}/enabled`, {
            workspace_id: workspaceId,
            enabled,
        }),
    grantCapabilityScopes: (id: string, scopes: string[], approve = false, workspaceId = '') =>
        post<{ sensitive_approved: string[] } & CapabilityMutation>(
            `/api/capabilities/connectors/${encodeURIComponent(id)}/scopes`,
            { workspace_id: workspaceId, scopes, approve }
        ),
    startConnectorOAuth: (id: string, workspaceId = '') =>
        post<{ authorize_url: string; state: string; expires_in: number }>(
            `/api/capabilities/connectors/${encodeURIComponent(id)}/oauth/start`,
            { workspace_id: workspaceId }
        ),
    revokeConnector: (id: string, workspaceId = '') =>
        post<{ revoked: boolean; workspace_id: string; id: string }>(
            `/api/capabilities/connectors/${encodeURIComponent(id)}/revoke`,
            { workspace_id: workspaceId }
        ),
    capabilityUsage: (type: CapabilityType, id: string, workspaceId = '') =>
        get<CapabilityUsageRecord>(
            `/api/capabilities/${type}/${encodeURIComponent(id)}/usage?workspace_id=${encodeURIComponent(workspaceId)}`
        ),
    subagentDefinition: (id: string, workspaceId = '') =>
        get<{ kind: string; definition: Record<string, unknown> }>(
            `/api/capabilities/subagents/${encodeURIComponent(id)}/definition?workspace_id=${encodeURIComponent(
                workspaceId
            )}`
        ),
    spawnSubagent: (id: string, input: string, workspaceId = '', approve = false) =>
        post<{ kind: string; run_id?: string; route?: string; result?: unknown; spawn_policy?: unknown }>(
            `/api/capabilities/subagents/${encodeURIComponent(id)}/spawn`,
            { workspace_id: workspaceId, input, approve }
        ),
    search: (q: string) => get<{ items: SearchItem[] }>(`/api/search?q=${encodeURIComponent(q)}`),
    ragHealth: () => get<RagHealth>('/api/extensions/rag/health'),
    ragKbs: (q: string, page: number, pageSize: number) =>
        get<RagKbList>(`/api/extensions/rag/kb?q=${encodeURIComponent(q)}&page=${page}&page_size=${pageSize}`),
    createRagKb: (name: string, description: string, wire: boolean) =>
        post<{ kb_id: string; capability: string | null; detail?: string }>('/api/extensions/rag/kb', {
            name,
            description,
            wire,
        }),
    wireRagKb: (kbId: string, wired: boolean) =>
        post<{ wired: boolean; capability: string | null; capabilities_disabled: string[] }>(
            `/api/extensions/rag/kb/${encodeURIComponent(kbId)}/wire`,
            { wired }
        ),
    ragDocuments: async (kbId: string): Promise<{ documents: RagDocument[] }> => {
        const res = await fetch(`${apiBase()}/api/extensions/rag/kb/${encodeURIComponent(kbId)}/documents`, {
            headers: await authHeaders(),
        });
        const body = (await res.json().catch(() => ({}))) as { documents?: RagDocument[]; detail?: string };
        if (!res.ok) throw new Error(body.detail ?? `documents failed: ${res.status}`);
        return { documents: body.documents ?? [] };
    },
    uploadRagDocument: async (kbId: string, file: File): Promise<{ chunks?: number | null }> => {
        const fd = new FormData();
        fd.append('file', file);
        const res = await fetch(`${apiBase()}/api/extensions/rag/kb/${encodeURIComponent(kbId)}/documents`, {
            method: 'POST',
            headers: await authHeaders(),
            body: fd,
        });
        const body = (await res.json().catch(() => ({}))) as { chunks?: number | null; detail?: string };
        if (!res.ok) throw new Error(body.detail ?? `upload failed: ${res.status}`);
        return body;
    },
    searchRagKb: async (kbId: string, query: string): Promise<RagHit[]> => {
        const res = await fetch(`${apiBase()}/api/extensions/rag/kb/${encodeURIComponent(kbId)}/search`, {
            method: 'POST',
            headers: await authHeaders(true),
            body: JSON.stringify({ query, top_k: 5 }),
        });
        const body = await res.json();
        if (!res.ok) throw new Error(body?.detail ?? `search failed: ${res.status}`);
        return Array.isArray(body) ? body : [];
    },
    browserLaunch: (body: { url?: string; headless?: boolean; import_cookies?: string }) =>
        post<BrowserStatus>('/api/browser/launch', body),
    browserClose: () => post<{ closed: boolean }>('/api/browser/close'),
    browserScreenshot: async (): Promise<string> => {
        const res = await fetch(`${apiBase()}/api/browser/screenshot`, { headers: await authHeaders() });
        if (!res.ok) throw new Error(`screenshot failed: ${res.status}`);
        const blob = await res.blob();
        return URL.createObjectURL(blob);
    },
    fusionBrowserStatus: () => get<FusionBrowserStatus>('/api/fusion-browser/status'),
    fusionBrowserLaunch: (body: { url?: string; allowed_origins?: string[] }) =>
        post<FusionBrowserStatus>('/api/fusion-browser/launch', body),
    fusionBrowserSession: (body: { run_id?: string; initial_url?: string; mode?: string }) =>
        post<{ session_id: string; run_id?: string; profile_id?: string; initial_url?: string }>(
            '/api/fusion-browser/session',
            body
        ),
    fusionBrowserImportCookies: (body: { session_id: string; browser: string; profile?: string }) =>
        post<{ browser: string; imported: number; skipped_app_bound: number; skipped_other: number }>(
            '/api/fusion-browser/import-cookies',
            body
        ),
    fusionBrowserFinish: (body: { run_id?: string; keep_profile?: boolean }) =>
        post<{ closed_sessions: string[]; deleted_profiles: string[]; engine_running: boolean }>(
            '/api/fusion-browser/finish',
            body
        ),
    fusionBrowserClose: () => post<FusionBrowserStatus>('/api/fusion-browser/close'),
    // issue #595: demand engine — leads / metrics / catalog / settings
    demandLeads: (status = '', limit = 200) =>
        get<{ leads: DemandLead[]; count: number }>(
            `/api/demand/leads?status=${encodeURIComponent(status)}&limit=${limit}`
        ),
    demandLead: (id: number) => get<DemandLead>(`/api/demand/leads/${id}`),
    approveDemandLead: (id: number, pick: 'a' | 'b', text = '') =>
        post<DemandLead>(`/api/demand/leads/${id}/approve`, { pick, ...(text ? { text } : {}) }),
    discardDemandLead: (id: number, reason = '') => post<DemandLead>(`/api/demand/leads/${id}/discard`, { reason }),
    demandMetrics: () => get<DemandMetrics>('/api/demand/metrics'),
    demandCatalog: () => get<DemandCatalog>('/api/demand/catalog'),
    saveDemandCatalog: (catalog: DemandCatalog) =>
        put<{ version: string; previous_version: string; parked_re_scored: number }>('/api/demand/catalog', catalog),
    demandSettings: () => get<DemandSettings>('/api/demand/settings'),
    saveDemandSettings: (body: DemandSettingsInput) =>
        put<{ saved: boolean; env_path: string }>('/api/demand/settings', body),
    testDemandSettings: () =>
        post<{ ok: boolean; latency_ms?: number; cursor?: number; error?: string }>('/api/demand/settings/test'),
    rpc: <T>(method: string, params?: Record<string, unknown>) =>
        post<RpcResponse<T>>('/rpc', { jsonrpc: '2.0', id: Date.now(), method, params: params ?? {} }).then((resp) => {
            if (resp.error) throw new Error(resp.error.message || `rpc error ${resp.error.code}`);
            return resp.result as T;
        }),
};

// issue #596: demand engine GUI types (wire contract of /api/demand/*, issue #595)
export interface DemandLead {
    id: number;
    source: string;
    title: string;
    description: string;
    budget_hint: string;
    status: string;
    skills?: string[];
    matched_capabilities?: string[];
    match_score?: number;
    match_reason?: string;
    catalog_version?: string;
    draft_a?: string;
    draft_b?: string;
    draft_meta?: { model_a?: string; model_b?: string; latency_a_ms?: number; latency_b_ms?: number };
    draft_pick?: string;
    draft_final?: string;
    discard_reason?: string;
}

export interface DemandMetrics {
    total_picks: number;
    pick_rate_local: number;
    pick_rate_cloud: number;
    avg_edit_distance: number;
    per_capability_win_rate: Record<string, number>;
}

export interface DemandCapability {
    id: string;
    enabled?: boolean;
    name_en?: string;
    name_zh?: string;
    price_cny?: number;
    budget_min_cny?: number;
    budget_max_cny?: number;
    keywords?: string[];
}

export interface DemandCatalog {
    version: string;
    updated?: string;
    note?: string;
    capabilities: DemandCapability[];
}

export interface DemandSettings {
    host: string;
    port: number;
    user: string;
    folder: string;
    password_present: boolean;
    env_path: string;
    cursor?: number;
    last_test?: { ok: boolean; latency_ms?: number; cursor?: number; error?: string; tested_at?: number } | null;
}

export interface DemandSettingsInput {
    host?: string;
    port?: number;
    user?: string;
    password?: string;
    folder?: string;
}

export function statusKind(status: string): 'success' | 'running' | 'error' | 'offline' | 'warning' {
    switch (status) {
        case 'success':
        case 'completed':
            return 'success';
        case 'running':
        case 'pending':
        case 'cancelling':
            return 'running';
        case 'paused':
        case 'completed_with_denials':
            return 'warning';
        case 'failed':
            return 'error';
        case 'cancelled':
            return 'offline';
        default:
            return 'warning';
    }
}

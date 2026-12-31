"""Desk RPC server — JSON-RPC 2.0 over Unix Domain Socket.

Fusion-Studio (Swift GUI) communicates with Fusion-Cowork over UDS.
Provides the desk.* namespace methods, mirroring the Studio-side IPCClient.

Protocol:
  - Transport: Unix Domain Socket (/tmp/fusion-cowork.sock)
  - Encoding: JSON-RPC 2.0 (one JSON object per line)
  - Namespaces: desk.health, desk.nodes.*, desk.workflow.*, desk.agent.*, desk.mlx.*
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import socket
import struct
import time
import traceback
from datetime import datetime
from typing import Any, Callable, Dict, Optional

from fusion_cowork.observability.trace import get_trace_id
from fusion_cowork.tenant import (
    DEFAULT_TENANT,
    LOCAL_USER,
    TenantPrincipal,
    reset_current_tenant,
    resolve_tenant_id,
    set_current_tenant,
)

logger = logging.getLogger(__name__)

DEFAULT_SOCK_PATH = "/tmp/fusion-cowork.sock"

_DEFAULT_PRINCIPAL = LOCAL_USER
_AUTH_TOKEN_KEY = "desk.auth_token"
_IDENTITY_FIELDS = frozenset({"operator_id", "user_id", "inviter_id", "author_id", "owner_id", "from_user_id"})

_MAX_B64_BYTES = 50 * 1024 * 1024
_MAX_DECODED_BYTES = 25 * 1024 * 1024
_MAX_SYNC_FILES = 50
# MD-1: UDS per-line cap 1MiB + read timeout 5s, prevents OOM on long lines without \n; batch (array requests) explicitly rejected with -32600
_MAX_RPC_LINE = 1024 * 1024
_RPC_READ_TIMEOUT = 5.0
# HI-13: collab message content cap (16KiB), prevents stored prompt injection + bloated session records
_MAX_COLLAB_CONTENT = 16 * 1024
# Stage 7: collab session leak guard — idle timeout auto-evicts (no heartbeat leave), plus a cap
_COLLAB_IDLE_TIMEOUT = 30 * 60  # 30 minutes without poll/send counts as disconnected
_COLLAB_MAX_SESSIONS = 1000  # per-instance cap, evict oldest idle beyond it
# HI-15: text KB extension whitelist (KB mostly consumes text; binary needs a separate allow_binary path)
_TEXT_EXT_WHITELIST = frozenset(
    {".txt", ".md", ".markdown", ".rst", ".json", ".yaml", ".yml", ".csv", ".html", ".htm", ".log", ".py", ".js", ".ts"}
)


def _secure_filename(name: str) -> str:
    """HI-15: sanitize filename — take basename, strip path traversal (../), reject empty/dots-only.
    Returns a safe basename or empty string (caller rejects empty)."""
    if not isinstance(name, str) or not name.strip():
        return ""
    base = os.path.basename(name.replace("\\", "/"))
    base = base.strip().lstrip(".")
    if not base or base in {".", ".."}:
        return ""
    # Reject residual separators (a / after basename means something abnormal)
    if "/" in base or "\\" in base:
        return ""
    return base[:200]


def _strip_control_chars(text: str) -> str:
    """HI-13: strip C0 control characters (keep \\t \\n \\r), prevents terminal escape / hidden-instruction injection."""
    if not isinstance(text, str):
        return ""
    return "".join(ch for ch in text if ch >= " " or ch in "\t\n\r")


class DeskRPCServer:
    """Desk RPC server — listens on UDS, handles JSON-RPC requests from Studio."""

    def __init__(
        self,
        sock_path: str = DEFAULT_SOCK_PATH,
        event_emitter=None,
        session_store=None,
        permission_manager=None,
        hook_manager=None,
        space_store=None,
        principal_resolver: Optional[Callable] = None,
    ):
        self._sock_path = sock_path
        self._server: Optional[asyncio.AbstractServer] = None
        self._running = False
        self._handlers: Dict[str, Callable] = {}
        self._event_emitter = event_emitter
        self._session_store = session_store
        self._permission_manager = permission_manager
        self._hook_manager = hook_manager
        self._space_store = space_store
        # Stage 1/2: principal_resolver allows external JWT/SSO identity resolution;
        # when None, use the local static identity (local_user / default tenant).
        self._principal_resolver = principal_resolver
        self._orchestrator = None
        # issue #827: lazily-built RunRegistry backing cowork.dispatch / cowork.run.status
        self._dispatch_registry = None
        self._presence_manager = None
        self._collab_hub = None
        self._collab_sessions: Dict[str, Dict[str, Any]] = {}
        self._collab_queues: Dict[str, asyncio.Queue] = {}
        self._auth_token: Optional[str] = None
        # Stage 2: JWT verifier (enabled when env FUSION_JWT_SECRET/FUSION_JWKS_URL is set).
        # _authenticate prefers the resolver; when absent, uses _jwt_verifier (when active).
        self._jwt_verifier = None
        # A-10: shared MLX/KB client instances (legacy code had 11 handlers each new-ing FusionMLXClient() without close,
        # leaking httpx connection pools). Handlers use the shared instance; stop() closes them uniformly.
        self._mlx_client = None
        self._kb_client = None
        self._engine = None  # E-7: reuse singleton engine, avoid per-request construction
        # Stage 6: per-tenant rate limiting (enabled when env FUSION_RATE_LIMIT is set, otherwise unlimited pass-through).
        from ..security.rate_limit import get_default_rate_limiter

        self._rate_limiter = get_default_rate_limiter()
        # Stage 6: MLX/KB upstream circuit breaking lives in the client layer (mlx_client.py, gated by env
        # FUSION_CB_MLX_THRESHOLD), not here — single-layer breaking, do not duplicate (Rule 7).
        self._register_handlers()

    def _get_mlx_client(self):
        """A-10: lazily construct the shared FusionMLXClient (httpx connection pool reuse, stop closes uniformly)."""
        if self._mlx_client is None:
            from ..ai import FusionMLXClient

            self._mlx_client = FusionMLXClient()
            logger.debug("DeskRPC shared FusionMLXClient constructed")
        return self._mlx_client

    def _get_kb_client(self):
        """A-10: lazily construct the shared KBClient."""
        if self._kb_client is None:
            from fusion_cowork.ai.mlx_client import KBClient

            self._kb_client = KBClient()
            logger.debug("DeskRPC shared KBClient constructed")
        return self._kb_client

    def _register_handlers(self) -> None:
        """Register all desk.* JSON-RPC methods."""
        self._handlers = {
            # Health check
            "desk.health": self._handle_health,
            # Node management
            "desk.nodes.list": self._handle_nodes_list,
            "desk.nodes.info": self._handle_nodes_info,
            "desk.nodes.execute": self._handle_nodes_execute,
            "desk.nodes.categories": self._handle_nodes_categories,
            # Workflow
            "desk.workflow.list": self._handle_workflow_list,
            "desk.workflow.create": self._handle_workflow_create,
            "desk.workflow.run": self._handle_workflow_run,
            "desk.workflow.status": self._handle_workflow_status,
            "desk.workflow.cancel": self._handle_workflow_cancel,
            "desk.workflow.compile": self._handle_workflow_compile,
            # Run file-effect rollback (issue #775)
            "desk.run.rollback": self._handle_run_rollback,
            # Templates
            "desk.template.list": self._handle_template_list,
            "desk.template.get": self._handle_template_get,
            "desk.template.run": self._handle_template_run,
            # Agents
            "desk.agent.list": self._handle_agent_list,
            "desk.agent.submit": self._handle_agent_submit,
            "desk.agent.status": self._handle_agent_status,
            "desk.agent.cancel": self._handle_agent_cancel,
            "desk.agent.request_acceptance": self._handle_agent_request_acceptance,
            "desk.agent.accept": self._handle_agent_accept,
            "desk.agent.reopen": self._handle_agent_reopen,
            "desk.task.dashboard": self._handle_task_dashboard,
            "desk.retrospective.list": self._handle_retrospective_list,
            # MLX
            "desk.mlx.status": self._handle_mlx_status,
            "desk.mlx.models": self._handle_mlx_models,
            # System
            "desk.system.info": self._handle_system_info,
            "desk.system.set_scoped_folder": self._handle_set_scoped_folder,
            "desk.system.scoped_folder": self._handle_get_scoped_folder,
            # Event subscription
            "desk.events.subscribe": self._handle_events_subscribe,
            "desk.events.recent": self._handle_events_recent,
            "desk.events.poll": self._handle_events_poll,
            # Sessions
            "desk.session.list": self._handle_session_list,
            "desk.session.get": self._handle_session_get,
            "desk.session.fork": self._handle_session_fork,
            "desk.session.create": self._handle_session_create,
            "desk.session.update": self._handle_session_update,
            "desk.session.delete": self._handle_session_delete,
            # Permissions
            "desk.permission.check": self._handle_permission_check,
            "desk.permission.approve": self._handle_permission_approve,
            "desk.permission.deny": self._handle_permission_deny,
            "desk.permission.list": self._handle_permission_list,
            "desk.permission.reset": self._handle_permission_reset,
            "desk.permission.confirm_guard": self._handle_permission_confirm_guard,
            # Collaboration space
            "desk.space.create": self._handle_space_create,
            "desk.space.list": self._handle_space_list,
            "desk.space.get": self._handle_space_get,
            "desk.space.update": self._handle_space_update,
            "desk.space.archive": self._handle_space_archive,
            "desk.space.delete": self._handle_space_delete,
            "desk.space.member.invite": self._handle_space_member_invite,
            "desk.space.member.join": self._handle_space_member_join,
            "desk.space.member.list": self._handle_space_member_list,
            "desk.space.member.remove": self._handle_space_member_remove,
            "desk.space.member.update_role": self._handle_space_member_update_role,
            # Collaboration space - Presence + cursor
            "desk.space.presence.heartbeat": self._handle_space_presence_heartbeat,
            "desk.space.presence.cursor": self._handle_space_presence_cursor,
            "desk.space.presence.list": self._handle_space_presence_list,
            "desk.space.presence.remove": self._handle_space_presence_remove,
            # Collaboration space - WS duplex (polling bridge, for non-WS hosts)
            "desk.space.collab.join": self._handle_space_collab_join,
            "desk.space.collab.send": self._handle_space_collab_send,
            "desk.space.collab.cursor": self._handle_space_collab_cursor,
            "desk.space.collab.poll": self._handle_space_collab_poll,
            "desk.space.collab.leave": self._handle_space_collab_leave,
            # Collaboration space - Chat
            "desk.space.chat.send": self._handle_space_chat_send,
            "desk.space.chat.list": self._handle_space_chat_list,
            "desk.space.chat.history": self._handle_space_chat_list,
            "desk.space.chat.context": self._handle_space_chat_context,
            # Collaboration space - Knowledge base
            "desk.space.knowledge.bind": self._handle_space_kb_bind,
            "desk.space.knowledge.status": self._handle_space_kb_status,
            "desk.space.knowledge.upload": self._handle_space_kb_upload,
            "desk.space.knowledge.search": self._handle_space_kb_search,
            "desk.space.knowledge.query": self._handle_space_kb_query,
            "desk.space.knowledge.unbind": self._handle_space_kb_unbind,
            # Collaboration space - Agent
            "desk.space.agent.list": self._handle_space_agent_list,
            "desk.space.agent.add": self._handle_space_agent_add,
            "desk.space.agent.remove": self._handle_space_agent_remove,
            "desk.space.agent.call": self._handle_space_agent_call,
            "desk.space.agent.relay": self._handle_space_agent_relay,
            "desk.space.agent.update": self._handle_space_agent_update,
            # Collaboration space - Snapshot
            "desk.space.snapshot.list": self._handle_space_snapshot_list,
            "desk.space.snapshot.create": self._handle_space_snapshot_create,
            "desk.space.snapshot.clone": self._handle_space_snapshot_clone,
            "desk.space.snapshot.restore": self._handle_space_snapshot_restore,
            "desk.space.snapshot.delete": self._handle_space_snapshot_delete,
            # Collaboration space - Streaming chat
            "desk.space.chat.stream": self._handle_space_chat_stream,
            # Collaboration space - Comments
            "desk.space.comment.create": self._handle_space_comment_create,
            "desk.space.comment.list": self._handle_space_comment_list,
            # Collaboration space - Workflow
            "desk.space.workflow.list": self._handle_space_workflow_list,
            "desk.space.workflow.create": self._handle_space_workflow_create,
            "desk.space.workflow.run": self._handle_space_workflow_run,
            # Collaboration space - Discovery
            "desk.space.discovery.scan": self._handle_space_discovery_scan,
            # Collaboration space - Desktop sharing
            "desk.space.desktop.share": self._handle_space_desktop_share,
            "desk.space.desktop.control": self._handle_space_desktop_control,
            # Session snapshots
            "desk.session.snapshot_list": self._handle_session_snapshot_list,
            "desk.session.snapshot_create": self._handle_session_snapshot_create,
            "desk.session.snapshot_restore": self._handle_session_snapshot_restore,
            "desk.session.snapshot_fork": self._handle_session_snapshot_fork,
            "desk.session.snapshot_delete": self._handle_session_snapshot_delete,
            # Cross-product integration — fusion-projects
            "desk.project.syncKnowledge": self._handle_project_sync_knowledge,
            "desk.project.importSnapshot": self._handle_project_import_snapshot,
            "desk.project.exportToProject": self._handle_project_export_to_project,
            # Cross-product integration — fusion-projects relay (ST→project-svc→cowork)
            "cowork.trigger": self._handle_cowork_trigger,
            "cowork.status": self._handle_cowork_status,
            # issue #827: generic dispatch surface for console/site consumers
            "cowork.workflows.list": self._handle_cowork_workflows_list,
            "cowork.dispatch": self._handle_cowork_dispatch,
            "cowork.run.status": self._handle_cowork_run_status,
            # Collaboration space - Artifact permissions
            "desk.space.artifact.create": self._handle_space_artifact_create,
            "desk.space.artifact.get": self._handle_space_artifact_get,
            "desk.space.artifact.update": self._handle_space_artifact_update,
            "desk.space.artifact.share": self._handle_space_artifact_share,
            "desk.space.artifact.transfer": self._handle_space_artifact_transfer,
            "desk.space.artifact.list": self._handle_space_artifact_list,
            "desk.space.artifact.delete": self._handle_space_artifact_delete,
            # Sidebar modules
            "desk.module.register": self._handle_module_register,
            "desk.module.list": self._handle_module_list,
            "desk.module.enable": self._handle_module_enable,
            "desk.module.disable": self._handle_module_disable,
            # Notification push
            "desk.notification.push": self._handle_notification_push,
            "desk.notification.list": self._handle_notification_list,
            "desk.notification.markRead": self._handle_notification_mark_read,
            # Notification push — compatible with the Studio space.notification namespace
            "desk.space.notification.list": self._handle_notification_list,
            "desk.space.notification.mark_read": self._handle_notification_mark_read,
        }
        logger.info(f"Desk RPC registered {len(self._handlers)} methods")

    async def start(self) -> None:
        """Start the RPC server."""
        from ..config_center import ConfigCenter
        from ..nodes import import_all_nodes

        import_all_nodes()

        if self._space_store is not None:
            try:
                await self._space_store.initialize()
            except Exception as e:
                logger.warning(f"SpaceStore initialization failed (desk.space.* unavailable): {e}")
        self._auth_token = ConfigCenter.get_instance().get(_AUTH_TOKEN_KEY) or None
        if self._auth_token:
            logger.info("Desk RPC auth enabled: desk.auth_token handshake verification")
        # Stage 2: JWT verifier (enabled via env FUSION_JWT_SECRET/FUSION_JWKS_URL, _authenticate prefers it)
        try:
            from fusion_cowork.auth import get_default_verifier

            self._jwt_verifier = get_default_verifier()
            if self._jwt_verifier.active:
                logger.info("Desk RPC JWT auth enabled (env FUSION_JWT_SECRET/FUSION_JWKS_URL)")
        except Exception as e:
            logger.warning(f"JWT verifier construction failed (JWT auth degraded): {e}")
            self._jwt_verifier = None
        if os.environ.get("FUSION_REQUIRE_JWT", "") == "1":
            logger.info("Desk RPC production mode: FUSION_REQUIRE_JWT=1 (force JWT, silent downgrade disabled)")
        if os.path.exists(self._sock_path):
            if not self._is_owned_socket(self._sock_path):
                logger.error(
                    f"UDS {self._sock_path} exists but is not owned by the current user, refusing to overwrite (possibly maliciously occupied)"
                )
                # i18n: user-facing
                raise RuntimeError(f"UDS {self._sock_path} is occupied by a different user")
            os.unlink(self._sock_path)

        self._running = True
        canonical = os.environ.get("FUSION_COWORK_MAX_CONNECTIONS", "").strip()
        legacy = os.environ.get("FUSION_DESK_MAX_CONNECTIONS", "").strip()
        if canonical:
            max_conn = int(canonical)
        elif legacy:
            logger.warning("FUSION_DESK_MAX_CONNECTIONS is deprecated; use FUSION_COWORK_MAX_CONNECTIONS")
            max_conn = int(legacy)
        else:
            max_conn = 100
        self._server = await asyncio.start_unix_server(
            self._handle_client,
            path=self._sock_path,
            backlog=max_conn,
            limit=_MAX_RPC_LINE + 1024,
        )
        try:
            os.chmod(self._sock_path, 0o600)
        except OSError as e:
            logger.warning(f"UDS permission set to 0o600 failed (owner-only connections): {e}")
        logger.info(f"Desk RPC server started: {self._sock_path} (perms 0o600, owner-only)")

    @staticmethod
    def _is_owned_socket(path: str) -> bool:
        """Verify the UDS file is owned by the current user, preventing eavesdropping after malicious occupation (darwin has no SO_PEERCRED)."""
        try:
            st = os.stat(path)
            return st.st_uid == os.getuid()
        except OSError:
            return True

    async def stop(self) -> None:
        """Stop the RPC server."""
        self._running = False
        if self._server:
            self._server.close()
            await self._server.wait_closed()
        if self._space_store is not None:
            try:
                await self._space_store.close()
            except Exception as e:
                logger.debug(f"SpaceStore close failed: {e}")
        # A-10: close shared MLX/KB clients (legacy handlers new-ed without close, leaking connection pools)
        if self._mlx_client is not None:
            try:
                await self._mlx_client.close()
            except Exception as e:
                logger.debug(f"FusionMLXClient close failed: {e}")
            self._mlx_client = None
        if self._kb_client is not None:
            try:
                await self._kb_client.close()
            except Exception as e:
                logger.debug(f"KBClient close failed: {e}")
            self._kb_client = None
        if os.path.exists(self._sock_path):
            os.unlink(self._sock_path)
        logger.info("Desk RPC server stopped")

    @staticmethod
    def _owner_local_peer(writer: asyncio.StreamWriter) -> bool:
        peer = writer.get_extra_info("socket")
        if peer is None or peer.family != socket.AF_UNIX:
            return False
        try:
            if hasattr(socket, "SO_PEERCRED"):
                _, uid, _ = struct.unpack("=iII", peer.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, 12))
            elif hasattr(socket, "LOCAL_PEERCRED"):
                # Darwin LOCAL_PEERCRED at SOL_LOCAL (0) returns xucred, version then UID.
                version, uid = struct.unpack_from("=II", peer.getsockopt(0, socket.LOCAL_PEERCRED, 128))
                if version != 0:
                    return False
            else:
                return False
        except (OSError, struct.error) as exc:
            logger.warning("Desk RPC peer identity unavailable: %s", type(exc).__name__)
            return False
        return uid == os.geteuid()

    async def _handle_client(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        """Handle a single client connection."""
        from ..nodes.ecosystem.team_node import local_studio_access

        addr = writer.get_extra_info("peername")
        local_owner = self._owner_local_peer(writer)
        logger.info(f"Desk RPC client connected: {addr}")

        try:
            while self._running:
                # MD-1: bounded read — readuntil(\n) capped at _MAX_RPC_LINE, overlong rejected with -32700, disconnected after 5s
                try:
                    raw = await asyncio.wait_for(reader.readuntil(b"\n"), timeout=_RPC_READ_TIMEOUT)
                except asyncio.IncompleteReadError:
                    break
                except asyncio.LimitOverrunError:
                    logger.warning("Desk RPC line exceeds %d byte cap, rejecting and disconnecting", _MAX_RPC_LINE)
                    await self._write_response(
                        writer,
                        {"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": "Request too large"}},
                    )
                    break
                except TimeoutError:
                    logger.warning("Desk RPC read timeout %ss, disconnecting", _RPC_READ_TIMEOUT)
                    break
                if not raw:
                    break
                line = raw.strip()
                if not line:
                    continue

                try:
                    request = json.loads(line)
                except json.JSONDecodeError as e:
                    logger.warning(f"Invalid JSON: {e}")
                    await self._write_response(
                        writer,
                        {
                            "jsonrpc": "2.0",
                            "id": None,
                            "error": {"code": -32700, "message": "Parse error"},
                        },
                    )
                    continue

                # MD-1: JSON-RPC batch (array) explicitly rejected with -32600, not dispatched as dict
                if isinstance(request, list):
                    logger.warning("Desk RPC rejected batch request (array, %d elements)", len(request))
                    await self._write_response(
                        writer,
                        {
                            "jsonrpc": "2.0",
                            "id": None,
                            "error": {"code": -32600, "message": "Batch requests not supported"},
                        },
                    )
                    continue

                with local_studio_access(local_owner):
                    response = await self._dispatch(request)
                # MD-1: notifications (no id) get no response — JSON-RPC 2.0 spec
                if response.get("id") is None and "id" not in request:
                    continue
                await self._write_response(writer, response)
        except Exception as e:
            logger.error(f"Client handling error: {e}")
        finally:
            writer.close()
            await writer.wait_closed()
            logger.info(f"Desk RPC client disconnected: {addr}")

    async def _dispatch(self, request: Dict[str, Any]) -> Dict[str, Any]:
        """Dispatch a JSON-RPC request."""
        method = request.get("method", "")
        req_id = request.get("id")
        params = request.get("params", {})

        handler = self._handlers.get(method)
        if not handler:
            return {
                "jsonrpc": "2.0",
                "id": req_id,
                "error": {"code": -32601, "message": f"Method not found: {method}"},
            }

        authed = self._authenticate(params)
        if isinstance(authed, dict) and "__auth_error__" in authed:
            err = authed["__auth_error__"]
            return {"jsonrpc": "2.0", "id": req_id, "error": err}

        # Stage 1: inject tenant_id into the contextvar, downstream store.resolve_tenant_id(None) picks it up automatically.
        tid = authed.get("__tenant_id__") or DEFAULT_TENANT
        t_tok = set_current_tenant(tid)
        try:
            # Stage 6: per-tenant rate limiting — over-limit returns -32002 (rate limit exceeded).
            if not self._rate_limiter.allow(tid):
                logger.warning(f"Desk RPC rate limit hit method={method} tenant={tid}")
                return {
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "error": {"code": -32002, "message": "rate limit exceeded"},
                }

            space_err = await self._check_space_access(method, authed)
            if space_err is not None:
                if req_id is not None:
                    return {"jsonrpc": "2.0", "id": req_id, "result": space_err}
                return {"jsonrpc": "2.0", "result": space_err}

            try:
                result = await handler(authed)
                if req_id is not None:
                    return {"jsonrpc": "2.0", "id": req_id, "result": result}
                return {"jsonrpc": "2.0", "result": result}
            except Exception as e:
                # HI-5: externally only trace_id + generic message, no internal stack/absolute paths/SQL errors;
                # server logs trace_id ↔ (method, params summary, full traceback) in detail for triage
                trace_id = get_trace_id()
                param_keys = list(authed.keys()) if isinstance(authed, dict) else []
                logger.error(
                    "Desk RPC handling exception trace_id=%s method=%s param_keys=%s err=%s\n%s",
                    trace_id,
                    method,
                    param_keys,
                    e,
                    traceback.format_exc(),
                )
                return {
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "error": {
                        "code": -32603,
                        "message": "Internal error",
                        "data": {"trace_id": trace_id},
                    },
                }
        finally:
            reset_current_tenant(t_tok)

    def _authenticate(self, params: Dict[str, Any]) -> Dict[str, Any]:
        """Authenticate the caller, returning params with trusted identity (CR-5 anti-IDOR).

        Priority (Stage 2 + issue #88):
        0. fusion-identity: FUSION_IDENTITY_ENABLED=1 → IdentityClient.verify(token),
           tid taken from the verify response, uid from params x-user-id (sanitized) (identity does not return uid).
           revoked/unreachable/inactive → fail-closed reject (no silent downgrade in production).
        1. JWT: env FUSION_JWT_SECRET/FUSION_JWKS_URL set → verify params._auth_token Bearer JWT,
           extract tenant_id/user_id claims. Production (FUSION_REQUIRE_JWT=1) forces this path, no JWT → reject.
        2. principal_resolver: externally injected (e.g. OIDC header parsing), returns TenantPrincipal.
        3. Static token: desk.auth_token set → equality check (kept for local/desktop), passes through default identity.
        4. Local no-auth: none of the above → local_user / default tenant (single-user back-compat).

        Identity fields (operator_id/user_id/inviter_id/author_id/owner_id/from_user_id) are not trusted from params,
        always replaced by the connection-level principal. Injects __tenant_id__, downstream stores isolate on it.
        """
        sanitized = {k: v for k, v in params.items() if k not in _IDENTITY_FIELDS and k != "_auth_token"}
        principal_id = _DEFAULT_PRINCIPAL
        tenant_id = DEFAULT_TENANT
        token = params.get("_auth_token", "")
        if not isinstance(token, str):
            token = ""
        resolved_principal: Optional[TenantPrincipal] = None

        # 0. fusion-identity (issue #88) — the sole issuer, prioritized and fail-closed
        try:
            from fusion_cowork.auth.identity import is_identity_enabled

            if is_identity_enabled():
                from fusion_cowork.auth.identity import get_identity_client

                client = get_identity_client()
                if client is not None:
                    result = client.verify(token)
                    if result is not None:
                        uid = str(
                            params.get("x-user-id") or params.get("X-User-Id") or params.get("_user_id") or LOCAL_USER
                        )
                        resolved_principal = TenantPrincipal(tenant_id=result.tid, user_id=uid)
                    else:
                        logger.warning("Desk RPC auth failed: identity verify not passed (fail-closed)")
                        # i18n: user-facing
                        return {"__auth_error__": {"code": -32001, "message": "认证失败: token 无效或已吊销"}}
        except Exception as e:
            logger.warning(f"Desk RPC identity verify exception: {e}")
            # i18n: user-facing
            return {"__auth_error__": {"code": -32001, "message": "认证失败: identity 不可用"}}

        # 1. JWT (active when env set)
        if resolved_principal is None and self._jwt_verifier is not None and self._jwt_verifier.active:
            jwt_principal = self._jwt_verifier.verify_token(token)
            if jwt_principal is not None:
                resolved_principal = jwt_principal
            elif self._require_jwt_mode():
                logger.warning("Desk RPC auth failed: production-mode JWT verification not passed")
                # i18n: user-facing
                return {"__auth_error__": {"code": -32001, "message": "认证失败: JWT 无效或过期"}}

        # 2. principal_resolver (externally injected, overrides JWT)
        if resolved_principal is None and self._principal_resolver is not None:
            try:
                resolved = self._principal_resolver(params)
                if isinstance(resolved, TenantPrincipal):
                    resolved_principal = resolved
                elif isinstance(resolved, str):
                    resolved_principal = TenantPrincipal(user_id=resolved or _DEFAULT_PRINCIPAL)
            except Exception as e:
                logger.warning("principal_resolver failed, falling back to local identity: %s", e)

        # 3. Static token fallback (local/desktop)
        if resolved_principal is None and self._auth_token:
            from fusion_cowork.auth import verify_static_token

            static_principal = verify_static_token(token, self._auth_token)
            if static_principal is None:
                logger.warning("Desk RPC auth failed: static token mismatch")
                # i18n: user-facing
                return {"__auth_error__": {"code": -32001, "message": "认证失败: token 无效"}}
            resolved_principal = static_principal

        # 4. Production mode + no authentication passed → reject (prevents silent downgrade to local_user)
        if resolved_principal is None and self._require_jwt_mode():
            logger.warning("Desk RPC auth failed: production mode without JWT/static token")
            # i18n: user-facing
            return {"__auth_error__": {"code": -32001, "message": "认证失败: 需有效凭证"}}

        if resolved_principal is not None:
            principal_id = resolved_principal.user_id or _DEFAULT_PRINCIPAL
            tenant_id = resolved_principal.tenant_id or DEFAULT_TENANT

        sanitized["__principal__"] = principal_id
        sanitized["__tenant_id__"] = tenant_id
        sanitized["operator_id"] = principal_id
        sanitized["user_id"] = principal_id
        sanitized["inviter_id"] = principal_id
        sanitized["author_id"] = principal_id
        return sanitized

    @staticmethod
    def _require_jwt_mode() -> bool:
        """Production mode: env FUSION_REQUIRE_JWT=1 → force JWT, no silent downgrade."""
        return os.environ.get("FUSION_REQUIRE_JWT", "") == "1"

    async def _require_space_access(
        self, space_id: str, principal: str, action: str, tenant_id: Optional[str] = None
    ) -> Optional[Dict[str, Any]]:
        """Verify the principal's access to a space (CR-5 IDOR guard). Returns an error_dict or None."""
        if not self._space_store or not space_id:
            return None
        tid = resolve_tenant_id(tenant_id)
        space = await self._space_store.get_space(space_id, tenant_id=tid)
        if not space:
            # i18n: user-facing
            return {"error": f"空间不存在: {space_id}"}
        if principal == space.owner_id:
            return None
        from ..space.permission import SpacePermission

        perm = SpacePermission(self._space_store)
        member = await self._space_store.get_member(space_id, principal, tenant_id=tid)
        if member is None:
            logger.warning(f"IDOR denied: principal={principal} not a member of space {space_id} tenant={tid}")
            # i18n: user-facing
            return {"error": f"无权访问空间 {space_id}"}
        if action and not await perm.check(space_id, principal, action):
            # i18n: user-facing
            return {"error": f"权限不足: 缺 {action}"}
        return None

    _SPACE_ACCESS_ACTIONS: Dict[str, str] = {
        "desk.space.get": "",
        "desk.space.update": "manage_space",
        "desk.space.archive": "manage_space",
        "desk.space.delete": "manage_space",
        "desk.space.member.invite": "manage_members",
        "desk.space.member.list": "",
        "desk.space.member.remove": "manage_members",
        "desk.space.member.update_role": "manage_members",
        "desk.space.presence.heartbeat": "",
        "desk.space.presence.cursor": "",
        "desk.space.presence.list": "",
        "desk.space.presence.remove": "",
        "desk.space.collab.join": "",
        "desk.space.collab.send": "send_message",
        "desk.space.collab.cursor": "",
        "desk.space.collab.poll": "",
        "desk.space.collab.leave": "",
        "desk.space.chat.send": "send_message",
        "desk.space.chat.list": "",
        "desk.space.chat.history": "",
        "desk.space.chat.context": "",
        "desk.space.chat.stream": "send_message",
        "desk.space.knowledge.bind": "manage_kb",
        "desk.space.knowledge.status": "",
        "desk.space.knowledge.upload": "upload_document",
        "desk.space.knowledge.search": "",
        "desk.space.knowledge.query": "",
        "desk.space.knowledge.unbind": "manage_kb",
        "desk.space.agent.list": "",
        "desk.space.agent.add": "manage_agents",
        "desk.space.agent.remove": "manage_agents",
        "desk.space.agent.call": "call_agent",
        "desk.space.agent.relay": "call_agent",
        "desk.space.agent.update": "manage_agents",
        "desk.space.snapshot.list": "",
        "desk.space.snapshot.create": "manage_snapshots",
        "desk.space.snapshot.clone": "manage_snapshots",
        "desk.space.snapshot.restore": "manage_snapshots",
        "desk.space.snapshot.delete": "manage_snapshots",
        "desk.space.comment.create": "send_message",
        "desk.space.comment.list": "",
        "desk.space.workflow.list": "",
        "desk.space.workflow.create": "run_workflow",
        "desk.space.workflow.run": "run_workflow",
        "desk.space.discovery.scan": "",
        "desk.space.desktop.share": "",
        "desk.space.desktop.control": "",
        "desk.space.artifact.create": "upload_file",
        "desk.space.artifact.get": "view_artifact",
        "desk.space.artifact.update": "edit_artifact",
        "desk.space.artifact.share": "share_artifact",
        "desk.space.artifact.transfer": "transfer_artifact",
        "desk.space.artifact.list": "view_artifact",
        "desk.space.artifact.delete": "delete_data",
        "desk.space.notification.list": "",
        "desk.space.notification.mark_read": "",
        "desk.project.syncKnowledge": "upload_document",
        "desk.project.importSnapshot": "send_message",
        "desk.project.exportToProject": "",
    }

    async def _check_space_access(self, method: str, params: Dict[str, Any]) -> Optional[Dict[str, Any]]:
        """Dispatch-layer IDOR guard: desk.space.* + desk.project.* verified via method→action mapping.

        desk.space.member.join (invite_code self-join) / desk.space.create / desk.space.list are not checked.
        """
        action = self._SPACE_ACCESS_ACTIONS.get(method)
        if action is None:
            return None
        space_id = params.get("space_id", "")
        if not space_id:
            return None
        principal = params.get("__principal__", _DEFAULT_PRINCIPAL)
        tenant_id = params.get("__tenant_id__")
        return await self._require_space_access(space_id, principal, action, tenant_id=tenant_id)

    def _internal_error(self, e: Exception, method: str = "") -> Dict[str, Any]:
        """HI-5: handler business exceptions uniformly return a generic message + trace_id externally, no str(e) internal details
        (absolute paths/SQL column names/httpx URLs); server logs trace_id↔(method, err, traceback) in detail."""
        trace_id = get_trace_id()
        logger.error(
            "Desk RPC handler exception trace_id=%s method=%s err=%s\n%s",
            trace_id,
            method,
            e,
            traceback.format_exc(),
        )
        # i18n: user-facing
        return {"error": "内部错误, 请联系管理员并提供 trace_id", "trace_id": trace_id}

    async def _write_response(self, writer: asyncio.StreamWriter, response: Dict[str, Any]) -> None:
        """Write a JSON-RPC response — degrades to an error frame on serialization failure, avoiding silent disconnect (0 bytes)."""
        try:
            data = json.dumps(response, ensure_ascii=False) + "\n"
        except (TypeError, ValueError) as e:
            # HI-5: on serialization failure log top-level key names only, not response!r (contains node data/file contents/shell output)
            resp_keys = list(response.keys()) if isinstance(response, dict) else type(response).__name__
            logger.error(
                "Desk RPC response serialization failed, degrading to error frame: %s | resp_keys=%s", e, resp_keys
            )
            req_id = response.get("id") if isinstance(response, dict) else None
            fallback = {
                "jsonrpc": "2.0",
                "id": req_id,
                "error": {"code": -32603, "message": "Response serialization failed"},
            }
            data = json.dumps(fallback, ensure_ascii=False) + "\n"
        writer.write(data.encode("utf-8"))
        await writer.drain()

    # ── Method implementations ──

    async def _handle_health(self, params: Dict[str, Any]) -> Dict[str, Any]:
        from .. import __version__
        from ..observability.health import run_health

        result = await run_health(self._space_store)
        result["service"] = "fusion-cowork"
        result["version"] = __version__
        return result

    async def _handle_nodes_list(self, params: Dict[str, Any]) -> Dict[str, Any]:
        from ..engine.node import NodeRegistry

        category = params.get("category")
        cat_filter = None
        if category:
            from ..engine.node import NodeCategory

            cat_filter = NodeCategory(category) if category in {c.value for c in NodeCategory} else None
        nodes = NodeRegistry.list(category=cat_filter)
        return {"nodes": nodes, "count": len(nodes)}

    async def _handle_nodes_info(self, params: Dict[str, Any]) -> Dict[str, Any]:
        from ..engine.node import NodeRegistry

        name = params.get("name", "")
        cls = NodeRegistry._registry.get(name)
        if not cls:
            # i18n: user-facing
            return {"error": f"节点未注册: {name}"}
        doc = getattr(cls, "__doc__", "") or ""
        cat = getattr(cls, "category", None)
        cat_value = cat.value if hasattr(cat, "value") else (cat or "unknown")
        return {
            "name": name,
            "category": cat_value,
            "description": doc.strip(),
            "params_schema": getattr(cls, "params_schema", {}),
        }

    async def _handle_nodes_execute(self, params: Dict[str, Any]) -> Dict[str, Any]:
        from ..engine.node import NodeConfig, NodeRegistry

        name = params.get("name", "")
        node_params = params.get("params", {})
        if self._permission_manager:
            allowed = await self._permission_manager.check(name, "execute", node_params)
            if not allowed:
                logger.warning(f"Node execution denied by permission: {name}")
                # i18n: user-facing
                return {"error": f"权限拒绝: {name}"}
        node = NodeRegistry.create(name, config=NodeConfig(params=node_params))
        if not node:
            # i18n: user-facing
            return {"error": f"节点创建失败: {name}"}
        result = await node.execute(node_params)
        return {
            "status": result.status.value,
            "data": result.data,
            "summary": result.summary,
            "error": result.error,
        }

    async def _handle_nodes_categories(self, params: Dict[str, Any]) -> Dict[str, Any]:
        from ..engine.node import NodeRegistry

        categories: Dict[str, int] = {}
        for name, cls in NodeRegistry._registry.items():
            cat = getattr(cls, "category", None)
            cat_value = cat.value if hasattr(cat, "value") else (cat or "unknown")
            categories[cat_value] = categories.get(cat_value, 0) + 1
        return {"categories": categories, "count": len(categories)}

    async def _handle_workflow_list(self, params: Dict[str, Any]) -> Dict[str, Any]:
        from ..templates import TemplateManager

        mgr = TemplateManager()
        templates = mgr.list_templates()
        return {"templates": templates, "count": len(templates)}

    async def _handle_workflow_create(self, params: Dict[str, Any]) -> Dict[str, Any]:
        from ..ai import NLWorkflowGenerator

        prompt = params.get("prompt", "")
        if not prompt:
            # i18n: user-facing
            return {"error": "prompt 不能为空"}
        gen = NLWorkflowGenerator(self._get_mlx_client())
        workflow = await gen.generate(prompt)
        # generate() returns a dict (workflow_def), not a Workflow object, no to_dict needed (#85)
        return {"workflow": workflow if workflow else None}

    async def _handle_workflow_run(self, params: Dict[str, Any]) -> Dict[str, Any]:
        from ..engine import Workflow

        template_id = params.get("template_id", "")
        workflow_def = params.get("workflow", {})
        if not workflow_def and template_id:
            from ..templates import TemplateManager

            tmpl = TemplateManager().get_template(template_id)
            if tmpl:
                workflow_def = tmpl
            else:
                # i18n: user-facing
                return {"error": f"模板不存在: {template_id}"}
        if not workflow_def:
            # i18n: user-facing
            return {"error": "workflow 或 template_id 必填"}
        wf = Workflow.from_dict(workflow_def)
        engine = self._get_engine()
        # issue #157: run-level memory integration — recall injected at start / written back at end (params.memory default on, zero impact when bridge fails)
        memory_enabled = params.get("memory", True)
        if not isinstance(memory_enabled, bool):
            # i18n: user-facing
            return {"error": "memory 须为 boolean"}
        bridge = None
        initial_input: Optional[Dict[str, Any]] = None
        if memory_enabled:
            from ..memory_bridge import MemoryBridge

            bridge = MemoryBridge.from_env()
        if bridge is not None:
            query = f"{wf.name} {getattr(wf, 'description', '') or ''}".strip()
            ctx = await bridge.retrieve_context(query)
            if ctx:
                initial_input = {"memory_context": ctx}
        result = await engine.execute(wf, initial_input=initial_input)
        out = {
            "id": result.id,
            "status": result.status.value if hasattr(result.status, "value") else str(result.status),
            "summary": result.result_summary,
            "steps": [s.to_dict() if hasattr(s, "to_dict") else str(s) for s in result.steps],
            "error": result.error,
        }
        # issue #157: successful run writes back at end
        if bridge is not None and out["status"] == "success":
            from ..memory_bridge import MemoryBridge

            interaction = MemoryBridge.build_interaction(
                session_id=result.id,
                workflow_id="",
                workflow_name=wf.name,
                description=getattr(wf, "description", "") or "",
                steps=result.steps,
                result_summary=result.result_summary or "",
                execution_id=result.id,
            )
            ids = await bridge.write_back(interaction)
            out["memory_writeback"] = "ok" if ids is not None else "failed"
            if ids is not None:
                out["memory_ids"] = ids
        return out

    async def _handle_workflow_compile(self, params: Dict[str, Any]) -> Dict[str, Any]:
        # issue #623: flywheel compile over DeskRPC — same shared surface as
        # POST /api/trajectory/compile (trajectory.compile.compile_trajectory).
        # session_id (+run_id) reads the kernel trajectory JSONL, or an inline
        # snapshot; one LLM condition-extraction call returns an executable
        # Workflow dict (skip_if landed in node configs).
        from ..engine.node import NodeRegistry
        from ..trajectory.compile import CompileError, compile_trajectory

        def create_node(name: str):
            node = NodeRegistry.create(name)
            if node is None:
                raise CompileError("unknown_node", f"轨迹引用了未注册节点: {name}")
            return node

        try:
            return await compile_trajectory(params, self._get_mlx_client(), create_node)
        except CompileError as e:
            logger.warning("desk.workflow.compile rejected: code=%s msg=%s", e.code, e.message)
            return {"error": e.message, "code": e.code}

    async def _handle_workflow_status(self, params: Dict[str, Any]) -> Dict[str, Any]:
        return {"status": "idle", "running_workflows": 0}

    async def _handle_workflow_cancel(self, params: Dict[str, Any]) -> Dict[str, Any]:

        execution_id = params.get("execution_id", "")
        if not execution_id:
            # i18n: user-facing
            return {"error": "execution_id 不能为空"}
        engine = self._get_engine()
        engine.cancel(execution_id)
        return {"status": "cancelled", "execution_id": execution_id}

    async def _handle_template_list(self, params: Dict[str, Any]) -> Dict[str, Any]:
        from ..templates import TemplateManager

        mgr = TemplateManager()
        category = params.get("category", "")
        templates = mgr.list_templates()
        if category:
            templates = [t for t in templates if t.get("category") == category]
        return {"templates": templates, "count": len(templates)}

    async def _handle_template_get(self, params: Dict[str, Any]) -> Dict[str, Any]:
        from ..templates import TemplateManager

        template_id = params.get("template_id", "") or params.get("id", "")
        mgr = TemplateManager()
        template = mgr.get_template(template_id)
        if not template:
            # i18n: user-facing
            return {"error": f"模板不存在: {template_id}"}
        return template

    async def _handle_template_run(self, params: Dict[str, Any]) -> Dict[str, Any]:
        from ..engine import Workflow
        from ..templates import TemplateManager

        template_id = params.get("template_id", "")
        _variables = params.get("variables", {})
        mgr = TemplateManager()
        template = mgr.get_template(template_id)
        if not template:
            # i18n: user-facing
            return {"error": f"模板不存在: {template_id}"}
        wf_data = template.get("workflow", template)
        wf = Workflow.from_dict(wf_data)
        engine = self._get_engine()
        result = await engine.execute(wf)
        return {
            "status": result.status.value,
            "data": result.data,
            "summary": result.summary,
        }

    def _get_orchestrator(self):
        from ..orchestrator import AgentOrchestrator

        if self._orchestrator is None:
            # HI-9: inject the parent engine runtime, sub-workflow executors bound by the same permission/Hook constraints
            self._orchestrator = AgentOrchestrator(
                permission_manager=self._permission_manager,
                hook_manager=self._hook_manager,
                session_store=self._session_store,
            )
            self._orchestrator.register_default_agents()
            logger.info("DeskRPC shared AgentOrchestrator built and default agents registered")
        return self._orchestrator

    def _get_engine(self):
        # E-7: legacy code built a new WorkflowEngine per request → repeated construction overhead. Cache a singleton (its dependencies are all shared-level).
        if self._engine is not None:
            return self._engine
        from ..engine import WorkflowEngine

        self._engine = WorkflowEngine(
            permission_manager=self._permission_manager,
            hook_manager=self._hook_manager,
            session_store=self._session_store,
            event_emitter=self._event_emitter,
        )
        logger.debug("DeskRPC reusing singleton WorkflowEngine")
        return self._engine

    async def _handle_agent_list(self, params: Dict[str, Any]) -> Dict[str, Any]:
        orch = self._get_orchestrator()
        agents = [{"id": a.agent_id, "name": a.name, "role": a.role.value} for a in orch._agents.values()]
        return {"agents": agents, "count": len(agents)}

    async def _handle_agent_submit(self, params: Dict[str, Any]) -> Dict[str, Any]:
        task = params.get("task", "")
        if not task:
            # i18n: user-facing
            return {"error": "task 不能为空"}
        orch = self._get_orchestrator()
        task_id = await orch.submit_task(task)
        return {"task_id": task_id}

    async def _handle_agent_status(self, params: Dict[str, Any]) -> Dict[str, Any]:
        orch = self._get_orchestrator()
        task_id = params.get("task_id", "")
        t = orch.get_task(task_id)
        if t:
            return {
                "task_id": task_id,
                "status": t.status,
                "result": t.output_data,
                "error": t.error,
            }
        return {"status": "idle"}

    async def _handle_agent_cancel(self, params: Dict[str, Any]) -> Dict[str, Any]:
        task_id = params.get("task_id", "")
        if not task_id:
            # i18n: user-facing
            return {"error": "task_id 不能为空"}
        orch = self._get_orchestrator()
        ok = orch.cancel_task(task_id)
        return {"status": "cancelled" if ok else "noop", "task_id": task_id}

    async def _handle_agent_request_acceptance(self, params: Dict[str, Any]) -> Dict[str, Any]:
        task_id = params.get("task_id", "")
        if not task_id:
            # i18n: user-facing
            return {"error": "task_id 不能为空"}
        orch = self._get_orchestrator()
        return orch.request_acceptance(task_id, acceptor=params.get("acceptor", ""))

    async def _handle_agent_accept(self, params: Dict[str, Any]) -> Dict[str, Any]:
        task_id = params.get("task_id", "")
        verdict = params.get("verdict", "")
        if not task_id or not verdict:
            # i18n: user-facing
            return {"error": "task_id 与 verdict 不能为空"}
        orch = self._get_orchestrator()
        result = orch.accept_task(
            task_id,
            verdict=verdict,
            comment=params.get("comment", ""),
            acceptor=params.get("acceptor", ""),
        )
        # rejected -> auto re-run through its executor (rework loop)
        if result.get("acceptance_status") == "rejected" and params.get("rerun", True):
            result["rerun"] = orch.reopen_task(task_id)
        return result

    async def _handle_agent_reopen(self, params: Dict[str, Any]) -> Dict[str, Any]:
        task_id = params.get("task_id", "")
        if not task_id:
            # i18n: user-facing
            return {"error": "task_id 不能为空"}
        orch = self._get_orchestrator()
        ok = orch.reopen_task(task_id)
        return {"task_id": task_id, "rerun": ok}

    async def _handle_task_dashboard(self, params: Dict[str, Any]) -> Dict[str, Any]:
        """P0-5 (audit 0912): single aggregated view for a minimal task
        dashboard GUI — running/completed/failed tasks, plan statuses, agent
        busy/idle states and pending guard approvals in one payload, so the
        UI needs only one RPC round-trip (previously there was no
        collaboration view at all; the only 'AI: connected' status line was
        disconnected from task reality)."""
        orch = self._get_orchestrator()

        tasks = []
        # Running tasks first, then the bounded terminal archive — the
        # acceptance GUI needs finished tasks visible or accept/reject has
        # no target (audit E2E: archive-only tasks were invisible).
        for t in list(orch._tasks.values()) + list(orch._task_archive.values()):
            tasks.append(
                {
                    "task_id": t.task_id,
                    "agent_id": t.agent_id,
                    "parent_task": t.parent_task,
                    "description": t.description[:200],
                    "status": t.status,
                    "acceptance_status": t.acceptance_status,
                    "acceptance_criteria": t.acceptance_criteria[:200],
                    "acceptor": t.acceptor,
                    "retry_count": t.retry_count,
                    "error": t.error[:300] if t.error else "",
                    "elapsed": round(t.completed_at - t.started_at, 3) if t.completed_at and t.started_at else None,
                }
            )

        # Plan-path subtasks never enter orch._tasks (they live on the plan
        # object only) — merge them in or the dashboard/presence view is
        # blind to every orchestrated plan run (live drill 0913 evidence).
        seen_task_ids = {t["task_id"] for t in tasks}
        for p in orch._plans.values():
            for t in p.tasks:
                if t.task_id in seen_task_ids:
                    continue
                seen_task_ids.add(t.task_id)
                tasks.append(
                    {
                        "task_id": t.task_id,
                        "agent_id": t.agent_id,
                        "parent_task": t.parent_task,
                        "description": t.description[:200],
                        "status": t.status,
                        "acceptance_status": t.acceptance_status,
                        "acceptance_criteria": t.acceptance_criteria[:200],
                        "acceptor": t.acceptor,
                        "retry_count": t.retry_count,
                        "error": t.error[:300] if t.error else "",
                        "elapsed": round(t.completed_at - t.started_at, 3) if t.completed_at and t.started_at else None,
                    }
                )

        plans = []
        for p in orch._plans.values():
            plans.append(
                {
                    "plan_id": p.plan_id,
                    "workflow_name": p.workflow_name,
                    "status": p.status,
                    "total_tasks": len(p.tasks),
                    "completed": sum(1 for x in p.tasks if x.status == "completed"),
                    "failed": sum(1 for x in p.tasks if x.status in ("failed", "skipped")),
                    "running": sum(1 for x in p.tasks if x.status == "running"),
                }
            )

        # Plan-1 (audit v3) + P3-4 (audit v4): stale detection — a running
        # agent whose heartbeat stopped refreshing is likely hung. Threshold
        # configurable: FUSION_STALE_AFTER_SECONDS (default 90; heartbeat is
        # 30s, so 90s = 3 missed beats).
        try:
            stale_after = max(30, int(os.environ.get("FUSION_STALE_AFTER_SECONDS", "90")))
        except ValueError:
            stale_after = 90
        now = time.time()
        agents = [
            {
                "agent_id": a.agent_id,
                "name": a.name,
                "role": a.role.value,
                "status": a.status,
                "current_task": a.current_task,
                "last_seen": round(a.last_seen, 3),
                "stale": a.status == "busy" and a.last_seen > 0 and (now - a.last_seen) > stale_after,
            }
            for a in orch._agents.values()
        ]

        pending_approvals = []
        if self._permission_manager is not None:
            with self._permission_manager._lock:
                pending_approvals = [
                    {"action_id": aid, "tool_name": tool}
                    for aid, tool in self._permission_manager._pending_guard_approvals.items()
                ]

        summary = {
            "active_tasks": sum(1 for t in tasks if t["status"] in ("pending", "running")),
            "running_agents": sum(1 for a in agents if a["status"] == "busy"),
            "pending_approvals": len(pending_approvals),
            "failed_tasks": sum(1 for t in tasks if t["status"] == "failed"),
        }
        return {
            "summary": summary,
            "tasks": tasks,
            "plans": plans,
            "agents": agents,
            "pending_approvals": pending_approvals,
        }

    async def _handle_retrospective_list(self, params: Dict[str, Any]) -> Dict[str, Any]:
        """Plan-2-3 GUI surface: recent plan retrospectives from the
        trajectory jsonl pool (newest first) for the dashboard history view."""
        from ..orchestrator.trajectory_writer import list_plan_retrospectives

        limit = params.get("limit") or 20
        try:
            limit = max(1, min(int(limit), 100))
        except (TypeError, ValueError):
            limit = 20
        # v2 P2: incremental polling — the client passes back the newest ts it
        # has seen; older files/lines are skipped without parsing.
        after_ts = params.get("after_ts") or 0
        try:
            after_ts = max(0.0, float(after_ts))
        except (TypeError, ValueError):
            after_ts = 0.0
        rows = list_plan_retrospectives(limit=limit, after_ts=after_ts)
        return {"retrospectives": rows, "count": len(rows)}

    async def _handle_mlx_status(self, params: Dict[str, Any]) -> Dict[str, Any]:
        client = self._get_mlx_client()
        try:
            status = await client.health_check()
            return {"status": "running", "info": status}
        except Exception:
            return {"status": "stopped"}

    async def _handle_mlx_models(self, params: Dict[str, Any]) -> Dict[str, Any]:
        client = self._get_mlx_client()
        try:
            models = await client.list_models()
            return {"models": models}
        except Exception as e:
            return {"error": str(e), "models": []}

    async def _handle_system_info(self, params: Dict[str, Any]) -> Dict[str, Any]:
        import platform

        import psutil

        return {
            "platform": platform.platform(),
            "python": platform.python_version(),
            "cpu_count": psutil.cpu_count(),
            "memory_total_gb": round(psutil.virtual_memory().total / (1024**3), 1),
            "memory_used_pct": psutil.virtual_memory().percent,
            "disk_free_gb": round(psutil.disk_usage("/").free / (1024**3), 1),
        }

    async def _handle_set_scoped_folder(self, params: Dict[str, Any]) -> Dict[str, Any]:
        """Pushed after the GUI selects authorized working folders — P1-1 companion (fusion-studio issue #202).

        params: {"folders": ["/abs/path", ...], "enforce": true}
        Sets the ScopedFolderManager singleton; with enforce=True file nodes/ShellExec strictly validate out-of-bounds access.
        """
        from ..security import ScopedFolderManager, get_scoped_folder_manager, reset_scoped_folder_manager

        folders = params.get("folders", [])
        enforce = bool(params.get("enforce", True))
        if not isinstance(folders, list) or not folders:
            # i18n: user-facing
            return {"error": "folders 必须为非空绝对路径列表"}
        reset_scoped_folder_manager()
        # Rebuild the singleton with the given folders (from_config uses config defaults, this overrides)
        mgr = ScopedFolderManager(scoped_folders=[str(f) for f in folders], enforce=enforce)
        import fusion_cowork.security.scoped_folder as _sf

        _sf._default_manager = mgr
        cur = get_scoped_folder_manager()
        logger.info(f"set_scoped_folder: {len(cur.scopes)} folders, enforce={cur.enforce}")
        return {"set": True, "folders": [str(s) for s in cur.scopes], "enforce": cur.enforce}

    async def _handle_get_scoped_folder(self, params: Dict[str, Any]) -> Dict[str, Any]:
        from ..security import get_scoped_folder_manager

        mgr = get_scoped_folder_manager()
        return {"folders": [str(s) for s in mgr.scopes], "enforce": mgr.enforce}

    async def _handle_events_subscribe(self, params: Dict[str, Any]) -> Dict[str, Any]:
        if not self._event_emitter:
            # i18n: user-facing
            return {"error": "EventEmitter 未配置"}
        sub_id, queue = self._event_emitter.subscribe()
        # i18n: user-facing
        return {"sub_id": sub_id, "message": "已订阅事件流，通过 desk.events.poll 获取"}

    async def _handle_events_recent(self, params: Dict[str, Any]) -> Dict[str, Any]:
        if not self._event_emitter:
            # i18n: user-facing
            return {"error": "EventEmitter 未配置"}
        since = params.get("since", 0.0)
        events = self._event_emitter.get_buffered(since=since)
        return {
            "count": len(events),
            "events": [e.to_dict() for e in events],
        }

    async def _handle_events_poll(self, params: Dict[str, Any]) -> Dict[str, Any]:
        if not self._event_emitter:
            # i18n: user-facing
            return {"error": "EventEmitter 未配置"}
        sub_id = params.get("sub_id", "")
        events = []
        if sub_id and sub_id in self._event_emitter._subscribers:
            queue = self._event_emitter._subscribers[sub_id]
            while not queue.empty():
                events.append(queue.get_nowait().to_dict())
        return {"count": len(events), "events": events}

    async def _handle_session_list(self, params: Dict[str, Any]) -> Dict[str, Any]:
        if not self._session_store:
            # i18n: user-facing
            return {"error": "SessionStore 未配置"}
        status = params.get("status")
        limit = params.get("limit", 20)
        sessions = self._session_store.list_sessions(status=status, limit=limit)
        return {
            "count": len(sessions),
            "sessions": [self._session_store.to_dict(s) for s in sessions],
        }

    async def _handle_session_get(self, params: Dict[str, Any]) -> Dict[str, Any]:
        if not self._session_store:
            # i18n: user-facing
            return {"error": "SessionStore 未配置"}
        session_id = params.get("session_id", "")
        s = self._session_store.get(session_id)
        if not s:
            # i18n: user-facing
            return {"error": f"会话不存在: {session_id}"}
        return self._session_store.to_dict(s)

    async def _handle_session_fork(self, params: Dict[str, Any]) -> Dict[str, Any]:
        if not self._session_store:
            # i18n: user-facing
            return {"error": "SessionStore 未配置"}
        session_id = params.get("session_id", "")
        from_step = params.get("from_step", 0)
        forked = self._session_store.fork(session_id, from_step=from_step)
        if not forked:
            # i18n: user-facing
            return {"error": f"分叉失败: {session_id}"}
        return self._session_store.to_dict(forked)

    async def _handle_session_create(self, params: Dict[str, Any]) -> Dict[str, Any]:
        if not self._session_store:
            # i18n: user-facing
            return {"error": "SessionStore 未配置"}
        from fusion_cowork.engine.session import Session

        name = params.get("name", "")
        workflow_id = params.get("workflow_id", "")
        workflow_name = name or params.get("workflow_name", "")
        initial_input = params.get("initial_input", {})
        metadata = params.get("metadata", {})
        if description := params.get("description", ""):
            metadata["description"] = description
        if space_id := params.get("space_id", ""):
            metadata["space_id"] = space_id
        if user_id := params.get("user_id", ""):
            metadata["user_id"] = user_id
        session = Session(
            workflow_id=workflow_id,
            workflow_name=workflow_name,
            initial_input=initial_input,
            metadata=metadata,
        )
        self._session_store.save(session)
        logger.info(f"Session created: {session.id} workflow={workflow_name}")
        return self._session_store.to_dict(session)

    async def _handle_session_update(self, params: Dict[str, Any]) -> Dict[str, Any]:
        if not self._session_store:
            # i18n: user-facing
            return {"error": "SessionStore 未配置"}
        session_id = params.get("session_id", "")
        session = self._session_store.get(session_id)
        if not session:
            # i18n: user-facing
            return {"error": f"会话不存在: {session_id}"}
        updates = params.get("updates", {})
        if "name" in updates or "workflow_name" in updates:
            session.workflow_name = updates.get("workflow_name", updates.get("name", session.workflow_name))
        if "status" in updates:
            self._session_store.update_status(session_id, updates["status"])
        if "steps" in updates:
            self._session_store.update_steps(session_id, updates["steps"])
        if "metadata" in updates:
            new_meta = updates["metadata"]
            if not isinstance(new_meta, dict):
                # i18n: user-facing
                return {"error": "metadata 必须为对象"}
            # HI-14: bound metadata size, prevents a client from stuffing a huge dict and bloating the session record
            _MAX_META_BYTES = 64 * 1024
            merged = dict(session.metadata)
            merged.update(new_meta)
            if len(json.dumps(merged, ensure_ascii=False)) > _MAX_META_BYTES:
                # i18n: user-facing
                return {"error": f"metadata 超 {_MAX_META_BYTES} 字节上限"}
            session.metadata = merged
            self._session_store.save(session)
        session = self._session_store.get(session_id)
        return self._session_store.to_dict(session)

    async def _handle_session_delete(self, params: Dict[str, Any]) -> Dict[str, Any]:
        if not self._session_store:
            # i18n: user-facing
            return {"error": "SessionStore 未配置"}
        session_id = params.get("session_id", "")
        deleted = self._session_store.delete(session_id)
        return {"deleted": deleted, "session_id": session_id}

    async def _handle_permission_check(self, params: Dict[str, Any]) -> Dict[str, Any]:
        if not self._permission_manager:
            # i18n: user-facing
            return {"error": "PermissionManager 未配置"}
        tool_name = params.get("tool_name", "")
        tool_params = params.get("params", {})
        allowed = await self._permission_manager.check(tool_name, "execute", tool_params)
        return {"tool_name": tool_name, "allowed": allowed}

    async def _handle_permission_approve(self, params: Dict[str, Any]) -> Dict[str, Any]:
        if not self._permission_manager:
            # i18n: user-facing
            return {"error": "PermissionManager 未配置"}
        tool_name = params.get("tool_name", "")
        scope = params.get("scope", "*")
        self._permission_manager.approve(tool_name, scope=scope)
        return {"tool_name": tool_name, "approved": True, "scope": scope}

    async def _handle_permission_deny(self, params: Dict[str, Any]) -> Dict[str, Any]:
        if not self._permission_manager:
            # i18n: user-facing
            return {"error": "PermissionManager 未配置"}
        tool_name = params.get("tool_name", "")
        scope = params.get("scope", "*")
        self._permission_manager.deny(tool_name, scope=scope)
        return {"tool_name": tool_name, "denied": True, "scope": scope}

    async def _handle_permission_list(self, params: Dict[str, Any]) -> Dict[str, Any]:
        if not self._permission_manager:
            # i18n: user-facing
            return {"error": "PermissionManager 未配置"}
        return self._permission_manager.to_dict()

    async def _handle_permission_reset(self, params: Dict[str, Any]) -> Dict[str, Any]:
        if not self._permission_manager:
            # i18n: user-facing
            return {"error": "PermissionManager 未配置"}
        self._permission_manager.reset()
        return {"status": "reset"}

    async def _handle_permission_confirm_guard(self, params: Dict[str, Any]) -> Dict[str, Any]:
        # issue #73: guard L3 verdict confirm — approved adds a local approve rule, otherwise deny
        if not self._permission_manager:
            # i18n: user-facing
            return {"error": "PermissionManager 未配置"}
        action_id = params.get("action_id", "")
        if not action_id:
            # i18n: user-facing
            return {"error": "action_id 必填"}
        approved = bool(params.get("approved", False))
        approved_by = params.get("approved_by", "unknown")
        tenant_id = params.get("tenant_id", "default")
        ok = await self._permission_manager.confirm_guard(action_id, approved, approved_by, tenant_id)
        return {"action_id": action_id, "confirmed": ok}

    async def _handle_run_rollback(self, params: Dict[str, Any]) -> Dict[str, Any]:
        # issue #775: reverse-restore the file effects journaled during a run
        execution_id = params.get("execution_id", "")
        if not execution_id:
            # i18n: user-facing
            return {"error": "execution_id 必填"}
        from ..engine.rollback import get_file_effect_journal, rollback_execution

        journal = get_file_effect_journal()
        if not journal.effects(execution_id):
            # i18n: user-facing
            return {"error": f"该运行没有可回滚的文件副作用: {execution_id}", "code": "no_effects"}
        report = rollback_execution(execution_id, journal)
        return report.to_dict()

    # ── Collaboration space ──

    async def _handle_space_create(self, params: Dict[str, Any]) -> Dict[str, Any]:
        if not self._space_store:
            # i18n: user-facing
            return {"error": "SpaceStore 未配置"}
        from fusion_cowork.space import SpaceService

        svc = SpaceService(self._space_store)
        name = params.get("name", "")
        owner_id = params.get("owner_id", "local_user")
        description = params.get("description", "")
        collab_mode = params.get("collab_mode", "local")
        try:
            sp = await svc.create(name=name, owner_id=owner_id, description=description, collab_mode=collab_mode)
            return sp.to_dict()
        except Exception as e:
            logger.error(f"space.create failed: {e}")
            return self._internal_error(e)

    async def _handle_space_list(self, params: Dict[str, Any]) -> Dict[str, Any]:
        if not self._space_store:
            # i18n: user-facing
            return {"error": "SpaceStore 未配置"}
        from fusion_cowork.space import SpaceService

        svc = SpaceService(self._space_store)
        status = params.get("status")
        owner_id = params.get("owner_id")
        limit = params.get("limit", 20)
        spaces = await svc.list(status=status, owner_id=owner_id, limit=limit)
        return {"spaces": [s.to_dict() for s in spaces], "count": len(spaces)}

    async def _handle_space_get(self, params: Dict[str, Any]) -> Dict[str, Any]:
        if not self._space_store:
            # i18n: user-facing
            return {"error": "SpaceStore 未配置"}
        from fusion_cowork.space import SpaceService

        svc = SpaceService(self._space_store)
        space_id = params.get("space_id", "")
        sp = await svc.get(space_id)
        if not sp:
            # i18n: user-facing
            return {"error": f"空间不存在: {space_id}"}
        return sp.to_dict()

    async def _handle_space_update(self, params: Dict[str, Any]) -> Dict[str, Any]:
        if not self._space_store:
            # i18n: user-facing
            return {"error": "SpaceStore 未配置"}
        from fusion_cowork.space import SpaceService

        svc = SpaceService(self._space_store)
        space_id = params.get("space_id", "")
        updates = params.get("updates", {})
        # HI-14: handler-layer explicit field whitelist, rejects owner_id/status/kb_*/collab_mode/config
        # (a client could grab ownership or un-archive via **updates). The store-layer CR-4 whitelist
        # includes those high-risk columns; this tightens further to user-editable business fields.
        _USER_EDITABLE = {"name", "description"}
        cleaned = {}
        for k, v in updates.items():
            if k not in _USER_EDITABLE:
                logger.warning("desk.space.update rejected non-user-editable field: %s", k)
                continue
            cleaned[k] = v
        if not cleaned:
            # i18n: user-facing
            return {"error": "无可更新字段 (仅允许 name/description)"}
        sp = await svc.update(space_id, **cleaned)
        if not sp:
            # i18n: user-facing
            return {"error": f"空间不存在: {space_id}"}
        return sp.to_dict()

    async def _handle_space_archive(self, params: Dict[str, Any]) -> Dict[str, Any]:
        if not self._space_store:
            # i18n: user-facing
            return {"error": "SpaceStore 未配置"}
        from fusion_cowork.space import SpaceService

        svc = SpaceService(self._space_store)
        space_id = params.get("space_id", "")
        if not space_id:
            # i18n: user-facing
            return {"error": "space_id 必填"}
        try:
            result = await svc.archive(space_id)
            return {"space_id": space_id, "archived": bool(result)}
        except Exception as e:
            logger.error(f"space.archive failed: {e}")
            return self._internal_error(e)

    async def _handle_space_delete(self, params: Dict[str, Any]) -> Dict[str, Any]:
        if not self._space_store:
            # i18n: user-facing
            return {"error": "SpaceStore 未配置"}
        from fusion_cowork.space import SpaceService

        svc = SpaceService(self._space_store)
        space_id = params.get("space_id", "")
        await svc.delete(space_id)
        return {"space_id": space_id, "deleted": True}

    async def _handle_space_member_invite(self, params: Dict[str, Any]) -> Dict[str, Any]:
        if not self._space_store:
            # i18n: user-facing
            return {"error": "SpaceStore 未配置"}
        from fusion_cowork.space import SpaceMemberService, SpacePermission

        perm = SpacePermission(self._space_store)
        svc = SpaceMemberService(self._space_store, perm)
        space_id = params.get("space_id", "")
        inviter_id = params.get("inviter_id", "")
        if not inviter_id:
            sp = await self._space_store.get_space(space_id) if self._space_store else None
            inviter_id = sp.owner_id if sp else "local_user"
        role = params.get("role", "member")
        max_uses = params.get("max_uses", 0)
        expires_hours = params.get("expires_hours", 0)
        try:
            code = await svc.invite(space_id, inviter_id, role=role, max_uses=max_uses, expires_hours=expires_hours)
            return {"invite_code": code, "space_id": space_id}
        except (PermissionError, ValueError) as e:
            return {"error": str(e)}

    async def _handle_space_member_join(self, params: Dict[str, Any]) -> Dict[str, Any]:
        if not self._space_store:
            # i18n: user-facing
            return {"error": "SpaceStore 未配置"}
        from fusion_cowork.space import SpaceMemberService, SpacePermission

        perm = SpacePermission(self._space_store)
        svc = SpaceMemberService(self._space_store, perm)
        invite_code = params.get("invite_code", "")
        user_id = params.get("user_id", "")
        display_name = params.get("display_name", "")
        try:
            member = await svc.join(invite_code, user_id=user_id, display_name=display_name)
            return member.to_dict()
        except ValueError as e:
            return {"error": str(e)}

    async def _handle_space_member_list(self, params: Dict[str, Any]) -> Dict[str, Any]:
        if not self._space_store:
            # i18n: user-facing
            return {"error": "SpaceStore 未配置"}
        space_id = params.get("space_id", "")
        members = await self._space_store.list_members(space_id)
        return {"members": [m.to_dict() for m in members], "count": len(members)}

    async def _handle_space_member_remove(self, params: Dict[str, Any]) -> Dict[str, Any]:
        if not self._space_store:
            # i18n: user-facing
            return {"error": "SpaceStore 未配置"}
        from fusion_cowork.space import SpaceMemberService, SpacePermission

        perm = SpacePermission(self._space_store)
        svc = SpaceMemberService(self._space_store, perm)
        space_id = params.get("space_id", "")
        user_id = params.get("user_id", "")
        operator_id = params.get("operator_id", "")
        if not operator_id:
            sp = await self._space_store.get_space(space_id) if self._space_store else None
            operator_id = sp.owner_id if sp else "local_user"
        try:
            removed = await svc.remove(space_id, user_id, operator_id=operator_id)
            return {"space_id": space_id, "user_id": user_id, "removed": removed}
        except (PermissionError, ValueError) as e:
            return {"error": str(e)}

    async def _handle_space_member_update_role(self, params: Dict[str, Any]) -> Dict[str, Any]:
        if not self._space_store:
            # i18n: user-facing
            return {"error": "SpaceStore 未配置"}
        from fusion_cowork.space import SpaceMemberService, SpacePermission

        perm = SpacePermission(self._space_store)
        svc = SpaceMemberService(self._space_store, perm)
        space_id = params.get("space_id", "")
        user_id = params.get("user_id", "")
        new_role = params.get("new_role", "member")
        operator_id = params.get("operator_id", "")
        if not operator_id:
            sp = await self._space_store.get_space(space_id) if self._space_store else None
            operator_id = sp.owner_id if sp else "local_user"
        try:
            member = await svc.update_role(space_id, user_id, new_role, operator_id=operator_id)
            return member.to_dict()
        except (PermissionError, ValueError) as e:
            return {"error": str(e)}

    def _get_presence_manager(self):
        if self._presence_manager is None:
            from fusion_cowork.space import PresenceManager

            self._presence_manager = PresenceManager(event_emitter=self._event_emitter)
        return self._presence_manager

    async def _handle_space_presence_heartbeat(self, params: Dict[str, Any]) -> Dict[str, Any]:
        pm = self._get_presence_manager()
        st = pm.heartbeat(
            params.get("space_id", ""),
            params.get("user_id", ""),
            display_name=params.get("display_name", ""),
            extras=params.get("extras"),
        )
        return st.to_dict()

    async def _handle_space_presence_cursor(self, params: Dict[str, Any]) -> Dict[str, Any]:
        pm = self._get_presence_manager()
        st = pm.set_cursor(
            params.get("space_id", ""),
            params.get("user_id", ""),
            float(params.get("x", 0)),
            float(params.get("y", 0)),
            target=params.get("target", ""),
        )
        return st.to_dict()

    async def _handle_space_presence_list(self, params: Dict[str, Any]) -> Dict[str, Any]:
        pm = self._get_presence_manager()
        states = pm.list_present(params.get("space_id", ""))
        return {"members": [s.to_dict() for s in states], "count": len(states)}

    async def _handle_space_presence_remove(self, params: Dict[str, Any]) -> Dict[str, Any]:
        pm = self._get_presence_manager()
        removed = pm.remove(params.get("space_id", ""), params.get("user_id", ""))
        return {"removed": removed}

    def _get_collab_hub(self):
        if self._collab_hub is None:
            from fusion_cowork.server.collab_ws import CollabHub

            self._collab_hub = CollabHub(presence_manager=self._get_presence_manager())
        return self._collab_hub

    def _mock_ws_for(self, session_id: str):
        queue = self._collab_queues.setdefault(session_id, asyncio.Queue(maxsize=500))

        class _MockWS:
            async def send(self, payload):
                try:
                    await queue.put_nowait(payload)
                except asyncio.QueueFull:
                    logger.warning(f"collab session {session_id} queue full, dropping")

        return _MockWS(), queue

    def _touch_collab_session(self, session_id: str) -> None:
        # Stage 7: refresh heartbeat + evict idle/expired, prevents long-run leaks (ResourceWarning)
        sess = self._collab_sessions.get(session_id)
        if sess is not None:
            sess["last_seen"] = time.monotonic()
        now = time.monotonic()
        expired = [
            sid for sid, s in self._collab_sessions.items() if now - s.get("last_seen", now) > _COLLAB_IDLE_TIMEOUT
        ]
        for sid in expired:
            self._collab_sessions.pop(sid, None)
            self._collab_queues.pop(sid, None)
            logger.info(f"collab session {sid} idle timeout evict (leak guard)")
        # Cap protection: evict oldest beyond max
        if len(self._collab_sessions) > _COLLAB_MAX_SESSIONS:
            oldest = sorted(self._collab_sessions.items(), key=lambda kv: kv[1].get("last_seen", 0))
            for sid, _ in oldest[: len(self._collab_sessions) - _COLLAB_MAX_SESSIONS]:
                self._collab_sessions.pop(sid, None)
                self._collab_queues.pop(sid, None)
                logger.warning(f"collab session {sid} evicted over _COLLAB_MAX_SESSIONS")

    async def _handle_space_collab_join(self, params: Dict[str, Any]) -> Dict[str, Any]:
        import secrets as _secrets

        hub = self._get_collab_hub()
        # HI-13: principal from authenticated identity, not params.user_id (CR-5 same-origin); 128-bit session id
        authed = self._authenticate(params)
        if "__auth_error__" in authed:
            return authed["__auth_error__"]
        principal = authed["__principal__"]
        space_id = authed.get("space_id", "")
        user_id = principal
        display_name = authed.get("display_name", "")
        session_id = authed.get("session_id") or f"sess_{_secrets.token_hex(16)}"
        self._touch_collab_session(session_id)  # evict idle on join first
        ws, _ = self._mock_ws_for(session_id)
        result = await hub.join(ws, space_id, user_id, display_name=display_name)
        self._collab_sessions[session_id] = {
            "space_id": space_id,
            "user_id": user_id,
            "ws": ws,
            "principal": principal,
            "last_seen": time.monotonic(),
        }
        result["session_id"] = session_id
        return result

    async def _handle_space_collab_send(self, params: Dict[str, Any]) -> Dict[str, Any]:
        hub = self._get_collab_hub()
        session_id = params.get("session_id", "")
        sess = self._collab_sessions.get(session_id)
        if not sess:
            # i18n: user-facing
            return {"error": "会话不存在, 请先 collab.join"}
        self._touch_collab_session(session_id)
        # HI-13: content length cap + control-char strip, prevents LLM stored prompt injection / bloated records
        content = params.get("content", "")
        if not isinstance(content, str):
            # i18n: user-facing
            return {"error": "content 必须为字符串"}
        if len(content) > _MAX_COLLAB_CONTENT:
            # i18n: user-facing
            return {"error": f"消息超 {_MAX_COLLAB_CONTENT} 字符上限"}
        content = _strip_control_chars(content)
        raw = json.dumps(
            {"type": "chat_send", "content": content, "msg_id": params.get("msg_id", "")},
            ensure_ascii=False,
        )
        return await hub.handle_message(sess["ws"], raw)

    async def _handle_space_collab_cursor(self, params: Dict[str, Any]) -> Dict[str, Any]:
        hub = self._get_collab_hub()
        session_id = params.get("session_id", "")
        sess = self._collab_sessions.get(session_id)
        if not sess:
            # i18n: user-facing
            return {"error": "会话不存在, 请先 collab.join"}
        self._touch_collab_session(session_id)
        raw = json.dumps(
            {
                "type": "cursor_move",
                "x": params.get("x", 0),
                "y": params.get("y", 0),
                "target": params.get("target", ""),
            },
            ensure_ascii=False,
        )
        return await hub.handle_message(sess["ws"], raw)

    async def _handle_space_collab_poll(self, params: Dict[str, Any]) -> Dict[str, Any]:
        session_id = params.get("session_id", "")
        self._touch_collab_session(session_id)
        if session_id not in self._collab_queues:
            return {"events": []}
        queue = self._collab_queues[session_id]
        events = []
        while not queue.empty():
            try:
                events.append(json.loads(queue.get_nowait()))
            except (asyncio.QueueEmpty, json.JSONDecodeError):
                break
        return {"events": events}

    async def _handle_space_collab_leave(self, params: Dict[str, Any]) -> Dict[str, Any]:
        hub = self._get_collab_hub()
        session_id = params.get("session_id", "")
        sess = self._collab_sessions.pop(session_id, None)
        self._collab_queues.pop(session_id, None)
        if not sess:
            return {"removed": False}
        await hub.leave(sess["ws"])
        return {"removed": True}

    async def _handle_space_chat_send(self, params: Dict[str, Any]) -> Dict[str, Any]:
        if not self._space_store:
            # i18n: user-facing
            return {"error": "SpaceStore 未配置"}
        from fusion_cowork.space import SpaceChatService, SpacePermission

        perm = SpacePermission(self._space_store)
        mlx = self._get_mlx_client()
        chat_svc = SpaceChatService(self._space_store, mlx, perm)
        space_id = params.get("space_id", "")
        user_id = params.get("user_id", "")
        if not user_id:
            sp = await self._space_store.get_space(space_id) if self._space_store else None
            user_id = sp.owner_id if sp else "local_user"
        content = params.get("content", "")
        agent_id = params.get("agent_id")
        try:
            msg = await chat_svc.send_message(space_id, user_id, content, agent_id=agent_id)
            return msg.to_dict()
        except PermissionError as e:
            return {"error": str(e)}

    async def _handle_space_chat_list(self, params: Dict[str, Any]) -> Dict[str, Any]:
        if not self._space_store:
            # i18n: user-facing
            return {"error": "SpaceStore 未配置"}
        from fusion_cowork.space import SpaceChatService, SpacePermission

        perm = SpacePermission(self._space_store)
        mlx = self._get_mlx_client()
        chat_svc = SpaceChatService(self._space_store, mlx, perm)
        space_id = params.get("space_id", "")
        limit = params.get("limit", 50)
        offset = params.get("offset", 0)
        try:
            msgs = await chat_svc.list_messages(space_id, limit=limit, offset=offset)
            return {"messages": [m.to_dict() for m in msgs]}
        except Exception as e:
            return self._internal_error(e)

    async def _handle_space_chat_context(self, params: Dict[str, Any]) -> Dict[str, Any]:
        if not self._space_store:
            # i18n: user-facing
            return {"error": "SpaceStore 未配置"}
        from fusion_cowork.space import SpaceChatService, SpacePermission

        perm = SpacePermission(self._space_store)
        mlx = self._get_mlx_client()
        chat_svc = SpaceChatService(self._space_store, mlx, perm)
        space_id = params.get("space_id", "")
        limit = params.get("limit", 100)
        try:
            msgs = await chat_svc.get_context(space_id, limit=limit)
            return {"messages": [m.to_dict() for m in msgs]}
        except Exception as e:
            return self._internal_error(e)

    async def _handle_space_kb_bind(self, params: Dict[str, Any]) -> Dict[str, Any]:
        if not self._space_store:
            # i18n: user-facing
            return {"error": "SpaceStore 未配置"}
        from fusion_cowork.space import SpaceKBService, SpacePermission

        perm = SpacePermission(self._space_store)
        kb_svc = SpaceKBService(self._space_store, None, perm)
        space_id = params.get("space_id", "")
        operator_id = params.get("operator_id", "")
        if not operator_id:
            sp = await self._space_store.get_space(space_id) if self._space_store else None
            operator_id = sp.owner_id if sp else "local_user"
        kb_id = params.get("kb_id")
        try:
            result = await kb_svc.bind_kb(space_id, operator_id, kb_id=kb_id)
            return {"kb_id": result}
        except PermissionError as e:
            return {"error": str(e)}

    async def _handle_space_kb_status(self, params: Dict[str, Any]) -> Dict[str, Any]:
        if not self._space_store:
            # i18n: user-facing
            return {"error": "SpaceStore 未配置"}
        from fusion_cowork.space import SpaceKBService, SpacePermission

        perm = SpacePermission(self._space_store)
        kb_svc = SpaceKBService(self._space_store, None, perm)
        space_id = params.get("space_id", "")
        try:
            return await kb_svc.get_kb_status(space_id)
        except Exception as e:
            return self._internal_error(e)

    async def _handle_space_kb_upload(self, params: Dict[str, Any]) -> Dict[str, Any]:
        if not self._space_store:
            # i18n: user-facing
            return {"error": "SpaceStore 未配置"}
        from fusion_cowork.space import SpaceKBService, SpacePermission

        perm = SpacePermission(self._space_store)
        kb_client = self._get_kb_client()
        kb_svc = SpaceKBService(self._space_store, kb_client, perm)
        space_id = params.get("space_id", "")
        operator_id = params.get("operator_id", "")
        if not operator_id:
            sp = await self._space_store.get_space(space_id) if self._space_store else None
            operator_id = sp.owner_id if sp else "local_user"
        file_path = params.get("file_path", "")
        try:
            result = await kb_svc.upload_document(space_id, operator_id, file_path)
            return {"result": result}
        except (PermissionError, FileNotFoundError) as e:
            return {"error": str(e)}

    async def _handle_space_kb_search(self, params: Dict[str, Any]) -> Dict[str, Any]:
        if not self._space_store:
            # i18n: user-facing
            return {"error": "SpaceStore 未配置"}
        from fusion_cowork.space import SpaceKBService, SpacePermission

        perm = SpacePermission(self._space_store)
        kb_client = self._get_kb_client()
        kb_svc = SpaceKBService(self._space_store, kb_client, perm)
        space_id = params.get("space_id", "")
        query = params.get("query", "")
        top_k = params.get("top_k", 5)
        try:
            results = await kb_svc.search(space_id, query, top_k=top_k)
            return {"results": results}
        except Exception as e:
            return self._internal_error(e)

    async def _handle_space_kb_query(self, params: Dict[str, Any]) -> Dict[str, Any]:
        if not self._space_store:
            # i18n: user-facing
            return {"error": "SpaceStore 未配置"}
        from fusion_cowork.space import SpaceKBService, SpacePermission

        perm = SpacePermission(self._space_store)
        kb_client = self._get_kb_client()
        kb_svc = SpaceKBService(self._space_store, kb_client, perm)
        space_id = params.get("space_id", "")
        question = params.get("question", "")
        top_k = params.get("top_k", 5)
        try:
            answer = await kb_svc.query(space_id, question, top_k=top_k)
            return {"answer": answer}
        except Exception as e:
            return self._internal_error(e)

    async def _handle_space_kb_unbind(self, params: Dict[str, Any]) -> Dict[str, Any]:
        if not self._space_store:
            # i18n: user-facing
            return {"error": "SpaceStore 未配置"}
        from fusion_cowork.space import SpaceKBService, SpacePermission

        perm = SpacePermission(self._space_store)
        kb_svc = SpaceKBService(self._space_store, None, perm)
        space_id = params.get("space_id", "")
        operator_id = params.get("operator_id", "")
        if not operator_id:
            sp = await self._space_store.get_space(space_id) if self._space_store else None
            operator_id = sp.owner_id if sp else "local_user"
        try:
            await kb_svc.unbind_kb(space_id, operator_id)
            return {"status": "unbound"}
        except PermissionError as e:
            return {"error": str(e)}

    async def _handle_space_agent_list(self, params: Dict[str, Any]) -> Dict[str, Any]:
        if not self._space_store:
            # i18n: user-facing
            return {"error": "SpaceStore 未配置"}
        from fusion_cowork.space import SpaceAgentRuntime, SpacePermission

        perm = SpacePermission(self._space_store)
        mlx = self._get_mlx_client()
        rt = SpaceAgentRuntime(self._space_store, mlx, perm)
        space_id = params.get("space_id", "")
        try:
            agents = await rt.list_agents(space_id)
            return {"agents": agents, "count": len(agents)}
        except Exception as e:
            return self._internal_error(e)

    async def _handle_space_agent_add(self, params: Dict[str, Any]) -> Dict[str, Any]:
        if not self._space_store:
            # i18n: user-facing
            return {"error": "SpaceStore 未配置"}
        from fusion_cowork.space import SpaceAgentRuntime, SpacePermission

        perm = SpacePermission(self._space_store)
        mlx = self._get_mlx_client()
        rt = SpaceAgentRuntime(self._space_store, mlx, perm)
        space_id = params.get("space_id", "")
        operator_id = params.get("operator_id", "")
        if not operator_id:
            sp = await self._space_store.get_space(space_id) if self._space_store else None
            operator_id = sp.owner_id if sp else "local_user"
        name = params.get("name", "") or params.get("agent_name", "")
        agent_type = params.get("agent_type", "assistant")
        system_prompt = params.get("system_prompt", "")
        enable_rag = params.get("enable_rag", False)
        config = params.get("config", {})
        try:
            result = await rt.add_agent(
                space_id=space_id,
                operator_id=operator_id,
                name=name,
                agent_type=agent_type,
                system_prompt=system_prompt,
                enable_rag=enable_rag,
                config=config,
            )
            return result
        except PermissionError as e:
            return {"error": str(e)}

    async def _handle_space_agent_remove(self, params: Dict[str, Any]) -> Dict[str, Any]:
        if not self._space_store:
            # i18n: user-facing
            return {"error": "SpaceStore 未配置"}
        from fusion_cowork.space import SpaceAgentRuntime, SpacePermission

        perm = SpacePermission(self._space_store)
        mlx = self._get_mlx_client()
        rt = SpaceAgentRuntime(self._space_store, mlx, perm)
        space_id = params.get("space_id", "")
        agent_id = params.get("agent_id", "")
        operator_id = params.get("operator_id", "")
        if not operator_id:
            sp = await self._space_store.get_space(space_id) if self._space_store else None
            operator_id = sp.owner_id if sp else "local_user"
        try:
            removed = await rt.remove_agent(space_id, agent_id, operator_id)
            return {"agent_id": agent_id, "removed": removed}
        except PermissionError as e:
            return {"error": str(e)}

    async def _handle_space_agent_call(self, params: Dict[str, Any]) -> Dict[str, Any]:
        if not self._space_store:
            # i18n: user-facing
            return {"error": "SpaceStore 未配置"}
        from fusion_cowork.space import SpaceAgentRuntime, SpacePermission

        perm = SpacePermission(self._space_store)
        mlx = self._get_mlx_client()
        rt = SpaceAgentRuntime(self._space_store, mlx, perm)
        space_id = params.get("space_id", "")
        agent_id = params.get("agent_id", "")
        user_id = params.get("user_id", "")
        if not user_id:
            sp = await self._space_store.get_space(space_id) if self._space_store else None
            user_id = sp.owner_id if sp else "local_user"
        message = params.get("message", "")
        model = params.get("model", "")
        try:
            reply = await rt.call_agent(space_id, agent_id, user_id, message, model=model)
            return {"content": reply}
        except (PermissionError, ValueError) as e:
            return {"error": str(e)}

    async def _handle_space_agent_relay(self, params: Dict[str, Any]) -> Dict[str, Any]:
        if not self._space_store:
            # i18n: user-facing
            return {"error": "SpaceStore 未配置"}
        from fusion_cowork.space import SpaceChatService, SpacePermission

        perm = SpacePermission(self._space_store)
        mlx = self._get_mlx_client()
        chat_svc = SpaceChatService(self._space_store, mlx, perm)
        space_id = params.get("space_id", "")
        user_id = params.get("user_id", "")
        if not user_id:
            sp = await self._space_store.get_space(space_id) if self._space_store else None
            user_id = sp.owner_id if sp else "local_user"
        agent_ids = params.get("agent_ids", [])
        message = params.get("message", "")
        model = params.get("model", "")
        try:
            results = await chat_svc.relay_agents(
                space_id,
                user_id,
                agent_ids,
                message,
                model=model,
            )
            return {"results": results}
        except (PermissionError, ValueError) as e:
            return {"error": str(e)}

    # ── Cross-product integration: fusion-projects ──

    async def _handle_project_sync_knowledge(self, params: Dict[str, Any]) -> Dict[str, Any]:
        """Receive external project KB files synced into a collaboration space.

        params:
            space_id: target space ID
            files: [{"name": "x.pdf", "content": "<base64>", "folder": "docs"}, ...]
            operator_id: operator (default: "project_sync")
        """
        if not self._space_store:
            # i18n: user-facing
            return {"error": "SpaceStore 未配置"}
        from fusion_cowork.space import SpaceKBService, SpacePermission

        space_id = params.get("space_id", "")
        files = params.get("files", [])
        operator_id = params.get("operator_id", "project_sync")
        if not space_id:
            # i18n: user-facing
            return {"error": "space_id 必填"}
        if not files:
            # i18n: user-facing
            return {"error": "files 不能为空"}
        if not isinstance(files, list) or len(files) > _MAX_SYNC_FILES:
            # i18n: user-facing
            return {"error": f"files 须为列表且不超 {_MAX_SYNC_FILES} 个"}
        perm = SpacePermission(self._space_store)
        kb_client = self._get_kb_client()
        kb_svc = SpaceKBService(self._space_store, kb_client, perm)
        synced = []
        errors = []
        for f in files:
            name = f.get("name", "")
            content_b64 = f.get("content", "")
            folder = f.get("folder", "")
            # HI-15: sanitize filename (rejects path traversal ../../etc/cron.d/x)
            safe_name = _secure_filename(name)
            if not safe_name:
                # i18n: user-facing
                errors.append({"name": name, "error": "文件名非法或缺失"})
                continue
            if not content_b64 or not isinstance(content_b64, str):
                # i18n: user-facing
                errors.append({"name": safe_name, "error": "content 缺失"})
                continue
            # HI-15: base64 size cap (prevents 10GB base64 decoding into 7.5GB)
            if len(content_b64) > _MAX_B64_BYTES:
                # i18n: user-facing
                errors.append({"name": safe_name, "error": f"base64 超 {_MAX_B64_BYTES} 字节上限"})
                continue
            # HI-15: extension whitelist (KB consumes text; non-text extensions rejected)
            ext = os.path.splitext(safe_name)[1].lower()
            if ext and ext not in _TEXT_EXT_WHITELIST:
                # i18n: user-facing
                errors.append({"name": safe_name, "error": f"非文本扩展名 {ext} 不受支持"})
                continue
            try:
                import base64

                content_bytes = base64.b64decode(content_b64, validate=True)
                # HI-15: decoded size cap
                if len(content_bytes) > _MAX_DECODED_BYTES:
                    # i18n: user-facing
                    errors.append({"name": safe_name, "error": f"解码后超 {_MAX_DECODED_BYTES} 字节上限"})
                    continue
                result = await kb_svc.upload_document(
                    space_id,
                    operator_id,
                    safe_name,
                    content_bytes,
                    folder=folder,
                )
                synced.append({"name": safe_name, "result": result})
            except Exception as e:
                logger.error("syncKnowledge: %s failed: %s", safe_name, e)
                # i18n: user-facing
                errors.append({"name": safe_name, "error": "上传失败", "trace_id": get_trace_id()})
        logger.info("desk.project.syncKnowledge space=%s synced=%d errors=%d", space_id, len(synced), len(errors))
        return {"synced": synced, "errors": errors}

    async def _handle_project_import_snapshot(self, params: Dict[str, Any]) -> Dict[str, Any]:
        """Receive a session snapshot imported into a collaboration space.

        params:
            space_id: target space ID
            snapshot: {"title": "...", "messages": [...], "instructionSnapshot": "...", "agentId": "..."}
            operator_id: operator (default: "project_import")
        """
        if not self._space_store:
            # i18n: user-facing
            return {"error": "SpaceStore 未配置"}
        import uuid

        from fusion_cowork.space.models import SpaceMessage

        space_id = params.get("space_id", "")
        snapshot = params.get("snapshot", {})
        operator_id = params.get("operator_id", "project_import")
        if not space_id:
            # i18n: user-facing
            return {"error": "space_id 必填"}
        if not snapshot:
            # i18n: user-facing
            return {"error": "snapshot 不能为空"}
        space = await self._space_store.get_space(space_id)
        if not space:
            # i18n: user-facing
            return {"error": f"空间 {space_id} 不存在"}
        messages_data = snapshot.get("messages", [])
        imported = 0
        errors = []
        for msg in messages_data:
            try:
                m = SpaceMessage(
                    id=msg.get("id", f"msg_{uuid.uuid4().hex[:8]}"),
                    space_id=space_id,
                    user_id=msg.get("user_id", operator_id),
                    content=msg.get("content", ""),
                    content_type=msg.get("content_type", "text"),
                    agent_id=msg.get("agent_id", snapshot.get("agentId", "")),
                    parent_msg_id=msg.get("parent_msg_id"),
                    created_at=msg.get("created_at", ""),
                )
                await self._space_store.add_message(m)
                imported += 1
            except Exception as e:
                logger.error(f"importSnapshot: message failed: {e}")
                errors.append({"id": msg.get("id", "?"), "error": str(e)})
        logger.info(f"desk.project.importSnapshot space={space_id} imported={imported} errors={len(errors)}")
        return {"imported": imported, "errors": errors}

    async def _handle_project_export_to_project(self, params: Dict[str, Any]) -> Dict[str, Any]:
        """Export collaboration space content to fusion-projects.

        params:
            space_id: source space ID
            items: {"files": true, "chatHistory": true, "artifacts": false}
            target_project_id: target project ID (for record-keeping)
        """
        if not self._space_store:
            # i18n: user-facing
            return {"error": "SpaceStore 未配置"}
        space_id = params.get("space_id", "")
        items = params.get("items", {})
        target_project_id = params.get("target_project_id", "")
        if not space_id:
            # i18n: user-facing
            return {"error": "space_id 必填"}
        space = await self._space_store.get_space(space_id)
        if not space:
            # i18n: user-facing
            return {"error": f"空间 {space_id} 不存在"}
        export_data: Dict[str, Any] = {"space_id": space_id, "space_name": space.name}
        if items.get("chatHistory", True):
            messages = await self._space_store.get_messages(space_id, limit=1000)
            export_data["messages"] = [
                {
                    "id": m.id,
                    "user_id": m.user_id,
                    "content": m.content,
                    "content_type": m.content_type,
                    "agent_id": m.agent_id or "",
                    "created_at": m.created_at,
                }
                for m in messages
            ]
        if items.get("files", True):
            agents = await self._space_store.list_agents(space_id)
            export_data["agents"] = agents
        export_data["target_project_id"] = target_project_id
        logger.info(f"desk.project.exportToProject space={space_id} target={target_project_id}")
        return {"export_data": export_data}

    async def _handle_cowork_trigger(self, params: Dict[str, Any]) -> Dict[str, Any]:
        """ST→project-svc→cowork relay: trigger a collaboration task.

        params:
            project_id: associated project ID
            action: trigger action (sync_knowledge / import_snapshot / export_to_project)
            payload: action parameters (optional)
        """
        project_id = params.get("project_id", "")
        action = params.get("action", "")
        payload = params.get("payload") or params.get("params") or {}
        if not project_id:
            # i18n: user-facing
            return {"error": "project_id 必填"}
        if not action:
            # i18n: user-facing
            return {"error": "action 必填"}
        import uuid

        task_id = f"cowork_{uuid.uuid4().hex[:8]}"
        action_map = {
            "sync_knowledge": "desk.project.syncKnowledge",
            "import_snapshot": "desk.project.importSnapshot",
            "export_to_project": "desk.project.exportToProject",
        }
        target_method = action_map.get(action)
        result: Dict[str, Any] = {"task_id": task_id, "project_id": project_id, "action": action, "status": "triggered"}
        if target_method and self._space_store:
            try:
                handler = self._handlers.get(target_method)
                if handler:
                    # A-5: route through _dispatch's auth+IDOR guards — the original _handle_cowork_trigger
                    # direct handler call bypassed _authenticate (no __principal__) + _check_space_access,
                    # and call_params without __principal__ let target handlers trust params identity fields (spoofable).
                    call_params = {**payload, "project_id": project_id}
                    authed = self._authenticate(call_params)
                    if isinstance(authed, dict) and "__auth_error__" in authed:
                        result["status"] = "auth_failed"
                        result["error"] = authed["__auth_error__"].get("message", "认证失败")  # i18n: user-facing
                        logger.warning(f"cowork.trigger auth failed project={project_id}")
                        return result
                    space_err = await self._check_space_access(target_method, authed)
                    if space_err is not None:
                        result["status"] = "forbidden"
                        result["error"] = space_err.get("error", "空间访问被拒")  # i18n: user-facing
                        logger.warning(f"cowork.trigger IDOR denied project={project_id} method={target_method}")
                        return result
                    action_result = await handler(authed)
                    result["action_result"] = action_result
                    result["status"] = "completed"
                else:
                    result["status"] = "no_handler"
                    result["error"] = f"handler {target_method} not found"
            except Exception as e:
                logger.error(f"cowork.trigger action={action} project={project_id} failed: {e}")
                result["status"] = "failed"
                result["error"] = str(e)
        else:
            if not target_method:
                result["status"] = "unknown_action"
                result["error"] = f"action {action} not in {list(action_map.keys())}"
            elif not self._space_store:
                result["status"] = "no_space_store"
                result["error"] = "SpaceStore 未配置"  # i18n: user-facing
        logger.info(f"cowork.trigger project={project_id} action={action} task={task_id} status={result['status']}")
        return result

    async def _handle_cowork_status(self, params: Dict[str, Any]) -> Dict[str, Any]:
        """ST→project-svc→cowork relay: query collaboration task status.

        params:
            task_id: task ID
        """
        task_id = params.get("task_id", "")
        if not task_id:
            # i18n: user-facing
            return {"error": "task_id 必填"}
        logger.info(f"cowork.status task={task_id}")
        return {"task_id": task_id, "status": "completed"}

    # ── issue #827: generic dispatch surface ──

    def _get_dispatch_registry(self):
        if self._dispatch_registry is None:
            from .web_api import RunRegistry

            self._dispatch_registry = RunRegistry(
                self._get_engine(), event_emitter=self._event_emitter, allow_local_studio=True
            )
        return self._dispatch_registry

    async def _handle_cowork_workflows_list(self, params: Dict[str, Any]) -> Dict[str, Any]:
        from ..templates import TemplateManager

        # registry = builtin templates carrying a workflow body (dispatchable definitions)
        workflows = [
            {
                "workflow_id": t.get("id", ""),
                "name": t.get("name", ""),
                "description": t.get("description", ""),
                "category": t.get("category", ""),
            }
            for t in TemplateManager().list_templates()
            if t.get("workflow")
        ]
        return {"workflows": workflows, "count": len(workflows)}

    async def _handle_cowork_dispatch(self, params: Dict[str, Any]) -> Dict[str, Any]:
        import uuid as _uuid

        from ..engine import Workflow
        from ..templates import TemplateManager

        # V2.2.1 execution-gateway: commercial (production) dispatch is not a
        # plain workflow start — it must go through execution.start, which
        # persists correlation BEFORE any downstream execution.
        if params.get("production") is not None:
            return {
                "error": "commercial dispatch must use execution.start (correlation registry)",
                "code": "production_use_execution_start",
            }
        workflow_id = str(params.get("workflow_id", ""))
        tpl_params = params.get("params")
        if tpl_params is None:
            tpl_params = {}
        if not isinstance(tpl_params, dict):
            return {"error": "params must be a JSON object", "code": "bad_request"}
        trace_context = params.get("trace_context")
        if trace_context is not None and not isinstance(trace_context, dict):
            return {"error": "trace_context must be a JSON object", "code": "bad_request"}
        trace_context = dict(trace_context or {})
        if len(json.dumps(trace_context, ensure_ascii=False)) > 8192:
            return {"error": "trace_context exceeds the 8KB cap", "code": "bad_request"}
        if tpl_params.get("trace_context") is not None and not isinstance(tpl_params["trace_context"], dict):
            return {"error": "params.trace_context must be a JSON object", "code": "bad_request"}
        tpl = TemplateManager().get_template(workflow_id)
        if tpl is None or not tpl.get("workflow"):
            return {"error": f"workflow_id not registered: {workflow_id}", "code": "unknown_workflow"}
        param_values = dict(tpl_params)
        if trace_context:
            param_values["trace_context"] = trace_context
        try:
            wf = TemplateManager().template_to_workflow(workflow_id, param_values=param_values)
            errors = wf.validate()
        except Exception as e:
            logger.error("cowork.dispatch assembly failed workflow=%s: %s", workflow_id, e)
            return {"error": str(e), "code": "invalid_workflow"}
        if errors:
            return {"error": "; ".join(errors), "code": "invalid_workflow"}
        assembled = wf.to_dict() if isinstance(wf, Workflow) else wf
        if "${param." in json.dumps(assembled, ensure_ascii=False):
            return {"error": "required template params missing (${param.*} unresolved)", "code": "params_missing"}
        from ..nodes.ecosystem.team_node import LOCAL_STUDIO_REQUIRED, has_local_studio_access, managed_studio_nodes

        if managed_studio_nodes(wf) and not has_local_studio_access():
            logger.warning("Untrusted Desk team workflow dispatch rejected workflow=%s", workflow_id)
            return {"error": LOCAL_STUDIO_REQUIRED, "code": "managed_studio_requires_local"}
        trace_id = str(params.get("trace_id", "") or "")
        if not re.fullmatch(r"[A-Za-z0-9._-]{1,64}", trace_id or ""):
            trace_id = _uuid.uuid4().hex
        message_input = {"trace_id": trace_id}
        if trace_context:
            message_input["trace_context"] = trace_context
        started = self._get_dispatch_registry().start(
            assembled,
            workflow_id=workflow_id,
            workflow_name=str(tpl.get("name", workflow_id)),
            message_input=message_input,
            source="cowork-dispatch",
            labels={"kind": workflow_id},
            trace_id=trace_id,
            trace_context=trace_context,
        )
        # issue #827 review: the desk process owns its own RunRegistry — the web plane's SSE endpoint
        # would never emit frames for a desk-local run, so we do NOT return a dead events_url here.
        # Desk consumers poll cowork.run.status (self-consistent surface, spec R1).
        started["status_method"] = "cowork.run.status"
        logger.info(f"cowork.dispatch: workflow_id={workflow_id} run_id={started.get('run_id')} trace_id={trace_id}")
        return started

    async def _handle_cowork_run_status(self, params: Dict[str, Any]) -> Dict[str, Any]:
        run_id = str(params.get("run_id", ""))
        if not run_id:
            return {"error": "run_id is required", "code": "bad_request"}
        record = self._get_dispatch_registry().get(run_id)
        if not record:
            return {"error": f"run not found: {run_id}", "code": "run_not_found"}
        deck_state = await self._deck_state_for_run(run_id)
        return {
            "run_id": run_id,
            "status": record.get("status", ""),
            "workflow_id": record.get("workflow_id", ""),
            "trace_id": record.get("trace_id", ""),
            "trace_context": dict(record.get("trace_context") or {}),
            "deck_state": deck_state,
        }

    async def _deck_state_for_run(self, run_id: str) -> str:
        # issue #827: deck JobState surface for deck-backed runs — latest state file for this run_id, empty when the run is not a deck pipeline
        import pathlib

        base = (
            pathlib.Path(os.environ.get("FUSION_COWORK_WEB_DIR", ""))
            if os.environ.get("FUSION_COWORK_WEB_DIR")
            else pathlib.Path.home() / ".fusion-cowork" / "web"
        )
        deck_dir = base / "deck_states"
        try:
            # issue #827 review: prefix filter instead of f-string glob — run_id with glob metachars must not match other runs' state files
            candidates = sorted(
                (p for p in deck_dir.glob("*.json") if p.name.startswith(run_id + "_")),
                key=lambda p: p.stat().st_mtime,
                reverse=True,
            )
        except OSError:
            return ""
        if not candidates:
            return ""
        try:
            data = json.loads(candidates[0].read_text(encoding="utf-8"))
            return str(data.get("state", ""))
        except (OSError, ValueError) as e:
            logger.warning("cowork.run.status deck_state read failed run=%s: %s", run_id, e)
            return ""

    # ── Artifact permission handlers ──

    def _get_artifact_svc(self):
        from ..space.artifact import SpaceArtifactService
        from ..space.permission import SpacePermission

        if not self._space_store:
            # i18n: user-facing
            return None, "space_store 未初始化"
        perm = SpacePermission(self._space_store)
        return SpaceArtifactService(self._space_store, perm), None

    async def _handle_space_artifact_create(self, params: Dict[str, Any]) -> Dict[str, Any]:
        svc, err = self._get_artifact_svc()
        if err:
            return {"error": err}
        space_id = params.get("space_id", "")
        user_id = params.get("user_id", "") or params.get("owner_id", "")
        if not space_id:
            # i18n: user-facing
            return {"error": "space_id 必填"}
        if not user_id:
            sp = await self._space_store.get_space(space_id) if self._space_store else None
            user_id = sp.owner_id if sp else "local_user"
        try:
            result = await svc.create_artifact(
                space_id=space_id,
                owner_user_id=user_id,
                name=params.get("name", ""),
                artifact_type=params.get("artifact_type", "document"),
                content=params.get("content", ""),
                metadata=params.get("metadata"),
            )
            return {"artifact": result}
        except PermissionError as e:
            return self._internal_error(e)

    async def _handle_space_artifact_get(self, params: Dict[str, Any]) -> Dict[str, Any]:
        svc, err = self._get_artifact_svc()
        if err:
            return {"error": err}
        space_id = params.get("space_id", "")
        artifact_id = params.get("artifact_id", "")
        user_id = params.get("user_id", "")
        if not all([space_id, artifact_id]):
            # i18n: user-facing
            return {"error": "space_id, artifact_id 必填"}
        if not user_id:
            sp = await self._space_store.get_space(space_id) if self._space_store else None
            user_id = sp.owner_id if sp else "local_user"
        try:
            art = await svc.get_artifact(space_id, artifact_id, user_id)
            if not art:
                # i18n: user-facing
                return {"error": f"Artifact {artifact_id} 不存在"}
            return {"artifact": art}
        except PermissionError as e:
            return {"error": str(e)}

    async def _handle_space_artifact_update(self, params: Dict[str, Any]) -> Dict[str, Any]:
        svc, err = self._get_artifact_svc()
        if err:
            return {"error": err}
        space_id = params.get("space_id", "")
        artifact_id = params.get("artifact_id", "")
        user_id = params.get("user_id", "")
        if not all([space_id, artifact_id]):
            # i18n: user-facing
            return {"error": "space_id, artifact_id 必填"}
        if not user_id:
            sp = await self._space_store.get_space(space_id) if self._space_store else None
            user_id = sp.owner_id if sp else "local_user"
        try:
            result = await svc.update_artifact(
                space_id=space_id,
                artifact_id=artifact_id,
                user_id=user_id,
                content=params.get("content", ""),
                name=params.get("name", ""),
                metadata=params.get("metadata"),
            )
            return {"artifact": result}
        except (PermissionError, ValueError) as e:
            return {"error": str(e)}

    async def _handle_space_artifact_share(self, params: Dict[str, Any]) -> Dict[str, Any]:
        svc, err = self._get_artifact_svc()
        if err:
            return {"error": err}
        space_id = params.get("space_id", "")
        artifact_id = params.get("artifact_id", "")
        user_id = params.get("user_id", "")
        if not all([space_id, artifact_id]):
            # i18n: user-facing
            return {"error": "space_id, artifact_id 必填"}
        if not user_id:
            sp = await self._space_store.get_space(space_id) if self._space_store else None
            user_id = sp.owner_id if sp else "local_user"
        try:
            result = await svc.share_artifact(space_id, artifact_id, user_id)
            return result
        except (PermissionError, ValueError) as e:
            return {"error": str(e)}

    async def _handle_space_artifact_transfer(self, params: Dict[str, Any]) -> Dict[str, Any]:
        svc, err = self._get_artifact_svc()
        if err:
            return {"error": err}
        space_id = params.get("space_id", "")
        artifact_id = params.get("artifact_id", "")
        from_user = params.get("__principal__", "local_user")
        to_user = params.get("to_user_id", "")
        if not all([space_id, artifact_id, from_user, to_user]):
            # i18n: user-facing
            return {"error": "space_id, artifact_id, to_user_id 必填"}
        try:
            result = await svc.transfer_ownership(space_id, artifact_id, from_user, to_user)
            return result
        except (PermissionError, ValueError) as e:
            return {"error": str(e)}

    async def _handle_space_artifact_list(self, params: Dict[str, Any]) -> Dict[str, Any]:
        svc, err = self._get_artifact_svc()
        if err:
            return {"error": err}
        space_id = params.get("space_id", "")
        user_id = params.get("user_id", "")
        if not space_id:
            # i18n: user-facing
            return {"error": "space_id 必填"}
        if not user_id:
            sp = await self._space_store.get_space(space_id) if self._space_store else None
            user_id = sp.owner_id if sp else "local_user"
        try:
            artifacts = await svc.list_artifacts(
                space_id,
                user_id,
                params.get("artifact_type", ""),
            )
            return {"artifacts": artifacts}
        except PermissionError as e:
            return {"error": str(e)}

    async def _handle_space_artifact_delete(self, params: Dict[str, Any]) -> Dict[str, Any]:
        svc, err = self._get_artifact_svc()
        if err:
            return {"error": err}
        space_id = params.get("space_id", "")
        artifact_id = params.get("artifact_id", "")
        user_id = params.get("user_id", "")
        if not all([space_id, artifact_id]):
            # i18n: user-facing
            return {"error": "space_id, artifact_id 必填"}
        if not user_id:
            sp = await self._space_store.get_space(space_id) if self._space_store else None
            user_id = sp.owner_id if sp else "local_user"
        removed = await svc.delete_artifact(space_id, artifact_id, user_id)
        return {"deleted": removed}

    # ── Sidebar module handlers ──

    def _get_module_registry(self):
        from ..space.fsb import ModuleRegistry

        if not self._space_store:
            # i18n: user-facing
            return None, "space_store 未初始化"
        return ModuleRegistry(self._space_store), None

    async def _handle_module_register(self, params: Dict[str, Any]) -> Dict[str, Any]:
        reg, err = self._get_module_registry()
        if err:
            return {"error": err}
        module_id = params.get("id", "")
        name = params.get("name", "")
        if not module_id or not name:
            # i18n: user-facing
            return {"error": "id 和 name 必填"}
        result = await reg.register_module(
            module_id=module_id,
            name=name,
            icon=params.get("icon", ""),
            route_path=params.get("route_path", ""),
            enabled=params.get("enabled", True),
            metadata=params.get("metadata"),
        )
        return {"module": result}

    async def _handle_module_list(self, params: Dict[str, Any]) -> Dict[str, Any]:
        reg, err = self._get_module_registry()
        if err:
            return {"error": err}
        modules = await reg.list_modules(enabled_only=params.get("enabled_only", False))
        return {"modules": modules}

    async def _handle_module_enable(self, params: Dict[str, Any]) -> Dict[str, Any]:
        reg, err = self._get_module_registry()
        if err:
            return {"error": err}
        module_id = params.get("id", "")
        if not module_id:
            # i18n: user-facing
            return {"error": "id 必填"}
        await reg.enable_module(module_id)
        return {"enabled": True}

    async def _handle_module_disable(self, params: Dict[str, Any]) -> Dict[str, Any]:
        reg, err = self._get_module_registry()
        if err:
            return {"error": err}
        module_id = params.get("id", "")
        if not module_id:
            # i18n: user-facing
            return {"error": "id 必填"}
        await reg.disable_module(module_id)
        return {"disabled": True}

    # ── Notification push handlers ──

    def _get_notification_svc(self):
        from ..space.fsb import NotificationService

        if not self._space_store:
            # i18n: user-facing
            return None, "space_store 未初始化"
        return NotificationService(self._space_store), None

    async def _handle_notification_push(self, params: Dict[str, Any]) -> Dict[str, Any]:
        svc, err = self._get_notification_svc()
        if err:
            return {"error": err}
        space_id = params.get("space_id", "") or ""
        user_id = params.get("user_id", "") or "local_user"
        title = params.get("title", "")
        if not title:
            # i18n: user-facing
            return {"error": "title 必填"}
        result = await svc.push_notification(
            space_id=space_id,
            user_id=user_id,
            notification_type=params.get("type", "approval"),
            title=title,
            content=params.get("content", ""),
            metadata=params.get("metadata"),
        )
        return {"notification": result}

    async def _handle_notification_list(self, params: Dict[str, Any]) -> Dict[str, Any]:
        svc, err = self._get_notification_svc()
        if err:
            return {"error": err}
        user_id = params.get("user_id", "") or "local_user"
        notifications = await svc.list_notifications(
            user_id,
            unread_only=params.get("unread_only", False),
        )
        return {"notifications": notifications}

    async def _handle_notification_mark_read(self, params: Dict[str, Any]) -> Dict[str, Any]:
        svc, err = self._get_notification_svc()
        if err:
            return {"error": err}
        notif_id = params.get("id", "") or params.get("notification_id", "")
        if not notif_id:
            # i18n: user-facing
            return {"error": "id 或 notification_id 必填"}
        await svc.mark_read(notif_id)
        return {"read": True}

    # ── Agent Update ──

    async def _handle_space_agent_update(self, params: Dict[str, Any]) -> Dict[str, Any]:
        if not self._space_store:
            # i18n: user-facing
            return {"error": "SpaceStore 未配置"}
        space_id = params.get("space_id", "")
        agent_id = params.get("agent_id", "")
        if not space_id or not agent_id:
            # i18n: user-facing
            return {"error": "space_id 和 agent_id 必填"}
        update_fields = {}
        for key in ("name", "system_prompt", "enable_rag", "config", "agent_type"):
            if key in params:
                update_fields[key] = params[key]
        model = params.get("model")
        if model:
            config = update_fields.get("config", {})
            if isinstance(config, str):
                import json as _json

                try:
                    config = _json.loads(config)
                except Exception:
                    config = {}
            config["model"] = model
            update_fields["config"] = config
        permission = params.get("permission")
        if permission:
            config = update_fields.get("config", {})
            if isinstance(config, str):
                import json as _json

                try:
                    config = _json.loads(config)
                except Exception:
                    config = {}
            config["permission"] = permission
            update_fields["config"] = config
        capabilities = params.get("capabilities")
        if capabilities:
            config = update_fields.get("config", {})
            if isinstance(config, str):
                import json as _json

                try:
                    config = _json.loads(config)
                except Exception:
                    config = {}
            config["capabilities"] = capabilities
            update_fields["config"] = config
        if not update_fields:
            # i18n: user-facing
            return {"error": "无更新字段"}
        try:
            ok = await self._space_store.update_agent(space_id, agent_id, **update_fields)
            return {"agent_id": agent_id, "updated": ok}
        except Exception as e:
            logger.error(f"agent.update failed: {e}")
            return self._internal_error(e)

    # ── Snapshot ──

    async def _handle_space_snapshot_list(self, params: Dict[str, Any]) -> Dict[str, Any]:
        if not self._space_store:
            # i18n: user-facing
            return {"error": "SpaceStore 未配置"}
        space_id = params.get("space_id", "")
        try:
            snapshots = await self._space_store.list_snapshots(space_id)
            return {"snapshots": [s.to_dict() for s in snapshots]}
        except Exception as e:
            return self._internal_error(e)

    async def _handle_space_snapshot_create(self, params: Dict[str, Any]) -> Dict[str, Any]:
        if not self._space_store:
            # i18n: user-facing
            return {"error": "SpaceStore 未配置"}
        from fusion_cowork.space.models import SpaceSnapshot

        space_id = params.get("space_id", "")
        name = params.get("name", "")
        operator_id = params.get("operator_id", "")
        if not operator_id:
            sp = await self._space_store.get_space(space_id) if self._space_store else None
            operator_id = sp.owner_id if sp else "local_user"
        try:
            msgs = await self._space_store.get_messages(space_id, limit=1000)
            agents = await self._space_store.list_agents(space_id)
            snapshot = SpaceSnapshot(
                space_id=space_id,
                name=name or f"snapshot_{datetime.now().strftime('%Y%m%d_%H%M%S')}",
                messages_count=len(msgs),
                agents_count=len(agents),
                snapshot_data={
                    "messages": [m.to_dict() for m in msgs],
                    "agents": agents,
                },
                created_by=operator_id,
            )
            result = await self._space_store.create_snapshot(snapshot)
            return result.to_dict()
        except Exception as e:
            logger.error(f"snapshot.create failed: {e}")
            return self._internal_error(e)

    async def _handle_space_snapshot_clone(self, params: Dict[str, Any]) -> Dict[str, Any]:
        if not self._space_store:
            # i18n: user-facing
            return {"error": "SpaceStore 未配置"}
        space_id = params.get("space_id", "")
        snapshot_id = params.get("snapshot_id", "")
        new_name = params.get("name", "")
        operator_id = params.get("operator_id", "")
        try:
            src = await self._space_store.get_snapshot(space_id, snapshot_id)
            if not src:
                # i18n: user-facing
                return {"error": f"快照 {snapshot_id} 不存在"}
            if not operator_id:
                sp = await self._space_store.get_space(space_id)
                operator_id = sp.owner_id if sp else "local_user"
            from fusion_cowork.space.models import Space, SpaceMessage

            clone_space = Space(
                # i18n: user-facing
                name=new_name or f"{src.name} - 克隆空间",
                # i18n: user-facing
                description=f"由快照 {snapshot_id} 克隆",
                owner_id=operator_id,
            )
            clone_space = await self._space_store.create_space(clone_space)
            new_space_id = clone_space.id
            logger.info(f"snapshot.clone new space: {new_space_id} (source snapshot={snapshot_id})")

            restored_msgs = 0
            for msg_data in src.snapshot_data.get("messages", []):
                m = SpaceMessage.from_dict(msg_data)
                m.id = ""
                m.space_id = new_space_id
                await self._space_store.add_message(m)
                restored_msgs += 1

            restored_agents = 0
            for agent_data in src.snapshot_data.get("agents", []):
                agent_data = dict(agent_data)
                agent_data.pop("id", None)
                agent_data.pop("created_at", None)
                agent_data["space_id"] = new_space_id
                agent_data["created_by"] = operator_id
                await self._space_store.add_agent(agent_data)
                restored_agents += 1

            return {
                "cloned": True,
                "new_space_id": new_space_id,
                "source_snapshot_id": snapshot_id,
                "messages_restored": restored_msgs,
                "agents_restored": restored_agents,
            }
        except Exception as e:
            logger.error(f"snapshot.clone failed: {e}")
            return self._internal_error(e)

    async def _handle_space_snapshot_restore(self, params: Dict[str, Any]) -> Dict[str, Any]:
        if not self._space_store:
            # i18n: user-facing
            return {"error": "SpaceStore 未配置"}
        space_id = params.get("space_id", "")
        snapshot_id = params.get("snapshot_id", "")
        try:
            snap = await self._space_store.get_snapshot(space_id, snapshot_id)
            if not snap:
                # i18n: user-facing
                return {"error": f"快照 {snapshot_id} 不存在"}
            restored = 0
            for msg_data in snap.snapshot_data.get("messages", []):
                from fusion_cowork.space.models import SpaceMessage

                m = SpaceMessage.from_dict(msg_data)
                m.id = ""  # let store generate new id
                m.space_id = space_id
                await self._space_store.add_message(m)
                restored += 1
            logger.info(f"snapshot.restore space={space_id} msgs={restored}")
            return {"restored": restored, "snapshot_id": snapshot_id}
        except Exception as e:
            logger.error(f"snapshot.restore failed: {e}")
            return self._internal_error(e)

    async def _handle_space_snapshot_delete(self, params: Dict[str, Any]) -> Dict[str, Any]:
        if not self._space_store:
            # i18n: user-facing
            return {"error": "SpaceStore 未配置"}
        space_id = params.get("space_id", "")
        snapshot_id = params.get("snapshot_id", "")
        try:
            ok = await self._space_store.delete_snapshot(space_id, snapshot_id)
            return {"deleted": ok, "snapshot_id": snapshot_id}
        except Exception as e:
            return self._internal_error(e)

    # ── Chat Stream ──

    async def _handle_space_chat_stream(self, params: Dict[str, Any]) -> Dict[str, Any]:
        if not self._space_store:
            # i18n: user-facing
            return {"error": "SpaceStore 未配置"}
        from fusion_cowork.space import SpaceChatService, SpacePermission

        perm = SpacePermission(self._space_store)
        mlx = self._get_mlx_client()
        chat_svc = SpaceChatService(self._space_store, mlx, perm)
        space_id = params.get("space_id", "")
        user_id = params.get("user_id", "")
        if not user_id:
            sp = await self._space_store.get_space(space_id) if self._space_store else None
            user_id = sp.owner_id if sp else "local_user"
        content = params.get("content", "")
        agent_id = params.get("agent_id", "")
        model = params.get("model", "")
        try:
            chunks = []
            async for chunk in chat_svc.stream_message(
                space_id,
                user_id,
                content,
                agent_id,
                model=model,
            ):
                chunks.append(chunk)
            full = "".join(chunks)
            return {"content": full, "chunk_count": len(chunks)}
        except PermissionError as e:
            return {"error": str(e)}

    # ── Comments ──

    async def _handle_space_comment_create(self, params: Dict[str, Any]) -> Dict[str, Any]:
        if not self._space_store:
            # i18n: user-facing
            return {"error": "SpaceStore 未配置"}
        message_id = params.get("message_id", "")
        author_id = params.get("author_id", "") or "local_user"
        author_name = params.get("author_name", "") or author_id
        content = params.get("content", "")
        space_id = params.get("space_id", "")
        thread_id = params.get("thread_id", "")
        if not message_id or not content:
            # i18n: user-facing
            return {"error": "message_id 和 content 必填"}
        try:
            comment_id = await self._space_store.add_comment(
                message_id,
                author_id,
                author_name,
                content,
                space_id=space_id,
                thread_id=thread_id,
            )
            return {"comment_id": comment_id}
        except Exception as e:
            return self._internal_error(e)

    async def _handle_space_comment_list(self, params: Dict[str, Any]) -> Dict[str, Any]:
        if not self._space_store:
            # i18n: user-facing
            return {"error": "SpaceStore 未配置"}
        message_id = params.get("message_id", "")
        try:
            comments = await self._space_store.list_comments(message_id)
            return {"comments": comments}
        except Exception as e:
            return self._internal_error(e)

    # ── Space Workflow ──

    async def _handle_space_workflow_list(self, params: Dict[str, Any]) -> Dict[str, Any]:
        svc, err = self._get_artifact_svc()
        if err:
            return {"error": err}
        space_id = params.get("space_id", "")
        user_id = params.get("operator_id", "") or params.get("user_id", "")
        if not space_id:
            # i18n: user-facing
            return {"error": "space_id 必填"}
        if not user_id:
            sp = await self._space_store.get_space(space_id) if self._space_store else None
            user_id = sp.owner_id if sp else "local_user"
        try:
            artifacts = await svc.list_artifacts(space_id, user_id, "workflow")
            return {"workflows": artifacts}
        except PermissionError as e:
            return {"error": str(e)}
        except Exception as e:
            logger.error(f"workflow.list failed: {e}")
            return self._internal_error(e)

    async def _handle_space_workflow_create(self, params: Dict[str, Any]) -> Dict[str, Any]:
        svc, err = self._get_artifact_svc()
        if err:
            return {"error": err}
        space_id = params.get("space_id", "")
        name = params.get("name", "")
        nodes = params.get("nodes", [])
        edges = params.get("edges", [])
        operator_id = params.get("operator_id", "")
        if not space_id:
            # i18n: user-facing
            return {"error": "space_id 必填"}
        if not operator_id:
            sp = await self._space_store.get_space(space_id) if self._space_store else None
            operator_id = sp.owner_id if sp else "local_user"
        try:
            result = await svc.create_artifact(
                space_id=space_id,
                owner_user_id=operator_id,
                name=name,
                artifact_type="workflow",
                content=json.dumps({"nodes": nodes, "edges": edges}, ensure_ascii=False),
            )
            return {"artifact_id": result.get("id", ""), "name": name}
        except PermissionError as e:
            return {"error": str(e)}
        except Exception as e:
            logger.error(f"workflow.create failed: {e}")
            return self._internal_error(e)

    async def _handle_space_workflow_run(self, params: Dict[str, Any]) -> Dict[str, Any]:
        svc, err = self._get_artifact_svc()
        if err:
            return {"error": err}
        space_id = params.get("space_id", "")
        artifact_id = params.get("artifact_id", "") or params.get("workflow_id", "")
        operator_id = params.get("operator_id", "") or params.get("user_id", "")
        inputs = params.get("inputs", {})
        if not all([space_id, artifact_id]):
            # i18n: user-facing
            return {"error": "space_id, artifact_id 必填"}
        if not operator_id:
            sp = await self._space_store.get_space(space_id) if self._space_store else None
            operator_id = sp.owner_id if sp else "local_user"
        try:
            artifact = await svc.get_artifact(space_id, artifact_id, operator_id)
            if not artifact:
                # i18n: user-facing
                return {"error": f"工作流 {artifact_id} 不存在"}
            wf_data = json.loads(artifact.get("content", "{}"))
            wf_data.setdefault("name", artifact.get("name", "workflow"))
            from ..engine.workflow import Workflow

            wf = Workflow.from_dict(wf_data)
            engine = self._get_engine()
            result = await engine.execute(wf, initial_input=inputs)
            status_val = getattr(result, "status", "completed")
            status_str = status_val.value if hasattr(status_val, "value") else str(status_val)
            return {
                "execution_id": getattr(result, "id", ""),
                "status": status_str,
                "error": getattr(result, "error", None),
                "result_summary": getattr(result, "result_summary", ""),
                "steps": [s.to_dict() for s in getattr(result, "steps", []) if hasattr(s, "to_dict")],
            }
        except PermissionError as e:
            return {"error": str(e)}
        except Exception as e:
            logger.error(f"workflow.run failed: {e}")
            return self._internal_error(e)

    # ── Discovery ──

    async def _handle_space_discovery_scan(self, params: Dict[str, Any]) -> Dict[str, Any]:
        logger.info("discovery.scan: Bonjour scan not yet implemented")
        return {"peers": [], "message": "Bonjour scan not yet available"}

    # ── Desktop Sharing ──

    async def _handle_space_desktop_share(self, params: Dict[str, Any]) -> Dict[str, Any]:
        space_id = params.get("space_id", "")
        enable = params.get("enable", True)
        role = params.get("role", "presenter")
        logger.info(f"desktop.share space={space_id} enable={enable} role={role}")
        return {"status": "not_implemented", "message": "Desktop sharing not yet available"}

    async def _handle_space_desktop_control(self, params: Dict[str, Any]) -> Dict[str, Any]:
        space_id = params.get("space_id", "")
        action = params.get("action", "")
        logger.info(f"desktop.control space={space_id} action={action}")
        return {"status": "not_implemented", "message": "Desktop control not yet available"}

    # ── Session Snapshots ──

    async def _handle_session_snapshot_list(self, params: Dict[str, Any]) -> Dict[str, Any]:
        if not self._space_store:
            # i18n: user-facing
            return {"error": "SpaceStore 未配置"}
        space_id = params.get("space_id", "")
        session_id = params.get("session_id", "")
        try:
            snapshots = await self._space_store.list_snapshots(space_id)
            session_snaps = [s for s in snapshots if s.snapshot_data.get("session_id") == session_id]
            return {"snapshots": [s.to_dict() for s in session_snaps]}
        except Exception as e:
            return self._internal_error(e)

    async def _handle_session_snapshot_create(self, params: Dict[str, Any]) -> Dict[str, Any]:
        if not self._space_store:
            # i18n: user-facing
            return {"error": "SpaceStore 未配置"}
        from fusion_cowork.space.models import SpaceSnapshot

        space_id = params.get("space_id", "")
        session_id = params.get("session_id", "")
        label = params.get("label", "")
        operator_id = params.get("operator_id", "")
        if not operator_id:
            sp = await self._space_store.get_space(space_id) if self._space_store else None
            operator_id = sp.owner_id if sp else "local_user"
        try:
            snapshot = SpaceSnapshot(
                space_id=space_id,
                name=label or f"session_snap_{session_id[:8]}",
                snapshot_data={"session_id": session_id, "steps": []},
                created_by=operator_id,
            )
            result = await self._space_store.create_snapshot(snapshot)
            return result.to_dict()
        except Exception as e:
            logger.error(f"session.snapshot_create failed: {e}")
            return self._internal_error(e)

    async def _handle_session_snapshot_restore(self, params: Dict[str, Any]) -> Dict[str, Any]:
        if not self._space_store:
            # i18n: user-facing
            return {"error": "SpaceStore 未配置"}
        space_id = params.get("space_id", "")
        session_id = params.get("session_id", "")
        snapshot_id = params.get("snapshot_id", "")
        try:
            snap = await self._space_store.get_snapshot(space_id, snapshot_id)
            if not snap:
                # i18n: user-facing
                return {"error": f"快照 {snapshot_id} 不存在"}
            return {"restored": True, "snapshot_id": snapshot_id, "session_id": session_id}
        except Exception as e:
            return self._internal_error(e)

    async def _handle_session_snapshot_fork(self, params: Dict[str, Any]) -> Dict[str, Any]:
        if not self._space_store:
            # i18n: user-facing
            return {"error": "SpaceStore 未配置"}
        space_id = params.get("space_id", "")
        snapshot_id = params.get("snapshot_id", "")
        try:
            src = await self._space_store.get_snapshot(space_id, snapshot_id)
            if not src:
                # i18n: user-facing
                return {"error": f"快照 {snapshot_id} 不存在"}
            from fusion_cowork.space.models import SpaceSnapshot

            fork = SpaceSnapshot(
                space_id=space_id,
                name=f"{src.name} (fork)",
                snapshot_data=src.snapshot_data,
                created_by=params.get("operator_id", "local_user"),
            )
            result = await self._space_store.create_snapshot(fork)
            return result.to_dict()
        except Exception as e:
            logger.error(f"session.snapshot_fork failed: {e}")
            return self._internal_error(e)

    async def _handle_session_snapshot_delete(self, params: Dict[str, Any]) -> Dict[str, Any]:
        if not self._space_store:
            # i18n: user-facing
            return {"error": "SpaceStore 未配置"}
        space_id = params.get("space_id", "")
        snapshot_id = params.get("snapshot_id", "")
        try:
            ok = await self._space_store.delete_snapshot(space_id, snapshot_id)
            return {"deleted": ok, "snapshot_id": snapshot_id}
        except Exception as e:
            return self._internal_error(e)

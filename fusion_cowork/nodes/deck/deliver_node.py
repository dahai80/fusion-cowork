# issue #823: exact-revision PPTX delivery into the run artifact workspace.
from __future__ import annotations

import logging
import re
from typing import Any

import httpx

from fusion_cowork.deck_pipeline.adapters.office_http import OfficeHttpAdapter
from fusion_cowork.deck_pipeline.adapters.run_state_store import CoworkRunStateStore
from fusion_cowork.deck_pipeline.orchestrator import DeckOrchestrator
from fusion_cowork.deck_pipeline.state import DeckJobState, JobState, RevisionMismatchError
from fusion_cowork.engine.node import BaseNode, NodeCategory, NodeResult, NodeStatus, register_node
from fusion_cowork.engine.workspace import current_workspace, workspace_dir

from ._base import office_url

logger = logging.getLogger(__name__)


def _filename(title: str, suffix: str) -> str:
    cleaned = re.sub(r'[<>:"/\\|?*\x00-\x1f]+', "-", title).strip(" .-")
    return f"{cleaned[:120] or 'deck'}{suffix}"


def _restore_operations(current_ast: dict[str, Any], best_ast: dict[str, Any]) -> list[dict[str, Any]]:
    current_slides = list(current_ast.get("slides", []))
    best_slides = list(best_ast.get("slides", []))
    current_by_id = {slide.get("slide_id"): slide for slide in current_slides}
    best_by_id = {slide.get("slide_id"): slide for slide in best_slides}
    operations: list[dict[str, Any]] = [
        {"op": "delete_slide", "slide_id": slide_id} for slide_id in current_by_id if slide_id not in best_by_id
    ]
    for index, slide in enumerate(best_slides):
        slide_id = slide.get("slide_id")
        if slide_id not in current_by_id:
            anchor = best_slides[index - 1]["slide_id"] if index else ""
            if not anchor:
                raise ValueError("cannot restore a new first slide with supported deck patch operations")
            operations.append({"op": "insert_after", "target_slide_id": anchor, "slide": slide})
        elif current_by_id[slide_id] != slide:
            operations.append({"op": "replace_slide", "slide_id": slide_id, "slide": slide})
    best_ids = [slide.get("slide_id") for slide in best_slides]
    operations.append({"op": "reorder_slides", "slide_ids": best_ids})
    return operations


@register_node
class DeckDeliverNode(BaseNode):
    name = "deck_deliver"
    display_name = "Deck deliver"
    category = NodeCategory.FUSION_ECOSYSTEM
    description = "Download the exact best deck revision into run artifacts"
    icon = "deck"
    default_label = "Deck deliver"

    async def execute(self, inputs: dict[str, Any]) -> NodeResult:
        params = {**(self.config.params or {}), **inputs}
        raw_state = params.get("deck_state")
        if not isinstance(raw_state, dict):
            return NodeResult(status=NodeStatus.FAILED, error="deck_state is required")
        try:
            state = DeckJobState(**raw_state)
        except Exception as exc:
            return NodeResult(status=NodeStatus.FAILED, error=f"invalid deck_state: {exc}")
        run_id = str(params.get("run_id") or state.job_id)
        title = str(params.get("task_title") or state.user_prompt)
        workspace = current_workspace() or workspace_dir(run_id)
        artifacts = workspace / "artifacts"
        artifacts.mkdir(parents=True, exist_ok=True)
        store = CoworkRunStateStore(run_id=run_id)
        office = OfficeHttpAdapter(
            base_url=office_url(params), trace_id=state.trace_id, tenant_id=state.tenant_id, owner_id=state.owner_id
        )
        try:
            if state.state == JobState.FAILED_SAFE or state.best_revision is None:
                state.state = JobState.FAILED_SAFE
                fallback = DeckOrchestrator._render_l4_fallback_markdown(state)
                path = artifacts / _filename(title, ".md")
                path.write_text(fallback, encoding="utf-8")
                await store.save(state)
                logger.error(f"deck delivery failed safely: job={state.job_id} artifact={path}")
                return NodeResult(
                    status=NodeStatus.FAILED,
                    error="deck pipeline reached FAILED_SAFE; no PPTX was delivered",
                    data={
                        "deck_state": state.model_dump(mode="json"),
                        "job_id": state.job_id,
                        "file_path": str(path),
                        "fallback_markdown": fallback,
                        "delivered": False,
                    },
                )
            best = state.best_revision
            revision = best.revision
            restored_hwm = False
            try:
                content = await office.download_artifact(state.deck_id or "", revision=revision)
            except httpx.HTTPStatusError as exc:
                if exc.response.status_code != 404 or best.ast is None:
                    raise
                revision = await self._restore_best_revision(office, state)
                restored_hwm = True
                content = await office.download_artifact(state.deck_id or "", revision=revision)
            if not content.startswith(b"PK\x03\x04"):
                raise ValueError("office artifact is not a PPTX zip package")
            if (
                not restored_hwm
                and "L3_ROLLED_BACK_TO_HWM" not in state.degradation_flags
                and revision != state.current_revision
            ):
                state.degradation_flags.append("L3_ROLLED_BACK_TO_HWM")
            await store.save(state)
            path = artifacts / _filename(title, ".pptx")
            path.write_bytes(content)
            logger.info(f"deck delivered: job={state.job_id} revision={revision} bytes={len(content)} path={path}")
            return NodeResult(
                status=NodeStatus.SUCCESS,
                data={
                    "deck_state": state.model_dump(mode="json"),
                    "job_id": state.job_id,
                    "deck_id": state.deck_id or "",
                    "file_path": str(path),
                    "size_bytes": len(content),
                    "revision": revision,
                    "delivered": True,
                    "degradation_flags": state.degradation_flags,
                },
                summary=f"deck delivered revision {revision} ({len(content)} bytes)",
            )
        except Exception as exc:
            logger.error(f"deck delivery failed: job={state.job_id} error={exc}")
            return NodeResult(
                status=NodeStatus.FAILED,
                error=f"deck delivery failed: {exc}",
                data={"deck_state": state.model_dump(mode="json"), "job_id": state.job_id, "delivered": False},
            )
        finally:
            await office.aclose()

    async def _restore_best_revision(self, office: OfficeHttpAdapter, state: DeckJobState) -> int:
        assert state.best_revision is not None and state.best_revision.ast is not None
        assert state.current_ast is not None
        operations = _restore_operations(state.current_ast, state.best_revision.ast)
        if not operations:
            raise ValueError("HWM artifact is missing and its AST cannot restore a different revision")
        for attempt in range(3):
            try:
                response = await office.patch_slide(
                    job_id=state.job_id,
                    deck_id=state.deck_id or "",
                    expected_revision=state.current_revision,
                    operations=operations,
                    rerender_affected=False,
                )
                break
            except RevisionMismatchError as exc:
                state.current_revision = exc.latest_revision
                logger.warning(
                    f"deck HWM restore conflict: job={state.job_id} attempt={attempt + 1} latest={exc.latest_revision}"
                )
                if attempt == 2:
                    raise
        state.current_ast = DeckOrchestrator.apply_ast_operations(state.current_ast, operations)
        state.current_revision = int(response["new_revision"])
        state.current_pptx_uri = response.get("artifact", {}).get("pptx_uri")
        if "L3_ROLLED_BACK_TO_HWM" not in state.degradation_flags:
            state.degradation_flags.append("L3_ROLLED_BACK_TO_HWM")
        return state.current_revision

    def get_params_schema(self) -> dict[str, Any]:
        return {
            "type": "object",
            "properties": {
                "office_api_url": {"type": "string", "default": ""},
                "task_title": {"type": "string", "default": "deck"},
            },
            "required": [],
        }

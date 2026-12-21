# issue #823: AgentStudioPort adapter calling fusion-mlx LLM directly via FusionMLXClient.
# fusion-agent-studio exposes ResearcherAgent/EditorAgent/VisualQAAgent as Python classes
# only — no HTTP routes exist for run_researcher/plan_ast_chunked/generate_slide_patches/
# run_visual_qa. This adapter reproduces the prompt contracts inline so the deck pipeline
# has a real production path. An upstream issue requests studio expose these as HTTP
# routes; when available, this adapter can be swapped for an HTTP transport.

from __future__ import annotations

import json
import logging
import os
from typing import Any

from fusion_cowork.ai.mlx_client import FusionMLXClient
from fusion_cowork.ai.nl_parser import extract_json_object
from fusion_cowork.deck_pipeline.ports import AgentStudioPort
from fusion_cowork.deck_pipeline.sanitize import REFUSAL_RULE
from fusion_cowork.observability.trace import trace_context

logger = logging.getLogger(__name__)


def _default_model() -> str:
    # issue #823: gateway keys may not allow the "default" alias (403 model not
    # allowed for this key) — prefer the deployed FUSION_MLX_MODEL, fall back
    # to "default" for dev environments without gateway scoping.
    return os.environ.get("FUSION_MLX_MODEL", "default").strip() or "default"


_RESEARCHER_SYSTEM = (
    "You are a research agent. Given a topic, produce a JSON dossier with keys: "
    "facets_required (int), facets_satisfied (int), citations (list of URL strings), "
    "inline_refs (list of strings), quant_metrics (int), gap_queries (list of strings). "
    "Respond ONLY with valid JSON, no markdown fences. " + REFUSAL_RULE
)

_EDITOR_SYSTEM = (
    "You are a presentation editor agent. Given a user prompt, deck schema, and research "
    "dossier, produce a JSON DeckAST with key 'slides' (list of slide objects). "
    "Each slide has slide_id, layout, and content. Respond ONLY with valid JSON. " + REFUSAL_RULE
)

_PATCH_SYSTEM = (
    "You are a slide patch agent. Given the current AST, dirty slide IDs, diagnostics, "
    "and visual defects, produce a JSON array of patch operations. Each operation has "
    "'op' and relevant fields. Respond ONLY with a valid JSON array."
)

_VISUAL_QA_SYSTEM = (
    "You are a visual QA agent. Given slide render metadata, produce a JSON report with "
    "keys: overall_score (float 0-1), slide_assessments (list of objects with slide_id "
    "and issues). Respond ONLY with valid JSON."
)


def _tokens_from_response(resp) -> int:
    usage = getattr(resp, "usage", {}) or {}
    return int(usage.get("total_tokens") or usage.get("completion_tokens") or 0)


def _parse_llm_json(content: str) -> Any:
    text = content.strip()
    if text.startswith("["):
        start = text.find("[")
        depth = 0
        for i, ch in enumerate(text[start:], start):
            if ch == "[":
                depth += 1
            elif ch == "]":
                depth -= 1
                if depth == 0:
                    return json.loads(text[start : i + 1])
        raise ValueError("unterminated JSON array in LLM output")
    text = extract_json_object(text)
    return json.loads(text)


class StudioHttpAdapter(AgentStudioPort):
    def __init__(
        self,
        base_url: str = "",
        trace_id: str = "",
        model: str = "",
        mlx_client: FusionMLXClient | None = None,
    ):
        self._trace_id = trace_id
        self._model = model or _default_model()
        # issue #890: deck research/AST prompts run 90-150s on real local-GPU
        # models — the shared 120s default exhausted the phase budget after
        # retries. Deck calls get a 600s ceiling, overridable via env.
        deck_timeout: float | None = None
        if mlx_client is None:
            import os as _os

            deck_timeout = float(_os.environ.get("FUSION_DECK_LLM_TIMEOUT", "600"))
            mlx_client = FusionMLXClient(base_url=base_url or None or _default_mlx_url(), timeout=deck_timeout)
        self._mlx = mlx_client
        logger.info(
            f"StudioHttpAdapter init trace={trace_id[:12] or '-'} model={model}"
            + (f" timeout={deck_timeout}" if deck_timeout is not None else "")
        )

    async def _chat(self, *, messages: list[dict[str, Any]], max_tokens: int):
        if not self._trace_id:
            return await self._mlx.chat(model=self._model, messages=messages, max_tokens=max_tokens)
        async with trace_context(self._trace_id):
            return await self._mlx.chat(model=self._model, messages=messages, max_tokens=max_tokens)

    async def run_researcher(
        self, job_id: str, prompt: str, gap_queries: list[str] | None = None
    ) -> tuple[dict[str, Any], int]:
        logger.info(f"studio.run_researcher job={job_id} gaps={len(gap_queries or [])}")
        user_content = prompt
        if gap_queries:
            user_content += "\n\nGap queries to address:\n" + "\n".join(f"- {q}" for q in gap_queries)
        messages = [
            {"role": "system", "content": _RESEARCHER_SYSTEM},
            {"role": "user", "content": user_content},
        ]
        resp = await self._chat(messages=messages, max_tokens=2048)
        dossier = _parse_llm_json(resp.content)
        tokens = _tokens_from_response(resp)
        logger.info(f"studio.run_researcher job={job_id} tokens={tokens}")
        return dossier, tokens

    async def plan_ast_chunked(
        self, job_id: str, prompt: str, schema: dict[str, Any], dossier: dict[str, Any] | None
    ) -> tuple[dict[str, Any], int]:
        logger.info(f"studio.plan_ast_chunked job={job_id}")
        user_content = f"Prompt: {prompt}\n\nSchema: {json.dumps(schema)}\n\nDossier: {json.dumps(dossier or {})}"
        messages = [
            {"role": "system", "content": _EDITOR_SYSTEM},
            {"role": "user", "content": user_content},
        ]
        resp = await self._chat(messages=messages, max_tokens=4096)
        ast = _parse_llm_json(resp.content)
        tokens = _tokens_from_response(resp)
        logger.info(f"studio.plan_ast_chunked job={job_id} tokens={tokens}")
        return ast, tokens

    async def generate_slide_patches(
        self,
        job_id: str,
        schema: dict[str, Any],
        current_ast: dict[str, Any],
        dirty_slide_ids: list[str],
        diagnostics: list[dict[str, Any]],
        visual_defects: dict[str, list[str]],
        l1_instructions: dict[str, str],
    ) -> tuple[list[dict[str, Any]], int]:
        logger.info(f"studio.generate_slide_patches job={job_id} dirty={len(dirty_slide_ids)}")
        user_content = json.dumps(
            {
                "schema": schema,
                "current_ast": current_ast,
                "dirty_slide_ids": dirty_slide_ids,
                "diagnostics": diagnostics,
                "visual_defects": visual_defects,
                "l1_instructions": l1_instructions,
            }
        )
        messages = [
            {"role": "system", "content": _PATCH_SYSTEM},
            {"role": "user", "content": user_content},
        ]
        resp = await self._chat(messages=messages, max_tokens=4096)
        ops = _parse_llm_json(resp.content)
        if isinstance(ops, dict):
            ops = ops.get("operations") or ops.get("patches") or []
        tokens = _tokens_from_response(resp)
        logger.info(f"studio.generate_slide_patches job={job_id} ops={len(ops)} tokens={tokens}")
        return ops, tokens

    async def run_visual_qa(self, job_id: str, renders: list[dict[str, Any]]) -> tuple[dict[str, Any], int]:
        logger.info(f"studio.run_visual_qa job={job_id} renders={len(renders)}")
        user_content = json.dumps({"renders": renders})
        messages = [
            {"role": "system", "content": _VISUAL_QA_SYSTEM},
            {"role": "user", "content": user_content},
        ]
        resp = await self._chat(messages=messages, max_tokens=2048)
        report = _parse_llm_json(resp.content)
        tokens = _tokens_from_response(resp)
        logger.info(f"studio.run_visual_qa job={job_id} tokens={tokens}")
        return report, tokens


def _default_mlx_url() -> str:
    import os

    # issue #843: gateway OpenAI surface lives under /v1 — FusionMLXClient
    # appends only /chat/completions, so a bare gateway root yields 404 "no route".
    return os.environ.get("FUSION_MLX_URL", "http://127.0.0.1:11432/v1")

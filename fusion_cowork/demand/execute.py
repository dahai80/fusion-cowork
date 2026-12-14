# issue #763: execution leg for direct-source leads (fusion-site office GUI rail).
# Chat/mailbox leads end at the dual-draft human gate; direct leads (source="direct",
# single-user, rate-limited at the site API) previously parked forever at
# normalized/drafted/matched with no executor. This module closes the funnel:
# deterministic (Rule 5 — no LLM) workflow synthesis from the lead fields —
# office_document/office_slides produce the deliverable, office_artifact registers
# it — then runs.start + lead.run_id binding, so /api/demand/leads/{id}/run works.

from __future__ import annotations

import logging
import os
import re
from pathlib import Path
from typing import Any, Dict

logger = logging.getLogger(__name__)

_SLIDE_MARKERS = ("slides", "slide", "ppt", "pptx", "deck", "幻灯片", "演示")
_OUTPUT_DIR = (
    Path(os.environ.get("FUSION_COWORK_DEMAND_OUTPUT_DIR", ""))
    if os.environ.get("FUSION_COWORK_DEMAND_OUTPUT_DIR")
    else Path.home() / ".fusion-cowork" / "demand" / "outputs"
)


def auto_execute_enabled() -> bool:
    # opt-out switch: direct leads auto-approve + execute by default (single-user,
    # site-rate-limited); operators can park them again with =0 (manual /execute still works)
    return os.environ.get("FUSION_COWORK_DEMAND_AUTO_EXECUTE", "1").strip().lower() not in ("0", "false", "off", "no")


def detect_kind(lead: Dict[str, Any]) -> str:
    # deterministic deliverable kind: slides-capable leads get a deck, everything
    # else a document (web-game/web-art briefs still land as a document spec)
    haystack = " ".join(
        [
            str(lead.get("title", "")),
            str(lead.get("description", "")),
            " ".join(str(s) for s in (lead.get("skills") or [])),
            " ".join(str(c) for c in (lead.get("matched_capabilities") or [])),
        ]
    ).lower()
    if any(m in haystack for m in _SLIDE_MARKERS):
        return "slides"
    return "document"


def build_lead_markdown(lead: Dict[str, Any]) -> str:
    # deterministic deliverable body from the lead fields — no model call
    lines = [f"# {lead.get('title', 'Untitled task')}", ""]
    desc = str(lead.get("description", "")).strip()
    if desc:
        lines += [desc, ""]
    skills = [str(s) for s in (lead.get("skills") or []) if str(s).strip()]
    if skills:
        lines += ["## Skills", "", *[f"- {s}" for s in skills[:10]], ""]
    budget = str(lead.get("budget_hint", "")).strip()
    if budget:
        lines += [f"Budget: {budget}", ""]
    caps = [str(c) for c in (lead.get("matched_capabilities") or []) if str(c).strip()]
    if caps:
        lines += ["Matched capabilities: " + ", ".join(caps[:8]), ""]
    return "\n".join(lines).strip() + "\n"


_COMPOSE_SYSTEM = (
    "You are a senior analyst producing the body of a deliverable document. "
    "Write substantive, well-structured content that fully addresses the user's "
    "request: real analysis, concrete points, named examples where the request "
    "asks for them (papers, best practices, vendors, methods). "
    "Respond with markdown only, no preamble."
)

_COMPOSE_TEMPLATE = (
    "Compose the full content for this deliverable request.\n\n"
    "Title: {title}\n\nRequest:\n{description}\n\n"
    "Requirements:\n"
    "- Start with a level-1 markdown heading carrying the title.\n"
    "- Use level-2 headings for major sections; each section carries real "
    "substance (bullet points, short paragraphs, tables where useful).\n"
    "- If the request names research papers or industry best practices, include "
    "concrete named examples with one-line takeaways rather than placeholders.\n"
    "- End with a references/further-reading section when the request is "
    "research-shaped.\n"
    "- Length: 600-1500 words. Language: match the request's language."
)


async def compose_deliverable_markdown(
    lead: Dict[str, Any], client_factory: Any = None, timeout_s: float = 90.0
) -> str:
    # LLM-composed deliverable body with a deterministic fallback: the raw lead
    # markdown produced decks that echoed the request back (user report
    # 2026-12-14: RSI deck had no real content). The compose call rides the
    # local gateway plane (fusion-mlx client) exactly like the AI nodes; any
    # failure degrades to build_lead_markdown so the funnel never stalls.
    description = str(lead.get("description") or "").strip()
    if not description:
        return build_lead_markdown(lead)
    prompt = _COMPOSE_TEMPLATE.format(
        title=str(lead.get("title") or "Deliverable"),
        description=description[:6000],
    )
    try:
        if client_factory is None:

            async def client_factory():
                from fusion_cowork.ai.mlx_client import FusionMLXClient

                return FusionMLXClient()

        client = await client_factory()
        try:
            model = ""
            try:
                models = await client.list_models()
                from fusion_cowork.ai.nl_parser import _pick_chat_model

                model = _pick_chat_model(models) or ""
            except Exception as e:
                logger.warning(f"[demand compose] model pick failed, using default: {e}")
            messages = [
                {"role": "system", "content": _COMPOSE_SYSTEM},
                {"role": "user", "content": prompt},
            ]
            resp = await client.chat(model, messages, temperature=0.4, max_tokens=4096)
            content = str(getattr(resp, "content", "") or "").strip()
            if len(content) < 120:
                raise ValueError(f"composed content too short ({len(content)} chars)")
            logger.info(f"[demand compose] composed {len(content)} chars for lead {lead.get('id', '?')}")
            return content + "\n"
        finally:
            close = getattr(client, "close", None)
            if close is not None:
                try:
                    await close()
                except Exception:
                    pass
    except Exception as e:
        logger.warning(f"[demand compose] LLM compose failed, falling back to deterministic markdown: {e}")
        return build_lead_markdown(lead)


def build_lead_workflow(lead: Dict[str, Any]) -> Dict[str, Any]:
    kind = detect_kind(lead)
    lead_id = lead.get("id", "x")
    markdown = build_lead_markdown(lead)
    preset = str(lead.get("draft_final") or "").strip() if lead.get("status") == "drafted" else ""
    out_dir = _OUTPUT_DIR / f"lead-{lead_id}"
    # compose runs in-workflow, never inside the ingest POST — the site
    # dispatch times out at 10s and the LLM compose can take a minute.
    # preset_markdown only for human-gated drafts (lead parked at drafted by
    # the dual-draft review gate) — the auto draft leg also writes
    # draft_final, and honoring it would skip composition entirely
    # (lead 18, 2026-12-14: deck echoed the request back)
    compose_node = {
        "id": "compose",
        "name": "demand_compose",
        "config": {
            "label": "compose",
            "params": {
                "title": str(lead.get("title") or ""),
                "description": str(lead.get("description") or ""),
                "fallback_markdown": markdown,
                **({"preset_markdown": preset} if preset else {}),
            },
        },
    }
    if kind == "slides":
        gen_node = {
            "id": "gen",
            "name": "office_slides",
            "config": {
                "label": "slides",
                "params": {"op": "write", "output_path": str(out_dir / "deck.pptx")},
            },
        }
    else:
        gen_node = {
            "id": "gen",
            "name": "office_document",
            "config": {
                "label": "document",
                "params": {"op": "write", "output_path": str(out_dir / "document.docx")},
            },
        }
    artifact_node = {
        "id": "archive",
        "name": "office_artifact",
        "config": {
            "label": "artifact",
            "params": {
                "session_id": f"lead-{lead_id}",
                "name": re.sub(r"\s+", " ", str(lead.get("title", "lead deliverable")))[:60] or "lead deliverable",
                "artifact_type": "markdown",
                "kind": "document",
                "change_log": f"auto-executed from direct lead #{lead_id}",
            },
        },
    }
    return {
        "name": f"demand-lead-{lead_id}",
        "description": f"auto-executed deliverable for direct lead #{lead_id} ({kind})",
        "nodes": [compose_node, gen_node, artifact_node],
        "edges": [
            {"source_id": "compose", "target_id": "gen"},
            {"source_id": "gen", "target_id": "archive"},
            {"source_id": "compose", "target_id": "archive"},
        ],
    }


async def execute_lead(lead: Dict[str, Any], runs: Any, store: Any) -> str:
    # auto-approve (single pick, deterministic draft_final) + run + bind run_id.
    # Returns the run_id; raises on runs.start rejection (caller decides policy).
    lead_id = lead["id"]
    # content composition lives in the demand_compose workflow node (in-run,
    # off the ingest request path); execute_lead stays a fast deterministic
    # workflow synthesis + run binding. Fresh leads get the deterministic
    # draft_final written; a pre-existing draft_final (human-gated parked
    # lead) is preserved untouched.
    preset = str(lead.get("draft_final") or "").strip()
    if preset:
        await store.update_lead(lead_id, {"status": "approved", "draft_pick": "a"})
    else:
        await store.update_lead(
            lead_id,
            {
                "status": "approved",
                "draft_pick": "a",
                "draft_final": build_lead_markdown(lead),
            },
        )
    workflow = build_lead_workflow(dict(lead))
    run = runs.start(
        {"name": workflow["name"], "nodes": workflow["nodes"], "edges": workflow["edges"]},
        workflow_name=workflow["name"],
        source="demand",
        memory=False,
    )
    run_id = str(run.get("run_id", ""))
    await store.update_lead(lead_id, {"run_id": run_id, "status": "running"})
    logger.info(f"[demand] lead #{lead_id} auto-executed: run={run_id} kind={workflow['description']}")
    return run_id

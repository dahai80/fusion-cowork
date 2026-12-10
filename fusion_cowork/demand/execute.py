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


def build_lead_workflow(lead: Dict[str, Any]) -> Dict[str, Any]:
    kind = detect_kind(lead)
    lead_id = lead.get("id", "x")
    markdown = str(lead.get("draft_final") or "") or build_lead_markdown(lead)
    out_dir = _OUTPUT_DIR / f"lead-{lead_id}"
    if kind == "slides":
        gen_node = {
            "id": "gen",
            "name": "office_slides",
            "config": {
                "label": "slides",
                "params": {"op": "write", "slides": markdown, "output_path": str(out_dir / "deck.pptx")},
            },
        }
    else:
        gen_node = {
            "id": "gen",
            "name": "office_document",
            "config": {
                "label": "document",
                "params": {"op": "write", "markdown": markdown, "output_path": str(out_dir / "document.docx")},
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
                "content": markdown,
                "artifact_type": "markdown",
                "kind": "document",
                "change_log": f"auto-executed from direct lead #{lead_id}",
            },
        },
    }
    return {
        "name": f"demand-lead-{lead_id}",
        "description": f"auto-executed deliverable for direct lead #{lead_id} ({kind})",
        "nodes": [gen_node, artifact_node],
        "edges": [{"source_id": "gen", "target_id": "archive"}],
    }


async def execute_lead(lead: Dict[str, Any], runs: Any, store: Any) -> str:
    # auto-approve (single pick, deterministic draft_final) + run + bind run_id.
    # Returns the run_id; raises on runs.start rejection (caller decides policy).
    lead_id = lead["id"]
    # honor a draft_final already produced by the draft gate (manual /execute
    # on a parked drafted lead); fresh leads get the deterministic markdown
    markdown = str(lead.get("draft_final") or "").strip() or build_lead_markdown(lead)
    await store.update_lead(
        lead_id,
        {
            "status": "approved",
            "draft_pick": "a",
            "draft_final": markdown,
        },
    )
    workflow = build_lead_workflow({**lead, "draft_final": markdown})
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

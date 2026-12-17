# issue #823: production adapters for the deck pipeline ports.
# OfficeMCPPort -> office_http (reuses nodes/office/deck_nodes.py httpx callers)
# AgentStudioPort -> studio_http (fusion-agent-studio HTTP)
# HarnessGatePort -> harness_local (fusion-harness Python package, deterministic)
# StateStorePort -> run_state_store (cowork RunStateStore)
from __future__ import annotations

import logging

logger = logging.getLogger(__name__)

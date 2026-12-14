# issue #794: declarative factory line configuration (factory_line.yaml).
# Shape follows the factory-architecture proposal §三 (see factory-research
# docs/factory-archi.md); validation is strict with readable errors because
# a mis-typed station config must fail at load time, never mid-run.

from __future__ import annotations

import logging
import os
from pathlib import Path
from typing import Any, Dict, List, Optional

import yaml

logger = logging.getLogger(__name__)

SCHEMA_VERSION = "1.0.0"

STATION_NAMES = [
    "accept",  # 1. order intake + spec validation (spec_hash, trace_id, space_id)
    "lease",  # 2. sandbox lease acquire + isolated worktree
    "build",  # 3. plan + code + self-test (max_retries bounded)
    "verify",  # 4. independent gate verification (verification.commands)
    "deliver",  # 5. PR + worktree teardown + lease.release
    "flywheel",  # 6. trace desensitize + persist to ~/.fusion/traces
]


class FactoryLineConfigError(ValueError):
    pass


class FactoryLineConfig:
    def __init__(self, data: Dict[str, Any]):
        if not isinstance(data, dict):
            raise FactoryLineConfigError("factory_line config must be a mapping")
        version = str(data.get("schema_version", "")).strip()
        if version != SCHEMA_VERSION:
            raise FactoryLineConfigError(f"unsupported schema_version: {version!r} (expected {SCHEMA_VERSION!r})")
        self.schema_version = version
        self.repo = str(data.get("repo", "")).strip()
        if not self.repo:
            raise FactoryLineConfigError("repo is required (e.g. dahai80/fusion-cli)")
        trigger = data.get("trigger") or {}
        if not isinstance(trigger, dict):
            raise FactoryLineConfigError("trigger must be a mapping")
        self.trigger_label = str(trigger.get("label", "factory-ready")).strip()
        self.allowed_task_types = [
            str(t) for t in (trigger.get("allowed_task_types") or ["bugfix", "test_gen", "refactor"])
        ]
        lease = data.get("memory_lease") or {}
        if not isinstance(lease, dict):
            raise FactoryLineConfigError("memory_lease must be a mapping")
        self.lease = {
            "socket_path": str(lease.get("socket_path", "/tmp/fusion-sv.sock")).strip(),
            "role": str(lease.get("role", "sandbox")).strip(),
            "mode": str(lease.get("mode", "FACTORY_MODE")).strip(),
            "memory_budget_mb": int(lease.get("memory_budget_mb", 8192)),
            "ttl_ms": int(lease.get("ttl_ms", 30000)),
            "priority": int(lease.get("priority", 20)),
        }
        if self.lease["memory_budget_mb"] <= 0 or self.lease["ttl_ms"] <= 0:
            raise FactoryLineConfigError("memory_lease.memory_budget_mb and ttl_ms must be positive")
        execution = data.get("execution") or {}
        if not isinstance(execution, dict):
            raise FactoryLineConfigError("execution must be a mapping")
        self.max_retries = int(execution.get("max_retries", 3))
        self.step_timeout_sec = float(execution.get("step_timeout_sec", 120))
        self.total_timeout_sec = float(execution.get("total_timeout_sec", 900))
        self.gateway_url = str(execution.get("gateway_url", "")).strip()
        routing = execution.get("model_routing") or {}
        self.model_routing = {str(k): str(v) for k, v in routing.items()} if isinstance(routing, dict) else {}
        if self.max_retries < 0 or self.step_timeout_sec <= 0 or self.total_timeout_sec <= 0:
            raise FactoryLineConfigError("execution.max_retries must be >=0 and timeouts positive")
        verification = data.get("verification") or {}
        commands = verification.get("commands") if isinstance(verification, dict) else None
        self.verify_commands: List[Dict[str, str]] = []
        for cmd in commands or []:
            if not isinstance(cmd, dict) or not str(cmd.get("name", "")).strip() or not str(cmd.get("cmd", "")).strip():
                raise FactoryLineConfigError("verification.commands entries need non-empty name and cmd")
            self.verify_commands.append({"name": str(cmd["name"]), "cmd": str(cmd["cmd"])})
        governance = data.get("governance") or {}
        self.auto_merge_task_types = (
            [str(t) for t in governance.get("auto_merge_task_types", [])] if isinstance(governance, dict) else []
        )
        self.require_human_review_paths = (
            [str(p) for p in governance.get("require_human_review_paths", [])] if isinstance(governance, dict) else []
        )
        logger.info(
            f"factory_line config loaded: repo={self.repo} stations={len(STATION_NAMES)} "
            f"verify_cmds={len(self.verify_commands)} max_retries={self.max_retries}"
        )

    def to_dict(self) -> Dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "repo": self.repo,
            "trigger": {"label": self.trigger_label, "allowed_task_types": self.allowed_task_types},
            "memory_lease": dict(self.lease),
            "execution": {
                "max_retries": self.max_retries,
                "step_timeout_sec": self.step_timeout_sec,
                "total_timeout_sec": self.total_timeout_sec,
                "gateway_url": self.gateway_url,
                "model_routing": dict(self.model_routing),
            },
            "verification": {"commands": [dict(c) for c in self.verify_commands]},
            "governance": {
                "auto_merge_task_types": list(self.auto_merge_task_types),
                "require_human_review_paths": list(self.require_human_review_paths),
            },
        }


def load_factory_line(path: Optional[str] = None) -> FactoryLineConfig:
    p = Path(path) if path else _default_config_path()
    if not p.is_file():
        raise FactoryLineConfigError(f"factory_line config not found: {p}")
    try:
        data = yaml.safe_load(p.read_text(encoding="utf-8"))
    except yaml.YAMLError as e:
        raise FactoryLineConfigError(f"factory_line yaml parse error in {p}: {e}") from e
    cfg = FactoryLineConfig(data if isinstance(data, dict) else {})
    logger.info(f"factory_line loaded from {p}")
    return cfg


def _default_config_path() -> Path:
    root = os.environ.get("FUSION_COWORK_WORKSPACE_ROOT")
    base = Path(root) if root else Path.home() / ".fusion-cowork"
    return base / "factory_line.yaml"

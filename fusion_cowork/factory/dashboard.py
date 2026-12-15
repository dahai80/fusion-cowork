# issue #797: DashboardEventV1 emission for the quoting engine. Builds and
# validates frames against the frozen fusion-core contract
# (contracts/v1/dashboard_event.schema.json, event_type "quote.calibration")
# and pushes them onto the lifecycle bus (FUSION_COWORK_LIFECYCLE_DIR JSONL
# replay) plus an in-memory latest-frame cache polled by
# GET /api/factory/quote-calibration. Deterministic: no model calls.

from __future__ import annotations

import logging
import os
import re
from datetime import UTC, datetime
from typing import Any, Dict, Optional

import httpx

logger = logging.getLogger(__name__)

SCHEMA_VERSION = "1.0.0"

EVENT_TYPES = {"lease.state", "eval.verdict", "quote.calibration"}

_TS_RE = re.compile(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(\.\d+)?(Z|[+-]\d{2}:\d{2})$")

_COMPLEXITY_PAYLOAD_KEYS = {"simple": "low", "standard": "mid", "complex": "high"}

_KV_DISCOUNT_DEFAULT = 0.15

_LATEST: Dict[str, Any] = {"frame": None, "ts": 0.0}


def _env_float(name: str, default: float) -> float:
    try:
        v = float(os.environ.get(name, ""))
        return v if v > 0 else default
    except ValueError:
        return default


def build_quote_calibration_frame(quote: Dict[str, Any]) -> Dict[str, Any]:
    from .quoting import _COMPLEXITY_COEFFICIENTS

    complexity_map = {_COMPLEXITY_PAYLOAD_KEYS[k]: v for k, v in _COMPLEXITY_COEFFICIENTS.items()}
    frame: Dict[str, Any] = {
        "schema_version": SCHEMA_VERSION,
        "event_type": "quote.calibration",
        "ts": datetime.now(UTC).isoformat(timespec="milliseconds").replace("+00:00", "Z"),
        "source": "cowork",
        "payload": {
            "p80_anchor": float(quote.get("anchor_price_cny") or 0.0),
            "complexity": complexity_map,
            "kv_discount": _env_float("FUSION_FACTORY_KV_DISCOUNT", _KV_DISCOUNT_DEFAULT),
        },
    }
    validate_dashboard_frame(frame)
    return frame


def validate_dashboard_frame(frame: Dict[str, Any]) -> None:
    if not isinstance(frame, dict):
        raise ValueError("dashboard frame must be an object")
    required = {"schema_version", "event_type", "ts", "source", "payload"}
    missing = required - set(frame)
    if missing:
        raise ValueError(f"dashboard frame missing required keys: {sorted(missing)}")
    extra = set(frame) - required
    if extra:
        raise ValueError(f"dashboard frame has unknown keys (additionalProperties=false): {sorted(extra)}")
    if frame["schema_version"] != SCHEMA_VERSION:
        raise ValueError(f"dashboard frame schema_version must be {SCHEMA_VERSION!r}, got {frame['schema_version']!r}")
    if frame["event_type"] not in EVENT_TYPES:
        raise ValueError(
            f"dashboard frame event_type must be one of {sorted(EVENT_TYPES)}, got {frame['event_type']!r}"
        )
    if not isinstance(frame["ts"], str) or not _TS_RE.match(frame["ts"]):
        raise ValueError(f"dashboard frame ts must be an ISO-8601 date-time, got {frame['ts']!r}")
    if not isinstance(frame["source"], str) or not frame["source"]:
        raise ValueError("dashboard frame source must be a non-empty string")
    if not isinstance(frame["payload"], dict):
        raise ValueError("dashboard frame payload must be an object")


_DASHBOARD_POST_TIMEOUT_S = 5.0
_DASHBOARD_POST_TASKS: set[Any] = set()


def _dashboard_token() -> str:
    return os.environ.get("FUSION_SV_DASHBOARD_TOKEN", "").strip() or os.environ.get("FUSION_SV_TOKEN", "").strip()


async def publish_quote_calibration(frame: Dict[str, Any]) -> bool:
    token = _dashboard_token()
    if not token:
        logger.debug("quote.calibration supervisor delivery disabled: dashboard token unset")
        return False
    validate_dashboard_frame(frame)
    if frame["event_type"] != "quote.calibration":
        logger.error("quote.calibration delivery rejected wrong event_type=%s", frame["event_type"])
        return False
    base = os.environ.get("FUSION_SV_BASE", "http://127.0.0.1:9100").rstrip("/")
    try:
        async with httpx.AsyncClient(timeout=_DASHBOARD_POST_TIMEOUT_S, trust_env=False) as client:
            response = await client.post(
                f"{base}/admin/api/dashboard/events",
                json=frame,
                headers={"Authorization": f"Bearer {token}"},
            )
        if not 200 <= response.status_code < 300:
            logger.warning(
                "quote.calibration supervisor delivery rejected status=%s event_type=quote.calibration",
                response.status_code,
            )
            return False
        logger.info("quote.calibration delivered to supervisor status=%s", response.status_code)
        return True
    except Exception as exc:
        logger.warning("quote.calibration supervisor delivery failed event_type=quote.calibration: %s", exc)
        return False


def schedule_quote_calibration_publish(frame: Dict[str, Any]) -> None:
    if not _dashboard_token():
        return
    try:
        import asyncio

        loop = asyncio.get_running_loop()
    except RuntimeError:
        logger.debug("quote.calibration delivery needs an active event loop; latest-frame REST remains available")
        return
    _DASHBOARD_POST_TASKS.difference_update(task for task in _DASHBOARD_POST_TASKS if task.done())
    if len(_DASHBOARD_POST_TASKS) >= 8:
        logger.warning("quote.calibration supervisor delivery backlog saturated; latest-frame REST remains available")
        return
    task = loop.create_task(publish_quote_calibration(frame))
    _DASHBOARD_POST_TASKS.add(task)
    task.add_done_callback(_DASHBOARD_POST_TASKS.discard)


def emit_quote_calibration(quote: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    try:
        frame = build_quote_calibration_frame(quote)
    except Exception as e:
        logger.warning(f"quote calibration frame build failed: {e}")
        return None
    import time as _time

    _LATEST["frame"] = frame
    _LATEST["ts"] = _time.time()
    try:
        from ..engine.lifecycle import get_lifecycle_bus

        get_lifecycle_bus().emit("dashboard", "quote.calibration", frame)
        logger.info(
            f"quote.calibration frame emitted p80_anchor={frame['payload']['p80_anchor']} "
            f"kv_discount={frame['payload']['kv_discount']}"
        )
    except Exception as e:
        logger.warning(f"quote.calibration lifecycle emit failed: {e}")
    schedule_quote_calibration_publish(frame)
    return frame


def latest_quote_calibration_frame() -> Optional[Dict[str, Any]]:
    return _LATEST["frame"]


def reset_quote_calibration_cache() -> None:
    _LATEST["frame"] = None
    _LATEST["ts"] = 0.0

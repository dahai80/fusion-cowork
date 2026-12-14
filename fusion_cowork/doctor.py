"""Gateway credential/URL liveness probe (issue #786).

Probes the fusion-gateway base_url + client key the same way FusionMLXClient
resolves them, so a stale FUSION_CLIENT_KEY or FUSION_MLX_URL is reported
loudly at deploy time instead of failing at first chat request with a bare 401.
"""

import logging
import os
from dataclasses import dataclass

import httpx

logger = logging.getLogger(__name__)

DEFAULT_PROBE_TIMEOUT = 10.0


@dataclass
class DoctorCheck:
    name: str
    ok: bool
    detail: str
    fatal: bool = True


def resolve_gateway_base_url() -> tuple[str, str]:
    # Mirrors fusion_cowork/ai/mlx_client.py priority, but reads env live so the
    # doctor reports the configuration a fresh process would actually use.
    url = os.environ.get("FUSION_MLX_URL", "").strip()
    if url:
        return url.rstrip("/"), "FUSION_MLX_URL"
    host = os.environ.get("FUSION_MLX_HOST", "localhost").strip() or "localhost"
    port = os.environ.get("FUSION_MLX_PORT", "11432").strip() or "11432"
    source = "default" if host == "localhost" and port == "11432" else "FUSION_MLX_HOST/PORT"
    return f"http://{host}:{port}/v1", source


def resolve_client_key() -> tuple[str, str]:
    try:
        from fusion_core.config import client_key

        key = client_key()
        return (key or "", "fusion-core")
    except ImportError:
        pass
    except Exception as exc:
        logger.warning(f"fusion-core client_key() raised {type(exc).__name__}, falling back to env")
    key = os.environ.get("FUSION_CLIENT_KEY", "")
    return (key, "FUSION_CLIENT_KEY") if key else ("", "missing")


def mask_key(key: str) -> str:
    if not key:
        return "(not set)"
    if len(key) <= 8:
        return key[:2] + "***"
    return key[:4] + "***" + key[-2:]


async def run_gateway_checks(
    timeout: float = DEFAULT_PROBE_TIMEOUT,
    transport: httpx.AsyncBaseTransport | None = None,
) -> list[DoctorCheck]:
    checks: list[DoctorCheck] = []
    base_url, url_source = resolve_gateway_base_url()
    checks.append(DoctorCheck(name="base_url", ok=True, detail=f"{base_url} (source: {url_source})"))

    key, key_source = resolve_client_key()
    if not key:
        logger.warning("doctor: FUSION_CLIENT_KEY not set — gateway calls will be rejected 401")
        checks.append(
            DoctorCheck(
                name="client_key",
                ok=False,
                detail="FUSION_CLIENT_KEY not set — gateway calls will 401 (export FUSION_CLIENT_KEY=<key>)",
            )
        )
        return checks
    checks.append(DoctorCheck(name="client_key", ok=True, detail=f"{mask_key(key)} (source: {key_source})"))

    headers = {"Authorization": f"Bearer {key}"}
    try:
        async with httpx.AsyncClient(timeout=timeout, headers=headers, transport=transport) as client:
            resp = await client.get(f"{base_url}/models")
    except httpx.HTTPError as exc:
        logger.warning(f"doctor: gateway unreachable at {base_url}: {type(exc).__name__}")
        checks.append(
            DoctorCheck(
                name="gateway_probe",
                ok=False,
                detail=(
                    f"gateway unreachable at {base_url} ({type(exc).__name__}) — "
                    "check FUSION_MLX_URL and that the gateway service is up"
                ),
            )
        )
        return checks

    if resp.status_code == 200:
        body: object = {}
        if "json" in resp.headers.get("content-type", ""):
            try:
                body = resp.json()
            except Exception:
                body = {}
        models = body.get("data") if isinstance(body, dict) else None
        count = len(models) if isinstance(models, list) else "unknown"
        checks.append(
            DoctorCheck(
                name="gateway_probe",
                ok=True,
                detail=f"GET {base_url}/models -> 200 (models: {count}, credential live)",
            )
        )
    elif resp.status_code in (401, 403):
        logger.warning(f"doctor: gateway rejected client key ({resp.status_code}) at {base_url}")
        checks.append(
            DoctorCheck(
                name="gateway_probe",
                ok=False,
                detail=(
                    f"gateway rejected client key ({resp.status_code}) — credential stale, "
                    "refresh from gateway auth.api_keys and re-run doctor"
                ),
            )
        )
    else:
        checks.append(
            DoctorCheck(
                name="gateway_probe",
                ok=False,
                fatal=False,
                detail=f"GET {base_url}/models -> {resp.status_code} (unexpected, gateway reachable)",
            )
        )
    return checks

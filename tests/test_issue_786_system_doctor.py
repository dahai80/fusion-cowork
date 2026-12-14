"""Issue #786: gateway credential/URL liveness doctor."""

import logging

import httpx
import pytest
from click.testing import CliRunner

from fusion_cowork import doctor
from fusion_cowork.cli import cli


def _handler(status=200, body=None, content_type="application/json"):
    body = body if body is not None else {"data": [{"id": "m1"}, {"id": "m2"}]}

    def handler(request: httpx.Request) -> httpx.Response:
        kwargs = {"status_code": status}
        if content_type == "application/json":
            kwargs["json"] = body
        else:
            kwargs["text"] = "plain"
        return httpx.Response(**kwargs)

    return handler


def _raising_handler(exc):
    def handler(request: httpx.Request) -> httpx.Response:
        raise exc

    return handler


@pytest.fixture
def clean_env(monkeypatch):
    for name in (
        "FUSION_CLIENT_KEY",
        "FUSION_MLX_API_KEY",
        "MLX_API_KEY",
        "FUSION_MLX_URL",
        "FUSION_MLX_HOST",
        "FUSION_MLX_PORT",
    ):
        monkeypatch.delenv(name, raising=False)
    return monkeypatch


async def test_healthy_gateway_passes(clean_env):
    clean_env.setenv("FUSION_CLIENT_KEY", "sk-live-abcdef123456")
    checks = await doctor.run_gateway_checks(transport=httpx.MockTransport(_handler(200)))
    assert all(c.ok for c in checks)
    names = [c.name for c in checks]
    assert names == ["base_url", "client_key", "gateway_probe"]
    assert "credential live" in checks[-1].detail
    assert "models: 2" in checks[-1].detail


async def test_stale_credential_fails_loudly(clean_env):
    clean_env.setenv("FUSION_CLIENT_KEY", "sk-dead-abcdef123456")
    checks = await doctor.run_gateway_checks(
        transport=httpx.MockTransport(_handler(401, body={"error": "unauthorized"}))
    )
    probe = next(c for c in checks if c.name == "gateway_probe")
    assert not probe.ok and probe.fatal
    assert "401" in probe.detail and "stale" in probe.detail


async def test_unreachable_url_fails(clean_env):
    clean_env.setenv("FUSION_CLIENT_KEY", "sk-live-abcdef123456")
    clean_env.setenv("FUSION_MLX_URL", "https://10.255.255.1:9/v1")
    checks = await doctor.run_gateway_checks(
        transport=httpx.MockTransport(_raising_handler(httpx.ConnectError("boom")))
    )
    probe = next(c for c in checks if c.name == "gateway_probe")
    assert not probe.ok and probe.fatal
    assert "unreachable" in probe.detail


async def test_missing_key_fails_before_probe(clean_env):
    # CI installs without fusion-core: resolve_client_key falls back to the env
    # path (key deleted in fixture) and returns "" — same missing-key branch.
    try:
        import fusion_core.config

        clean_env.setattr(fusion_core.config, "client_key", lambda: "")
    except ImportError:
        pass
    checks = await doctor.run_gateway_checks(transport=httpx.MockTransport(_handler(200)))
    names = [c.name for c in checks]
    assert "gateway_probe" not in names
    key_check = next(c for c in checks if c.name == "client_key")
    assert not key_check.ok and "not set" in key_check.detail


async def test_key_never_leaked_in_details_or_logs(clean_env):
    clean_env.setenv("FUSION_CLIENT_KEY", "sk-secret-value-9876543210")
    records: list[logging.LogRecord] = []

    class _Capture(logging.Handler):
        def emit(self, record):
            records.append(record)

    cap = _Capture()
    logging.getLogger("fusion_cowork.doctor").addHandler(cap)
    try:
        checks = await doctor.run_gateway_checks(transport=httpx.MockTransport(_handler(401)))
    finally:
        logging.getLogger("fusion_cowork.doctor").removeHandler(cap)
    blob = " ".join(c.detail for c in checks) + " ".join(r.getMessage() for r in records)
    assert "sk-secret-value-9876543210" not in blob
    assert "sk-s***10" in blob


async def test_mlx_url_override_reflected(clean_env):
    clean_env.setenv("FUSION_CLIENT_KEY", "sk-live-abcdef123456")
    clean_env.setenv("FUSION_MLX_URL", "https://gw.example.com/v1/")
    checks = await doctor.run_gateway_checks(transport=httpx.MockTransport(_handler(200)))
    assert checks[0].detail.startswith("https://gw.example.com/v1 (source: FUSION_MLX_URL)")


def test_cli_doctor_exit_zero_on_healthy(monkeypatch):
    async def fake_checks(timeout):
        return [doctor.DoctorCheck(name="base_url", ok=True, detail="ok")]

    monkeypatch.setattr(doctor, "run_gateway_checks", fake_checks)
    result = CliRunner().invoke(cli, ["system", "doctor"])
    assert result.exit_code == 0
    assert "all checks passed" in result.output


def test_cli_doctor_exit_one_on_failure(monkeypatch):
    async def fake_checks(timeout):
        return [
            doctor.DoctorCheck(name="client_key", ok=True, detail="ok"),
            doctor.DoctorCheck(name="gateway_probe", ok=False, detail="gateway rejected client key (401)"),
        ]

    monkeypatch.setattr(doctor, "run_gateway_checks", fake_checks)
    result = CliRunner().invoke(cli, ["system", "doctor"])
    assert result.exit_code == 1
    assert "FAIL" in result.output

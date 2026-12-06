"""Issue #723: repo_scaffold pyproject must declare a `test` extra so `pip install -e ".[test]"` actually
installs pytest on a clean checkout, and scaffold a minimal CI workflow + smoke test for delivered repos."""

import tomllib

from tests.test_issue_368_noop_contract import _scaffold_node


async def test_pyproject_has_test_extra(tmp_path):
    res = await _scaffold_node(base_dir=str(tmp_path)).execute({})
    assert res.status.value == "success"
    pyproject = tomllib.loads((tmp_path / "ai-probe" / "pyproject.toml").read_text())
    test_deps = pyproject["project"]["optional-dependencies"]["test"]
    assert any(dep.split(">")[0].split("=")[0].strip() == "pytest" for dep in test_deps)
    assert any(dep.split(">")[0].split("=")[0].strip() == "pytest-asyncio" for dep in test_deps)


async def test_pyproject_has_pytest_config(tmp_path):
    res = await _scaffold_node(base_dir=str(tmp_path)).execute({})
    assert res.status.value == "success"
    pyproject = tomllib.loads((tmp_path / "ai-probe" / "pyproject.toml").read_text())
    pytest_cfg = pyproject["tool"]["pytest"]["ini_options"]
    assert pytest_cfg["asyncio_mode"] == "auto"
    assert pytest_cfg["testpaths"] == ["tests"]


async def test_ci_workflow_scaffolded(tmp_path):
    res = await _scaffold_node(base_dir=str(tmp_path)).execute({})
    assert res.status.value == "success"
    ci = (tmp_path / "ai-probe" / ".github" / "workflows" / "ci.yml").read_text()
    assert "pip install -e '.[test]'" in ci
    assert "pytest tests/" in ci


async def test_smoke_test_scaffolded(tmp_path):
    res = await _scaffold_node(base_dir=str(tmp_path)).execute({})
    assert res.status.value == "success"
    assert (tmp_path / "ai-probe" / "tests" / "test_smoke.py").exists()
    assert "tests" in res.data["created_files"] or any("tests" in f for f in res.data["created_files"])


async def test_rerun_fills_missing_test_extra(tmp_path):
    target = tmp_path / "ai-probe"
    target.mkdir()
    # Delivered repo predates #723 — no test extra, no CI. overwrite=true must fill them in.
    (target / "pyproject.toml").write_text('[project]\nname = "fusion_ai_probe"\nversion = "0.2.0"\n')
    res = await _scaffold_node(base_dir=str(tmp_path), overwrite=True).execute({})
    assert res.status.value == "success"
    pyproject = tomllib.loads((target / "pyproject.toml").read_text())
    assert "test" not in pyproject["project"].get("optional-dependencies", {})
    assert (target / ".github" / "workflows" / "ci.yml").exists()
    assert "pyproject.toml" in res.data["skipped_files"]

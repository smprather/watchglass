"""Release safety nets: the publish path and the dependency bounds are pinned in the repo, not in GitHub settings.

These read the workflow and manifest text because that text is the configuration: a future edit that drops
the test gate, unpins a tool, or floats a dependency again should fail here, in the suite, before a tag does.
"""

import tomllib
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
CI = (ROOT / ".github" / "workflows" / "ci.yml").read_text(encoding="utf-8")
PUBLISH = (ROOT / ".github" / "workflows" / "publish.yml").read_text(encoding="utf-8")
PYPROJECT = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))


def test_runtime_dependencies_are_capped_below_the_next_major():
    for dependency in PYPROJECT["project"]["dependencies"]:
        name = dependency.split(">")[0].split(";")[0].strip()
        assert "<" in dependency, f"{name} floats to future majors for pip installs: {dependency}"
    conpty = PYPROJECT["project"]["optional-dependencies"]["conpty"][0]
    assert "<" in conpty


def test_supported_pythons_are_bounded_and_the_matrix_matches():
    assert PYPROJECT["project"]["requires-python"] == ">=3.12,<3.16"
    classifiers = "\n".join(PYPROJECT["project"]["classifiers"])
    for version in ("3.12", "3.13", "3.14", "3.15"):
        assert f"Programming Language :: Python :: {version}" in classifiers
        assert f'"{version}"' in CI.split("python:")[1].split("]")[0]


def test_every_uv_sync_is_frozen_and_every_setup_uv_is_version_pinned():
    for workflow in (CI, PUBLISH):
        assert "uv sync --frozen" in workflow
        assert "run: uv sync\n" not in workflow
        setup_lines = [line for line in workflow.splitlines() if "setup-uv@" in line]
        assert setup_lines, "expected at least one setup-uv step"
    assert CI.count("version:") >= 2  # the test and windows-integration jobs pin uv explicitly


def test_publish_is_gated_on_tests_and_on_the_tag_matching_the_version():
    assert "uses: ./.github/workflows/ci.yml" in PUBLISH
    assert "needs: [build, test]" in PUBLISH
    assert "workflow_call" in CI  # ci.yml is reusable, which is what the publish gate calls
    assert "github.ref_type == 'tag'" in PUBLISH
    assert "attestations: true" in PUBLISH


def test_the_suite_runs_under_a_coverage_gate_on_one_cell():
    assert "coverage run -m pytest" in CI
    assert "coverage report --fail-under=" in CI
    for module in ("transfer.py", "runner.py", "scheduler.py", "recipes/*.py"):
        assert f'--include="*/{module}"' in CI


def test_jobs_are_time_bounded():
    for workflow in (CI, PUBLISH):
        assert "timeout-minutes:" in workflow


def test_the_package_ships_py_typed_and_the_sdist_skips_the_design_archive():
    # py.typed is what tells type checkers this package carries its own types; the docs were
    # claiming it shipped while no marker existed in the source tree or the wheel.
    assert (ROOT / "src" / "watchglass" / "py.typed").exists()
    hatch_build = PYPROJECT.get("tool", {}).get("hatch", {}).get("build", {})
    assert any("docs/superpowers" in pattern for pattern in hatch_build.get("exclude", []))


def test_the_remote_watcher_container_is_pinned_by_digest():
    assert "python:3.6-slim@sha256:" in CI

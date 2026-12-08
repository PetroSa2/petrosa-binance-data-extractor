"""Every workflow that pushes the image builds the production stage (#355).

Without `target:` the last Dockerfile stage (testing) ships, with pytest and jupyter.
"""

import re
from pathlib import Path
from typing import Any

import yaml

ROOT = Path(__file__).resolve().parents[1]
WORKFLOWS = ROOT / ".github" / "workflows"
BUILD_ACTION = "docker/build-push-action@"


def _push_builds() -> list[tuple[str, dict[str, Any]]]:
    found = []
    for path in sorted(WORKFLOWS.glob("*.yml")):
        data = yaml.safe_load(path.read_text(encoding="utf-8"))
        for job in (data.get("jobs") or {}).values():
            for step in job.get("steps") or []:
                if str(step.get("uses", "")).startswith(BUILD_ACTION):
                    found.append((path.name, step.get("with") or {}))
    return found


def _stages() -> list[str]:
    text = (ROOT / "Dockerfile").read_text(encoding="utf-8")
    return re.findall(r"^FROM\s+\S+\s+AS\s+(\S+)", text, flags=re.MULTILINE | re.I)


def test_production_stage_exists_and_is_not_last() -> None:
    stages = _stages()
    assert "production" in stages
    assert stages[-1] != "production"  # why an explicit target is needed


def test_every_pushing_build_targets_production() -> None:
    builds = [(n, w) for n, w in _push_builds() if w.get("push") is True]
    assert {n for n, _ in builds} >= {"deploy.yml", "manual-deploy.yml"}
    for name, with_ in builds:
        assert with_.get("target") == "production", name

"""End-to-end tests of the runner on a real Docker daemon (a Linux host with Docker, not a laptop).

Repository targets come from CODECOP_E2E_REPOS (comma separated `owner/name`; none by default), and every one must
belong to CODECOP_E2E_OWNER: the harness refuses to start when a target's owner is another one, or when repositories
are named and no owner is. Only test repositories you own belong there.
"""

import os
import shutil
import subprocess

import pytest


def e2e_repos() -> list[str]:
    repos = [r.strip() for r in os.environ.get("CODECOP_E2E_REPOS", "").split(",") if r.strip()]
    owner = os.environ.get("CODECOP_E2E_OWNER", "").strip()
    if repos and not owner:
        raise pytest.UsageError("CODECOP_E2E_REPOS is set: set CODECOP_E2E_OWNER to the owner every one of them must have")
    for r in repos:
        if r.split("/", 1)[0] != owner:
            raise pytest.UsageError(f"CODECOP_E2E_REPOS names {r}: only {owner}/* repositories may be used")
    return repos


def pytest_configure(config):
    e2e_repos()         # refuse before anything runs


def docker_ready() -> bool:
    if not shutil.which("docker"):
        return False
    ok = subprocess.run(["docker", "image", "inspect", os.environ.get("CODECOP_RUNNER_JOB_IMAGE", "codecop-job:local"),
                         os.environ.get("CODECOP_RUNNER_RUNNER_IMAGE", "codecop-runner:local")], capture_output=True)
    return ok.returncode == 0


@pytest.fixture(scope="session")
def need_docker():
    if not docker_ready():
        pytest.skip("needs Docker and the codecop-job / codecop-runner images (build them: see docs/hosted-runner.md)")

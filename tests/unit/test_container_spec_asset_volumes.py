"""Asset volumes must mount when only the /project mirror is visible in the worker.

Regression (scan 41d7a156, 2026-12-17): container_spec checked host-side paths
that are invisible inside the worker container (repo is mounted at /project:ro),
so every asset looked missing, the makedirs fallback failed with EACCES on
'/home/docker' and ALL asset mounts were skipped — scan containers never saw
the shared OWASP/Trivy/Anchore caches ("Database not found" on every scan).
"""

import errno
import os
import sys
from pathlib import Path

_REPO = Path(__file__).resolve().parent.parent.parent
if str(_REPO) not in sys.path:
    sys.path.insert(0, str(_REPO))

from worker.domain.job_execution.entities.container_spec import (  # noqa: E402
    ContainerSpec,
    VolumeMount,
)

OWASP_SUB = "scanner/plugins/owasp/data"
OWASP_CONTAINER = "/app/scanner/plugins/owasp/data"


def _setup(tmp_path, monkeypatch):
    """Host repo root (NOT populated — mirrors the worker's invisible view)
    plus a visible /project mirror holding the caches."""
    host_root = tmp_path / "host-repo"
    visible_root = tmp_path / "project"
    (visible_root / OWASP_SUB).mkdir(parents=True, exist_ok=True)
    (visible_root / OWASP_SUB / "odc.mv.db").write_bytes(b"db")
    monkeypatch.setenv("RESULTS_DIR_HOST", str(host_root / "results"))
    monkeypatch.setenv("PROJECT_MOUNT_PATH", str(visible_root))
    return host_root, visible_root


def _build_spec(monkeypatch, tmp_path, asset_volumes):
    host_root, visible_root = _setup(tmp_path, monkeypatch)
    spec = ContainerSpec.from_scan_config(
        image="simpleseccheck-scanner:latest",
        target="https://example.com/repo.git",
        results_dir=str(host_root / "results"),
        scan_id="aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee",
        target_type="git_repo",
        results_dir_container="/app/results",
        asset_volumes=asset_volumes,
    )
    return spec, host_root, visible_root


def test_data_asset_mounted_when_only_project_mirror_visible(monkeypatch, tmp_path):
    spec, host_root, _ = _build_spec(
        monkeypatch,
        tmp_path,
        [{"host_subpath": OWASP_SUB, "container_path": OWASP_CONTAINER}],
    )

    assert VolumeMount(
        host_path=str(host_root / OWASP_SUB),
        container_path=OWASP_CONTAINER,
        read_only=False,
    ) in spec.volumes


def test_asset_env_placeholder_resolved_into_scan_environment(monkeypatch, tmp_path):
    spec, _, _ = _build_spec(
        monkeypatch,
        tmp_path,
        [{
            "host_subpath": OWASP_SUB,
            "container_path": OWASP_CONTAINER,
            "env": {"DC_DATA_DIR": "{container_path}"},
        }],
    )

    assert spec.environment["DC_DATA_DIR"] == OWASP_CONTAINER


def test_missing_asset_skipped_when_dir_cannot_be_created(monkeypatch, tmp_path):
    def _ro_makedirs(*args, **kwargs):
        raise OSError(errno.EROFS, "Read-only file system")

    monkeypatch.setattr(os, "makedirs", _ro_makedirs)
    spec, _, _ = _build_spec(
        monkeypatch,
        tmp_path,
        [{"host_subpath": "scanner/plugins/nuclei/data",
          "container_path": "/app/scanner/plugins/nuclei/data"}],
    )

    assert not any("nuclei" in v.host_path for v in spec.volumes)


def test_config_file_asset_mounts_parent_dir(monkeypatch, tmp_path):
    _, visible_root = _setup(tmp_path, monkeypatch)
    cfg_dir = visible_root / "scanner/plugins/trivy/config"
    cfg_dir.mkdir(parents=True)
    (cfg_dir / "config.yaml").write_text("db:\n")

    spec, host_root, _ = _build_spec(
        monkeypatch,
        tmp_path,
        [{
            "host_subpath": "scanner/plugins/trivy/config/config.yaml",
            "container_path": "/app/scanner/plugins/trivy/config/config.yaml",
        }],
    )

    assert VolumeMount(
        host_path=str(host_root / "scanner/plugins/trivy/config"),
        container_path="/app/scanner/plugins/trivy/config",
        read_only=False,
    ) in spec.volumes


def test_legacy_mode_creates_missing_host_cache_dir(monkeypatch, tmp_path):
    # Without a visible /project mount the worker falls back to checking (and
    # creating) the host path itself — the pre-fix behavior, kept for workers
    # that run where host paths are visible.
    host_root = tmp_path / "host-repo"
    monkeypatch.setenv("RESULTS_DIR_HOST", str(host_root / "results"))
    monkeypatch.setenv("PROJECT_MOUNT_PATH", str(tmp_path / "not-mounted"))

    spec = ContainerSpec.from_scan_config(
        image="simpleseccheck-scanner:latest",
        target="https://example.com/repo.git",
        results_dir=str(host_root / "results"),
        scan_id="aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee",
        target_type="git_repo",
        results_dir_container="/app/results",
        asset_volumes=[{"host_subpath": OWASP_SUB, "container_path": OWASP_CONTAINER}],
    )

    assert VolumeMount(
        host_path=str(host_root / OWASP_SUB),
        container_path=OWASP_CONTAINER,
        read_only=False,
    ) in spec.volumes
    assert (host_root / OWASP_SUB).is_dir()


def test_scan_container_memory_limit_is_8g(monkeypatch, tmp_path):
    # CodeQL OOMed ("Java heap space" on HOP constructs) at the old 4g cap.
    spec, _, _ = _build_spec(monkeypatch, tmp_path, [])
    assert spec.memory_limit == "8g"
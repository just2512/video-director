"""Contract regressions for project manifest path authority and catalog shape.

Asset Graph contract (docs/video-director-capability-enhancement-plan.md §5.5)
treats Asset ID as business identity, SHA-256/content hash as content identity,
and the filesystem path as a mutable locator inside trusted project/library
roots. A Windows directory junction is a path redirect that must be rejected
like a symlink (see asset_catalog and project_review_state), and malformed
catalog/manifest entries must fail closed with typed errors instead of crashing.
"""

from __future__ import annotations

import os
import stat
import subprocess
from pathlib import Path

import pytest

from video_director import asset_catalog, config, project_manifest


def _make_junction(link: Path, target: Path) -> None:
    result = subprocess.run(
        ["cmd", "/c", "mklink", "/J", str(link), str(target)],
        capture_output=True,
        text=True,
        check=False,
    )
    if result.returncode != 0:
        pytest.skip(f"Windows directory junction creation unavailable: {result.stderr}")


@pytest.mark.skipif(
    os.name != "nt", reason="Windows directory junction integration test"
)
def test_manifest_rejects_junction_project_root_before_lock_or_write(
    monkeypatch, tmp_path
):
    root = tmp_path / "composer"
    root.mkdir()
    target = tmp_path / "real-project"
    (target / "assets").mkdir(parents=True)
    manifest = target / "assets" / "manifest.json"
    original = '[{"id": "outside"}]'
    manifest.write_text(original, encoding="utf-8")
    project_id = "manifest-junction-root-01"
    _make_junction(root / project_id, target)
    monkeypatch.setattr(config, "composer_storage_root", lambda: root)

    with pytest.raises(
        project_manifest.ProjectManifestError, match="项目目录不是可信的普通目录"
    ):
        project_manifest.read_project_manifest(project_id)
    with pytest.raises(
        project_manifest.ProjectManifestError, match="项目目录不是可信的普通目录"
    ):
        project_manifest.merge_project_manifest_entries(
            project_id, [{"id": "new-asset"}]
        )

    assert manifest.read_text(encoding="utf-8") == original
    assert not (target / "plans").exists()


@pytest.mark.skipif(
    os.name != "nt", reason="Windows directory junction integration test"
)
def test_manifest_rejects_junction_assets_directory(monkeypatch, tmp_path):
    root = tmp_path / "composer"
    project_id = "manifest-junction-assets-01"
    base = root / project_id
    base.mkdir(parents=True)
    outside = tmp_path / "outside-assets"
    outside.mkdir()
    manifest = outside / "manifest.json"
    original = '[{"id": "outside-assets"}]'
    manifest.write_text(original, encoding="utf-8")
    _make_junction(base / "assets", outside)
    monkeypatch.setattr(config, "composer_storage_root", lambda: root)

    with pytest.raises(
        project_manifest.ProjectManifestError, match="assets 目录是符号链接"
    ):
        project_manifest.read_project_manifest(project_id)
    with pytest.raises(
        project_manifest.ProjectManifestError, match="assets 目录是符号链接"
    ):
        project_manifest.merge_project_manifest_entries(
            project_id, [{"id": "new-asset"}]
        )

    assert manifest.read_text(encoding="utf-8") == original
    assert list(outside.glob(".manifest.json.*.tmp")) == []


def test_manifest_reparse_helper_detects_windows_reparse_attribute(
    monkeypatch, tmp_path
):
    from types import SimpleNamespace

    redirected = tmp_path / "junction-like-path"
    original_lstat = Path.lstat

    def fake_lstat(path):
        if path == redirected:
            return SimpleNamespace(
                st_mode=stat.S_IFDIR,
                st_file_attributes=getattr(
                    stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400
                ),
            )
        return original_lstat(path)

    monkeypatch.setattr(Path, "lstat", fake_lstat)

    assert project_manifest._is_reparse_redirect(redirected) is True


def test_malformed_catalog_entry_is_rejected_as_catalog_corrupt(
    monkeypatch, tmp_path
):
    root = tmp_path / "composer"
    assets = root / "assets"
    assets.mkdir(parents=True)
    catalog = assets / "catalog.json"
    original = b'{"bad-entry": "not-an-object", "ok": {"asset_id": "ok"}}'
    catalog.write_bytes(original)
    monkeypatch.setattr(config, "composer_storage_root", lambda: root)

    with pytest.raises(asset_catalog.AssetLibraryError) as exc:
        asset_catalog._load_catalog()
    assert exc.value.code == "CATALOG_CORRUPT"
    with pytest.raises(asset_catalog.AssetLibraryError) as listed:
        asset_catalog.list_assets()
    assert listed.value.code == "CATALOG_CORRUPT"
    assert catalog.read_bytes() == original


def test_malformed_manifest_entry_is_rejected_without_overwrite(
    monkeypatch, tmp_path
):
    root = tmp_path / "composer"
    monkeypatch.setattr(config, "composer_storage_root", lambda: root)
    project_id = "manifest-malformed-entry-01"
    base = config.project_dir(project_id)
    (base / "assets").mkdir(parents=True, exist_ok=True)
    manifest = base / "assets" / "manifest.json"
    original = '[{"id": "ok"}, "not-an-object"]'
    manifest.write_text(original, encoding="utf-8")

    with pytest.raises(project_manifest.ProjectManifestError, match="结构无效"):
        project_manifest.read_project_manifest(project_id)
    with pytest.raises(project_manifest.ProjectManifestError, match="结构无效"):
        project_manifest.merge_project_manifest_entries(
            project_id, [{"id": "new-asset"}]
        )

    assert manifest.read_text(encoding="utf-8") == original

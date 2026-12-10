"""Race regressions for the Asset Library catalog publisher."""

from pathlib import Path

import pytest

from video_director import asset_catalog


def test_save_catalog_revalidates_namespace_before_serializing(
    monkeypatch, tmp_path
):
    library = tmp_path / "assets"
    library.mkdir()
    moved_library = tmp_path / "moved-assets"
    outside = tmp_path / "outside"
    outside.mkdir()
    catalog_path = library / "catalog.json"
    monkeypatch.setattr(asset_catalog, "_catalog_path", lambda: catalog_path)

    real_mkstemp = asset_catalog.tempfile.mkstemp

    def redirect_library_during_temp_creation(*args, **kwargs):
        assert Path(kwargs["dir"]) == library
        library.rename(moved_library)
        try:
            library.symlink_to(outside, target_is_directory=True)
        except (OSError, NotImplementedError) as exc:
            pytest.skip(f"directory symlink creation is unavailable: {exc}")
        return real_mkstemp(*args, **kwargs)

    monkeypatch.setattr(
        asset_catalog.tempfile, "mkstemp", redirect_library_during_temp_creation
    )

    with pytest.raises(asset_catalog.AssetLibraryError) as exc:
        asset_catalog._save_catalog({"asset": {"asset_id": "asset"}})

    assert exc.value.code == "ASSET_PATH_INVALID"
    assert list(outside.iterdir()) == []
    assert list(moved_library.iterdir()) == []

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


def test_load_catalog_rejects_descriptor_not_matching_validated_path(
    monkeypatch, tmp_path
):
    library = tmp_path / "assets"
    library.mkdir()
    catalog_path = library / "catalog.json"
    catalog_path.write_text('{"trusted": true}', encoding="utf-8")
    external_path = tmp_path / "external.json"
    external_path.write_text('{"outside": true}', encoding="utf-8")
    monkeypatch.setattr(asset_catalog, "_catalog_path", lambda: catalog_path)

    real_open = asset_catalog.os.open

    def open_external(_path, flags, *args, **kwargs):
        return real_open(os.fspath(external_path), flags, *args, **kwargs)

    import os
    monkeypatch.setattr(asset_catalog.os, "open", open_external)

    with pytest.raises(asset_catalog.AssetLibraryError) as exc:
        asset_catalog._load_catalog()

    assert exc.value.code == "CATALOG_UNSAFE"


def test_magic_reader_rejects_descriptor_not_matching_validated_source(
    monkeypatch, tmp_path
):
    import os

    source = tmp_path / "source.mp4"
    source.write_bytes(b"not a video")
    external = tmp_path / "external.mp4"
    external.write_bytes(bytes([0, 0, 0, 24]) + b"ftypisom")

    real_open = os.open

    def open_external(path, flags, *args, **kwargs):
        if os.fspath(path) == os.fspath(source):
            return real_open(os.fspath(external), flags, *args, **kwargs)
        return real_open(path, flags, *args, **kwargs)

    monkeypatch.setattr(asset_catalog.os, "open", open_external)
    with pytest.raises(asset_catalog.AssetLibraryError) as exc:
        asset_catalog._check_magic(source)
    assert exc.value.code == "UNREADABLE"


def test_content_hash_rejects_descriptor_not_matching_validated_source(
    monkeypatch, tmp_path
):
    import os

    source = tmp_path / "source.mp4"
    source.write_bytes(b"source bytes")
    external = tmp_path / "external.mp4"
    external.write_bytes(b"external bytes")

    real_open = os.open
    def open_external(path, flags, *args, **kwargs):
        if os.fspath(path) == os.fspath(source):
            return real_open(os.fspath(external), flags, *args, **kwargs)
        return real_open(path, flags, *args, **kwargs)

    monkeypatch.setattr(asset_catalog.os, "open", open_external)
    with pytest.raises(OSError, match="changed while opening"):
        asset_catalog.content_hash(str(source))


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


def test_asset_import_copy_rejects_source_mutation_and_cleans_temporary(
    monkeypatch, tmp_path
):
    from contextlib import contextmanager

    source = tmp_path / "source.mp4"
    source.write_bytes(b"stable media snapshot")
    destination = tmp_path / "library" / "asset.mp4"
    destination.parent.mkdir()

    source_version = asset_catalog._asset_file_version(source.stat())
    source_hash = asset_catalog.content_hash(str(source))
    real_open_source = asset_catalog._open_asset_source_verified

    @contextmanager
    def read_then_mutate(path):
        with real_open_source(path) as handle:
            yield handle
        source.write_bytes(b"source changed during import")

    monkeypatch.setattr(asset_catalog, "_open_asset_source_verified", read_then_mutate)
    with pytest.raises(asset_catalog.AssetLibraryError) as exc:
        asset_catalog._copy_asset_source_verified(
            source,
            destination,
            expected_content_hash=source_hash,
            expected_source_version=source_version,
        )

    assert exc.value.code == "SOURCE_CHANGED_DURING_IMPORT"
    assert not destination.exists()
    assert list(destination.parent.glob(".*.import.tmp")) == []


def test_asset_import_copy_rejects_payload_hash_mismatch_and_cleans_temporary(
    monkeypatch, tmp_path
):
    import io
    from contextlib import contextmanager

    source = tmp_path / "source.mp4"
    source.write_bytes(b"stable media snapshot")
    destination = tmp_path / "library" / "asset.mp4"
    destination.parent.mkdir()

    source_version = asset_catalog._asset_file_version(source.stat())
    source_hash = asset_catalog.content_hash(str(source))

    @contextmanager
    def wrong_bytes(_path):
        yield io.BytesIO(b"not the validated source bytes")

    monkeypatch.setattr(asset_catalog, "_open_asset_source_verified", wrong_bytes)
    with pytest.raises(asset_catalog.AssetLibraryError) as exc:
        asset_catalog._copy_asset_source_verified(
            source,
            destination,
            expected_content_hash=source_hash,
            expected_source_version=source_version,
        )

    assert exc.value.code == "ASSET_COPY_HASH_MISMATCH"
    assert not destination.exists()
    assert list(destination.parent.glob(".*.import.tmp")) == []


def test_asset_import_copy_publishes_exact_verified_bytes(tmp_path):
    source = tmp_path / "source.mp4"
    source.write_bytes(b"stable media snapshot")
    destination = tmp_path / "library" / "asset.mp4"
    destination.parent.mkdir()

    source_version = asset_catalog._asset_file_version(source.stat())
    source_hash = asset_catalog.content_hash(str(source))
    asset_catalog._copy_asset_source_verified(
        source,
        destination,
        expected_content_hash=source_hash,
        expected_source_version=source_version,
    )

    assert destination.read_bytes() == source.read_bytes()
    assert asset_catalog.content_hash(str(destination)) == source_hash
    assert list(destination.parent.glob(".*.import.tmp")) == []


def test_load_catalog_rejects_in_place_modification_after_payload_read(
    monkeypatch, tmp_path
):
    catalog = tmp_path / "catalog.json"
    catalog.write_text('{"stable": true}', encoding="utf-8")
    monkeypatch.setattr(asset_catalog, "_catalog_path", lambda: catalog)
    real_fstat = asset_catalog.os.fstat
    fstat_calls = 0

    def append_after_read(descriptor):
        nonlocal fstat_calls
        fstat_calls += 1
        if fstat_calls == 2:
            # Mutate the same inode after reading and before the post-read check.
            with catalog.open("ab") as stream:
                stream.write(b" ")
        return real_fstat(descriptor)

    monkeypatch.setattr(asset_catalog.os, "fstat", append_after_read)

    with pytest.raises(asset_catalog.AssetLibraryError) as exc:
        asset_catalog._load_catalog()

    assert exc.value.code == "CATALOG_UNSAFE"
    assert fstat_calls == 2


def test_verified_catalog_read_accepts_real_post_write_file(tmp_path):
    """Reading a freshly written catalog must tolerate Windows path/fd ctime semantics."""
    catalog = tmp_path / "catalog.json"
    catalog.write_text('{"ready": true}', encoding="utf-8")

    assert asset_catalog._read_catalog_text_verified(catalog) == '{"ready": true}'

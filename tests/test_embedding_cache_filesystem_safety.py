"""Filesystem-boundary tests for the model-agnostic embedding cache."""

import os
import subprocess
from types import SimpleNamespace
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Barrier, Lock

import pytest

from video_director import embedding_cache as cache_module
from video_director.embedding_cache import EmbeddingCache, cache_key
from video_director.segment_embedding import (
    EmbeddingMeta,
    FrameEmbedding,
    SegmentEmbedding,
)


def _meta():
    return EmbeddingMeta(
        provider="fake",
        model_id="fake/embedder",
        model_version="v1",
        weights_sha256="a" * 64,
        dimension=2,
        normalized=True,
        dtype="float32",
        preprocess_version="pre1",
        sampling_policy="midpoint",
        shot_split_version="shot1",
    )


def _segment():
    return SegmentEmbedding(
        asset_id="asset-1",
        segment_start_ms=0,
        segment_end_ms=2000,
        kind="frame_aggregate",
        frames=(FrameEmbedding(1000, (1.0, 0.0)),),
        meta=_meta(),
    )


def _key():
    return cache_key(
        asset_sha256="b" * 64,
        segment_start_ms=0,
        segment_end_ms=2000,
        kind="frame_aggregate",
        meta=_meta(),
    )


def _create_directory_redirect(link: Path, target: Path):
    if os.name == "nt":
        result = subprocess.run(
            ["cmd", "/c", "mklink", "/J", str(link), str(target)],
            capture_output=True,
            text=True,
            check=False,
        )
        if result.returncode != 0:
            pytest.skip(f"Windows junction creation is unavailable: {result.stderr}")
        return
    try:
        link.symlink_to(target, target_is_directory=True)
    except (OSError, NotImplementedError) as exc:
        pytest.skip(f"directory symlink creation is unavailable: {exc}")


def test_cache_rejects_redirected_root_for_read_exists_and_write(tmp_path):
    real_root = tmp_path / "real-cache"
    original_cache = EmbeddingCache(real_root)
    key = _key()
    original_cache.write(asset_sha256="b" * 64, key=key, segment=_segment())

    cache_file = real_root / "embedding_cache" / f"{key}.json"
    original_bytes = cache_file.read_bytes()
    redirected_root = tmp_path / "redirected-cache"
    _create_directory_redirect(redirected_root, real_root)

    redirected_cache = EmbeddingCache(redirected_root)

    assert redirected_cache.exists(key) is False
    assert redirected_cache.read(key) is None
    with pytest.raises(ValueError, match="redirect|reparse"):
        redirected_cache.write(asset_sha256="b" * 64, key=key, segment=_segment())
    assert cache_file.read_bytes() == original_bytes


def test_cache_rejects_symlinked_entry_without_reading_or_overwriting_target(tmp_path):
    cache = EmbeddingCache(tmp_path / "cache")
    key = _key()
    cache.write(asset_sha256="b" * 64, key=key, segment=_segment())

    cache_file = tmp_path / "cache" / "embedding_cache" / f"{key}.json"
    external_file = tmp_path / "external-cache-entry.json"
    external_file.write_bytes(cache_file.read_bytes())
    original_bytes = external_file.read_bytes()
    cache_file.unlink()
    try:
        cache_file.symlink_to(external_file)
    except (OSError, NotImplementedError) as exc:
        pytest.skip(f"file symlink creation is unavailable: {exc}")

    assert cache.exists(key) is False
    assert cache.read(key) is None
    with pytest.raises(ValueError, match="redirect|reparse"):
        cache.write(asset_sha256="b" * 64, key=key, segment=_segment())
    assert external_file.read_bytes() == original_bytes



def test_cache_write_preserves_previous_entry_when_atomic_replace_fails(monkeypatch, tmp_path):
    cache = EmbeddingCache(tmp_path / "cache")
    key = _key()
    cache.write(asset_sha256="b" * 64, key=key, segment=_segment())

    cache_file = tmp_path / "cache" / "embedding_cache" / f"{key}.json"
    original_bytes = cache_file.read_bytes()

    def fail_replace(_source, _destination):
        raise OSError("simulated atomic replace failure")

    monkeypatch.setattr("video_director.embedding_cache.os.replace", fail_replace)
    with pytest.raises(OSError, match="simulated atomic replace failure"):
        cache.write(asset_sha256="b" * 64, key=key, segment=_segment())

    assert cache_file.read_bytes() == original_bytes
    assert list(cache_file.parent.glob(f".{key}.*.tmp")) == []


def test_cache_concurrent_writers_publish_only_complete_entries(monkeypatch, tmp_path):
    """Concurrent writers must prepare separate files before atomic publication."""
    cache = EmbeddingCache(tmp_path / "cache")
    key = _key()
    workers = 4
    ready_to_publish = Barrier(workers)
    real_replace = os.replace
    seen_sources = set()
    replace_calls = []
    call_lock = Lock()

    def synchronized_replace(source, destination):
        source_path = Path(source)
        with call_lock:
            first_attempt = source_path not in seen_sources
            seen_sources.add(source_path)
            replace_calls.append((source_path, Path(destination)))
        # Force every writer to finish serialization before any first publish.
        if first_attempt:
            ready_to_publish.wait(timeout=10)
        return real_replace(source, destination)

    monkeypatch.setattr("video_director.embedding_cache.os.replace", synchronized_replace)

    with ThreadPoolExecutor(max_workers=workers) as executor:
        futures = [
            executor.submit(
                cache.write,
                asset_sha256="b" * 64,
                key=key,
                segment=_segment(),
            )
            for _ in range(workers)
        ]
        for future in futures:
            future.result(timeout=15)

    cache_file = tmp_path / "cache" / "embedding_cache" / f"{key}.json"
    assert len(seen_sources) == workers
    assert all(destination == cache_file for _source, destination in replace_calls)
    assert cache.read(key) == _segment()
    assert list(cache_file.parent.glob(f".{key}.*.tmp")) == []



def test_atomic_replace_retries_transient_windows_permission_error(monkeypatch, tmp_path):
    from video_director import embedding_cache

    source = tmp_path / "new-entry.tmp"
    destination = tmp_path / "entry.json"
    source.write_text("new", encoding="utf-8")
    destination.write_text("old", encoding="utf-8")
    real_replace = os.replace
    attempts = []
    sleeps = []

    def transient_replace(src, dst):
        attempts.append((Path(src), Path(dst)))
        if len(attempts) == 1:
            raise PermissionError("simulated Windows sharing violation")
        return real_replace(src, dst)

    monkeypatch.setattr(
        embedding_cache,
        "os",
        SimpleNamespace(name="nt", path=os.path, fspath=os.fspath, replace=transient_replace),
    )
    monkeypatch.setattr(embedding_cache.time, "sleep", sleeps.append)

    embedding_cache._atomic_replace_cache_entry(source, destination)

    assert len(attempts) == 2
    assert attempts[0] == attempts[1] == (source, destination)
    assert sleeps == [0.005]
    assert destination.read_text(encoding="utf-8") == "new"
    assert not source.exists()


def test_atomic_replace_does_not_retry_when_destination_disappears(
    monkeypatch, tmp_path
):
    from video_director import embedding_cache

    source = tmp_path / "new-entry.tmp"
    destination = tmp_path / "entry.json"
    source.write_text("new", encoding="utf-8")
    destination.write_text("old", encoding="utf-8")
    attempts = []
    sleeps = []

    def remove_destination_then_fail(_src, dst):
        attempts.append(Path(dst))
        Path(dst).unlink()
        raise PermissionError("simulated Windows sharing violation")

    monkeypatch.setattr(
        embedding_cache,
        "os",
        SimpleNamespace(name="nt", path=os.path, fspath=os.fspath, replace=remove_destination_then_fail),
    )
    monkeypatch.setattr(embedding_cache.time, "sleep", sleeps.append)

    with pytest.raises(PermissionError, match="sharing violation"):
        embedding_cache._atomic_replace_cache_entry(source, destination)

    assert attempts == [destination]
    assert sleeps == []
    assert source.read_text(encoding="utf-8") == "new"
    assert not destination.exists()


def test_atomic_replace_caps_windows_permission_retries_at_eight(
    monkeypatch, tmp_path
):
    from video_director import embedding_cache

    source = tmp_path / "new-entry.tmp"
    destination = tmp_path / "entry.json"
    source.write_text("new", encoding="utf-8")
    destination.write_text("old", encoding="utf-8")
    attempts = []
    sleeps = []

    def always_busy(_src, _dst):
        attempts.append(1)
        raise PermissionError("simulated persistent Windows sharing violation")

    monkeypatch.setattr(
        embedding_cache,
        "os",
        SimpleNamespace(name="nt", path=os.path, fspath=os.fspath, replace=always_busy),
    )
    monkeypatch.setattr(embedding_cache.time, "sleep", sleeps.append)

    with pytest.raises(PermissionError, match="persistent Windows sharing violation"):
        embedding_cache._atomic_replace_cache_entry(source, destination)

    assert len(attempts) == 8
    assert sleeps == [0.005, 0.01, 0.02, 0.04, 0.08, 0.08, 0.08]
    assert destination.read_text(encoding="utf-8") == "old"
    assert source.read_text(encoding="utf-8") == "new"


def test_atomic_replace_does_not_retry_if_destination_becomes_reparse_point(
    monkeypatch, tmp_path
):
    from video_director import embedding_cache

    source = tmp_path / "new-entry.tmp"
    destination = tmp_path / "entry.json"
    external_file = tmp_path / "external-entry.json"
    source.write_text("new", encoding="utf-8")
    destination.write_text("old", encoding="utf-8")
    external_file.write_text("external", encoding="utf-8")
    original_external = external_file.read_bytes()
    attempts = []

    def redirect_destination_then_fail(_src, dst):
        attempts.append(Path(dst))
        Path(dst).unlink()
        try:
            Path(dst).symlink_to(external_file)
        except (OSError, NotImplementedError) as exc:
            pytest.skip(f"file symlink creation is unavailable: {exc}")
        raise PermissionError("simulated Windows sharing violation")

    monkeypatch.setattr(
        embedding_cache,
        "os",
        SimpleNamespace(
            name="nt",
            path=os.path,
            fspath=os.fspath,
            replace=redirect_destination_then_fail,
        ),
    )
    monkeypatch.setattr(embedding_cache.time, "sleep", lambda _delay: None)

    with pytest.raises(ValueError, match="regular file|symlink|reparse point"):
        embedding_cache._atomic_replace_cache_entry(source, destination)

    assert attempts == [destination]
    assert destination.is_symlink()
    assert external_file.read_bytes() == original_external
    assert source.read_text(encoding="utf-8") == "new"



def test_cache_write_revalidates_temp_namespace_before_serializing(
    monkeypatch, tmp_path
):
    from video_director import embedding_cache

    cache = EmbeddingCache(tmp_path / "cache")
    key = _key()
    namespace = cache._namespace_dir()
    moved_namespace = tmp_path / "moved-embedding-cache"
    external = tmp_path / "outside-cache"
    external.mkdir()
    real_mkstemp = embedding_cache.tempfile.mkstemp
    real_fdopen = os.fdopen
    writes = []

    def redirect_namespace_before_temp_create(*args, **kwargs):
        namespace.rename(moved_namespace)
        _create_directory_redirect(namespace, external)
        return real_mkstemp(*args, **kwargs)

    class TrackingWriter:
        def __init__(self, handle):
            self.handle = handle

        def __enter__(self):
            self.handle.__enter__()
            return self

        def __exit__(self, *args):
            return self.handle.__exit__(*args)

        def write(self, value):
            writes.append(value)
            return self.handle.write(value)

        def __getattr__(self, name):
            return getattr(self.handle, name)

    def tracked_fdopen(descriptor, *args, **kwargs):
        return TrackingWriter(real_fdopen(descriptor, *args, **kwargs))

    monkeypatch.setattr(
        embedding_cache.tempfile, "mkstemp", redirect_namespace_before_temp_create
    )
    monkeypatch.setattr(embedding_cache.os, "fdopen", tracked_fdopen)

    with pytest.raises(ValueError, match="redirect|reparse"):
        cache.write(asset_sha256="b" * 64, key=key, segment=_segment())

    # The temp file may be created empty before the path recheck, but no
    # serialized embedding payload may be written through the redirected path.
    assert writes == []
    assert list(external.iterdir()) == []
    assert list(moved_namespace.iterdir()) == []


def test_cache_read_rejects_descriptor_not_matching_validated_path(
    monkeypatch, tmp_path
):
    from video_director import embedding_cache

    cache = EmbeddingCache(tmp_path / "cache")
    key = _key()
    cache_file = cache._path(key)
    cache_file.parent.mkdir(parents=True)
    cache_file.write_text('{"cache_key": "trusted"}', encoding="utf-8")
    external_path = tmp_path / "external.json"
    external_path.write_text('{"cache_key": "outside"}', encoding="utf-8")

    real_open = embedding_cache.os.open

    def open_external(_path, flags, *args, **kwargs):
        return real_open(os.fspath(external_path), flags, *args, **kwargs)

    monkeypatch.setattr(embedding_cache.os, "open", open_external)

    assert cache.read(key) is None



def test_cache_write_rejects_regular_temp_replacement_during_serialization(
    monkeypatch, tmp_path,
):
    cache = EmbeddingCache(tmp_path / "cache")
    key = _key()
    cache.write(asset_sha256="b" * 64, key=key, segment=_segment())
    cache_file = tmp_path / "cache" / "embedding_cache" / f"{key}.json"
    original_bytes = cache_file.read_bytes()

    real_fsync = cache_module.os.fsync
    real_lstat = Path.lstat
    replacement = tmp_path / "replacement-cache-entry.json"
    temporary_path = None
    replacement_is_current = False

    def report_replacement_for_temp(path):
        if replacement_is_current and path == temporary_path:
            # Model the temp namespace path resolving to another ordinary file.
            # The open descriptor remains valid, including on Windows.
            return real_lstat(replacement)
        return real_lstat(path)

    def replace_temp_path(descriptor):
        nonlocal temporary_path, replacement_is_current
        temporary_files = list(cache_file.parent.glob(f".{key}.*.tmp"))
        assert len(temporary_files) == 1
        temporary_path = temporary_files[0]
        replacement.write_bytes(b"replaced embedding cache entry")
        replacement_is_current = True
        return real_fsync(descriptor)

    monkeypatch.setattr(Path, "lstat", report_replacement_for_temp)
    monkeypatch.setattr(cache_module.os, "fsync", replace_temp_path)

    with pytest.raises(ValueError, match="temporary embedding cache path"):
        cache.write(asset_sha256="b" * 64, key=key, segment=_segment())

    assert cache_file.read_bytes() == original_bytes
    assert temporary_path is not None and not temporary_path.exists()
    assert list(cache_file.parent.glob(f".{key}.*.tmp")) == []
    assert replacement.is_file()
    replacement.unlink()



def test_windows_atomic_replace_rejects_replaced_temp_on_retry(
    monkeypatch, tmp_path,
):
    source = tmp_path / "source.tmp"
    destination = tmp_path / "entry.json"
    source.write_text("original cache payload", encoding="utf-8")
    destination.write_text("previous cache payload", encoding="utf-8")
    expected_version = cache_module._cache_file_version(source.lstat())
    real_replace = os.replace
    attempts = []
    sleeps = []

    def replace_then_substitute_temp(src, dst):
        source_path = Path(src)
        destination_path = Path(dst)
        attempts.append((source_path, destination_path))
        assert source_path == source
        assert destination_path == destination
        source_path.unlink()
        source_path.write_text("substituted ordinary file", encoding="utf-8")
        raise PermissionError("simulated Windows sharing violation")

    monkeypatch.setattr(
        cache_module,
        "os",
        SimpleNamespace(
            name="nt",
            path=os.path,
            fspath=os.fspath,
            replace=replace_then_substitute_temp,
        ),
    )
    monkeypatch.setattr(cache_module.time, "sleep", sleeps.append)

    with pytest.raises(ValueError, match="temporary embedding cache file changed"):
        cache_module._atomic_replace_cache_entry(
            source,
            destination,
            expected_source_version=expected_version,
        )

    assert attempts == [(source, destination)]
    # The first sharing violation incurs the existing bounded 5 ms backoff;
    # the next loop iteration rejects the changed source before a second replace.
    assert sleeps == [0.005]
    assert destination.read_text(encoding="utf-8") == "previous cache payload"
    assert source.read_text(encoding="utf-8") == "substituted ordinary file"


def test_temp_cache_file_verification_accepts_real_post_write_descriptor(tmp_path):
    """Path/fd identity must not compare Windows' different ctime views."""
    path = tmp_path / "written-after-create.tmp"
    descriptor = os.open(path, os.O_CREAT | os.O_EXCL | os.O_RDWR, 0o600)
    try:
        os.write(descriptor, b"cache payload written after file creation")
        os.fsync(descriptor)
        identity = cache_module._verify_temp_file_descriptor(path, descriptor)
        assert identity == cache_module._cache_file_version(os.fstat(descriptor))
    finally:
        os.close(descriptor)


def test_verified_cache_read_accepts_real_post_write_file(tmp_path):
    """Reading a real cache file must tolerate Windows path/fd ctime semantics."""
    path = tmp_path / "cache-entry.json"
    path.write_text('{"cache": true}', encoding="utf-8")

    assert cache_module._read_cache_text_verified(path) == '{"cache": true}'

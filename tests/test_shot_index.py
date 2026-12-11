"""Contract tests for deterministic FFmpeg shot indexing and cache invalidation."""
import hashlib
import json
import os
from pathlib import Path
from types import SimpleNamespace

import pytest

from video_director import shot_index


def _fake_runner_factory():
    calls = {"version": 0, "probe": 0, "detect": 0, "extract": 0}

    def run(command, **kwargs):
        if command[0] == "ffprobe":
            calls["probe"] += 1
            return SimpleNamespace(returncode=0, stdout="10.0\n", stderr="")
        if "-version" in command:
            calls["version"] += 1
            return SimpleNamespace(returncode=0, stdout="ffmpeg version n7.0\n", stderr="")
        if any("select='gt(scene," in part for part in command):
            calls["detect"] += 1
            return SimpleNamespace(
                returncode=0, stdout="",
                stderr="[Parsed_showinfo] n:0 pts_time:2.000\n[Parsed_showinfo] n:1 pts_time:6.000\n",
            )
        calls["extract"] += 1
        assert command[-1] == "pipe:1"
        assert kwargs.get("text") is False
        return SimpleNamespace(returncode=0, stdout=b"jpeg-fixture", stderr=b"")

    return run, calls


@pytest.fixture
def fake_ffmpeg(monkeypatch):
    runner, calls = _fake_runner_factory()
    monkeypatch.setattr(shot_index, "_resolve_ffmpeg", lambda: "ffmpeg")
    monkeypatch.setattr(shot_index, "_resolve_ffprobe", lambda: "ffprobe")
    monkeypatch.setattr(shot_index.subprocess, "run", runner)
    return calls


def test_detects_scene_boundaries_and_extracts_midpoint_frames(tmp_path, fake_ffmpeg):
    video = tmp_path / "source.mp4"
    video.write_bytes(b"video-content")
    result = shot_index.build_shot_index(video, tmp_path / "cache")

    assert result.cache_hit is False
    assert result.duration == 10.0
    assert [(s.start, s.end) for s in result.shots] == [
        (0.0, 2.0), (2.0, 6.0), (6.0, 10.0),
    ]
    assert [s.keyframe_timestamp for s in result.shots] == [1.0, 4.0, 8.0]
    assert all(Path(s.keyframe_path).is_file() for s in result.shots)
    assert fake_ffmpeg["detect"] == 1
    assert fake_ffmpeg["extract"] == 3


def test_cache_hit_skips_scene_detection_and_keyframe_extraction(tmp_path, fake_ffmpeg):
    video = tmp_path / "source.mp4"
    video.write_bytes(b"video-content")
    first = shot_index.build_shot_index(video, tmp_path / "cache")
    second = shot_index.build_shot_index(video, tmp_path / "cache")

    assert second.cache_hit is True
    assert second.cache_key == first.cache_key
    assert fake_ffmpeg["detect"] == 1
    assert fake_ffmpeg["extract"] == 3


def test_source_content_change_invalidates_cache(tmp_path, fake_ffmpeg):
    video = tmp_path / "source.mp4"
    video.write_bytes(b"video-content-v1")
    first = shot_index.build_shot_index(video, tmp_path / "cache")
    video.write_bytes(b"video-content-v2")
    second = shot_index.build_shot_index(video, tmp_path / "cache")

    assert second.cache_key != first.cache_key
    assert second.asset_sha256 != first.asset_sha256
    assert fake_ffmpeg["detect"] == 2


def test_sampling_and_detection_parameters_invalidate_cache(tmp_path, fake_ffmpeg):
    video = tmp_path / "source.mp4"
    video.write_bytes(b"video-content")
    first = shot_index.build_shot_index(video, tmp_path / "cache")
    second = shot_index.build_shot_index(
        video, tmp_path / "cache", scene_threshold=0.42, keyframe_width=800,
    )

    assert second.cache_key != first.cache_key
    assert fake_ffmpeg["detect"] == 2


def test_ffmpeg_version_change_invalidates_cache(tmp_path, fake_ffmpeg, monkeypatch):
    video = tmp_path / "source.mp4"
    video.write_bytes(b"video-content")
    first = shot_index.build_shot_index(video, tmp_path / "cache")

    monkeypatch.setattr(
        shot_index,
        "_tool_version",
        lambda _executable, *, tool_name="FFmpeg": (
            "ffprobe version n7.0" if tool_name == "FFprobe"
            else "ffmpeg version n8.0"
        ),
    )
    second = shot_index.build_shot_index(video, tmp_path / "cache")

    assert second.cache_hit is False
    assert second.cache_key != first.cache_key
    assert fake_ffmpeg["detect"] == 2
    assert fake_ffmpeg["extract"] == 6



def test_ffprobe_version_change_invalidates_cache(tmp_path, fake_ffmpeg, monkeypatch):
    video = tmp_path / "source.mp4"
    video.write_bytes(b"video-content")
    versions = {"ffmpeg": "ffmpeg version n7.0", "ffprobe": "ffprobe version n7.0"}

    def tool_version(_executable, *, tool_name="FFmpeg"):
        return versions["ffprobe" if tool_name == "FFprobe" else "ffmpeg"]

    monkeypatch.setattr(shot_index, "_tool_version", tool_version)
    first = shot_index.build_shot_index(video, tmp_path / "cache")

    versions["ffprobe"] = "ffprobe version n8.0"
    second = shot_index.build_shot_index(video, tmp_path / "cache")

    assert second.cache_hit is False
    assert second.cache_key != first.cache_key
    assert second.asset_sha256 == first.asset_sha256
    assert fake_ffmpeg["detect"] == 2
    assert fake_ffmpeg["extract"] == 6


def test_ffprobe_version_is_part_of_shot_index_cache_fingerprint():
    common = ("a" * 64, "ffmpeg version n7.0", 0.35, 0.5, 640)
    without_probe = shot_index._cache_key(*common, ffprobe_version=None)
    with_probe_v1 = shot_index._cache_key(
        *common, ffprobe_version="ffprobe version n7.0"
    )
    with_probe_v2 = shot_index._cache_key(
        *common, ffprobe_version="ffprobe version n8.0"
    )

    assert without_probe != with_probe_v1
    assert with_probe_v1 != with_probe_v2

def test_minimum_shot_duration_filters_nearby_and_tail_cuts():
    boundaries = shot_index._build_boundaries(
        [0.1, 1.0, 1.2, 9.7, 9.9], 10.0, 0.5,
    )
    assert boundaries == [0.0, 1.0, 10.0]


def test_invalid_cache_or_missing_keyframe_forces_rebuild(tmp_path, fake_ffmpeg):
    video = tmp_path / "source.mp4"
    video.write_bytes(b"video-content")
    first = shot_index.build_shot_index(video, tmp_path / "cache")
    Path(first.shots[0].keyframe_path).unlink()

    rebuilt = shot_index.build_shot_index(video, tmp_path / "cache")
    assert rebuilt.cache_hit is False
    assert Path(rebuilt.shots[0].keyframe_path).is_file()
    assert fake_ffmpeg["detect"] == 2


def test_invalid_parameters_are_rejected_before_subprocess(tmp_path, monkeypatch):
    video = tmp_path / "source.mp4"
    video.write_bytes(b"video-content")
    monkeypatch.setattr(
        shot_index.subprocess, "run",
        lambda *args, **kwargs: (_ for _ in ()).throw(AssertionError("must not run")),
    )
    with pytest.raises(shot_index.ShotIndexError) as exc:
        shot_index.build_shot_index(video, tmp_path / "cache", scene_threshold=1.0)
    assert exc.value.code == "INVALID_SCENE_THRESHOLD"


@pytest.mark.parametrize("corruption", ["non_object_root", "non_object_shot"])
def test_non_object_cache_structure_forces_rebuild(tmp_path, fake_ffmpeg, corruption):
    video = tmp_path / "source.mp4"
    video.write_bytes(b"video-content")
    first = shot_index.build_shot_index(video, tmp_path / "cache")
    index_file = Path(first.shots[0].keyframe_path).parent.parent / "index.json"
    payload = json.loads(index_file.read_text(encoding="utf-8"))

    if corruption == "non_object_root":
        payload = []
    else:
        payload["shots"][0] = []
    index_file.write_text(json.dumps(payload), encoding="utf-8")

    rebuilt = shot_index.build_shot_index(video, tmp_path / "cache")

    assert rebuilt.cache_hit is False
    assert len(rebuilt.shots) == len(first.shots)
    assert fake_ffmpeg["detect"] == 2


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("index", 0.5),
        ("index", "0"),
        ("index", False),
        ("duration", "10.0"),
        ("duration", 10 ** 400),
        ("start", "0.0"),
        ("start", 10 ** 400),
        ("end", "2.0"),
        ("keyframe_timestamp", "1.0"),
        ("keyframe_timestamp", False),
    ],
)
def test_cache_rejects_coercible_but_schema_invalid_numeric_values(
    tmp_path, fake_ffmpeg, field, value,
):
    video = tmp_path / "source.mp4"
    video.write_bytes(b"video-content")
    first = shot_index.build_shot_index(video, tmp_path / "cache")
    index_file = tmp_path / "cache" / "shot-index" / first.cache_key / "index.json"
    payload = json.loads(index_file.read_text(encoding="utf-8"))
    if field == "duration":
        payload[field] = value
    else:
        payload["shots"][0][field] = value
    index_file.write_text(json.dumps(payload), encoding="utf-8")

    rebuilt = shot_index.build_shot_index(video, tmp_path / "cache")

    assert rebuilt.cache_hit is False
    assert fake_ffmpeg["detect"] == 2


def _create_directory_redirect(link: Path, target: Path):
    if os.name == "nt":
        # A Junction needs no Developer Mode privilege and is not reported by
        # Path.is_symlink(); the production guard must inspect reparse points.
        command = f'cmd /c mklink /J "{link}" "{target}" >NUL'
        if os.system(command) != 0:
            pytest.skip("Windows directory junction creation is unavailable")
        return
    try:
        link.symlink_to(target, target_is_directory=True)
    except (OSError, NotImplementedError):
        pytest.skip("Symbolic link creation is unavailable")


def test_cache_root_parent_redirect_is_rejected_before_writing_outside_root(
    tmp_path, fake_ffmpeg,
):
    video = tmp_path / "source.mp4"
    video.write_bytes(b"video-content")
    external_parent = tmp_path / "external-cache-parent"
    external_parent.mkdir()
    redirected_parent = tmp_path / "redirected-cache-parent"
    _create_directory_redirect(redirected_parent, external_parent)
    requested_cache_root = redirected_parent / "cache-root"

    with pytest.raises(shot_index.ShotIndexError) as exc:
        shot_index.build_shot_index(video, requested_cache_root)

    assert exc.value.code == "CACHE_PATH_UNSAFE"
    assert not (external_parent / "cache-root").exists()


def test_cache_key_directory_junction_is_rejected_without_reading_target(
    tmp_path, fake_ffmpeg,
):
    video = tmp_path / "source.mp4"
    video.write_bytes(b"video-content")
    first = shot_index.build_shot_index(video, tmp_path / "cache")
    cache_root = tmp_path / "cache" / "shot-index" / first.cache_key
    external_root = tmp_path / "external-cache-key"
    cache_root.rename(external_root)
    external_index = external_root / "index.json"
    original_index = external_index.read_bytes()
    _create_directory_redirect(cache_root, external_root)

    with pytest.raises(shot_index.ShotIndexError) as exc:
        shot_index.build_shot_index(video, tmp_path / "cache")

    assert exc.value.code == "CACHE_PATH_UNSAFE"
    assert external_index.read_bytes() == original_index
    assert all(Path(shot.keyframe_path).is_file() for shot in first.shots)


def test_frames_directory_junction_is_rejected_before_cache_read_or_write(
    tmp_path, fake_ffmpeg,
):
    video = tmp_path / "source.mp4"
    video.write_bytes(b"video-content")
    first = shot_index.build_shot_index(video, tmp_path / "cache")
    frame_dir = Path(first.shots[0].keyframe_path).parent
    external_frames = tmp_path / "external-frames"
    frame_dir.rename(external_frames)
    original_frames = {
        item.name: item.read_bytes()
        for item in external_frames.iterdir()
        if item.is_file()
    }
    _create_directory_redirect(frame_dir, external_frames)

    with pytest.raises(shot_index.ShotIndexError) as exc:
        shot_index.build_shot_index(video, tmp_path / "cache")

    assert exc.value.code == "CACHE_PATH_UNSAFE"
    assert {
        item.name: item.read_bytes()
        for item in external_frames.iterdir()
        if item.is_file()
    } == original_frames


def test_cache_index_symlink_is_rejected_without_reading_target(tmp_path, fake_ffmpeg):
    video = tmp_path / "source.mp4"
    video.write_bytes(b"video-content")
    first = shot_index.build_shot_index(video, tmp_path / "cache")
    index_file = tmp_path / "cache" / "shot-index" / first.cache_key / "index.json"
    external_index = tmp_path / "external-index.json"
    index_file.replace(external_index)
    original = external_index.read_bytes()
    try:
        index_file.symlink_to(external_index)
    except (OSError, NotImplementedError):
        pytest.skip("Symbolic link creation is unavailable")

    with pytest.raises(shot_index.ShotIndexError) as exc:
        shot_index.build_shot_index(video, tmp_path / "cache")

    assert exc.value.code == "CACHE_PATH_UNSAFE"
    assert external_index.read_bytes() == original


def test_keyframe_symlink_is_rejected_without_hashing_target(tmp_path, fake_ffmpeg):
    video = tmp_path / "source.mp4"
    video.write_bytes(b"video-content")
    first = shot_index.build_shot_index(video, tmp_path / "cache")
    frame_file = Path(first.shots[0].keyframe_path)
    external_frame = tmp_path / "external-frame.jpg"
    frame_file.replace(external_frame)
    original = external_frame.read_bytes()
    try:
        frame_file.symlink_to(external_frame)
    except (OSError, NotImplementedError):
        pytest.skip("Symbolic link creation is unavailable")

    with pytest.raises(shot_index.ShotIndexError) as exc:
        shot_index.build_shot_index(video, tmp_path / "cache")

    assert exc.value.code == "CACHE_PATH_UNSAFE"
    assert external_frame.read_bytes() == original


def test_cache_metadata_digest_rejects_structurally_valid_boundary_tampering(
    tmp_path, fake_ffmpeg,
):
    video = tmp_path / "source.mp4"
    video.write_bytes(b"video-content")
    first = shot_index.build_shot_index(video, tmp_path / "cache")
    index_file = tmp_path / "cache" / "shot-index" / first.cache_key / "index.json"
    payload = json.loads(index_file.read_text(encoding="utf-8"))

    # Keep all boundary, duration and midpoint invariants valid. Without an
    # integrity digest this forged metadata would be accepted even though the
    # cached JPEG was extracted at the original midpoint (1.0s, not 1.5s).
    payload["shots"][0]["end"] = 3.0
    payload["shots"][0]["keyframe_timestamp"] = 1.5
    payload["shots"][1]["start"] = 3.0
    payload["shots"][1]["keyframe_timestamp"] = 4.5
    index_file.write_text(json.dumps(payload), encoding="utf-8")

    rebuilt = shot_index.build_shot_index(video, tmp_path / "cache")

    assert rebuilt.cache_hit is False
    assert [(shot.start, shot.end) for shot in rebuilt.shots] == [
        (0.0, 2.0), (2.0, 6.0), (6.0, 10.0),
    ]
    assert fake_ffmpeg["detect"] == 2


def test_cache_records_schema_and_fingerprint(tmp_path, fake_ffmpeg):
    video = tmp_path / "source.mp4"
    video.write_bytes(b"video-content")
    result = shot_index.build_shot_index(video, tmp_path / "cache")
    index_file = tmp_path / "cache" / "shot-index" / result.cache_key / "index.json"
    payload = json.loads(index_file.read_text(encoding="utf-8"))

    assert payload["schema_version"] == shot_index.CACHE_SCHEMA_VERSION
    assert payload["algorithm_version"] == shot_index.ALGORITHM_VERSION
    assert payload["asset_sha256"] == result.asset_sha256
    assert payload["keyframe_policy"] == "midpoint-width-640-v1"
    assert len(payload["shots"]) == len(result.shots)



def test_cache_with_a_gap_between_shots_is_rejected_and_rebuilt(tmp_path, fake_ffmpeg):
    video = tmp_path / "source.mp4"
    video.write_bytes(b"video-content")
    first = shot_index.build_shot_index(video, tmp_path / "cache")
    index_file = tmp_path / "cache" / "shot-index" / first.cache_key / "index.json"
    payload = json.loads(index_file.read_text(encoding="utf-8"))
    payload["shots"][0]["end"] = 1.5
    index_file.write_text(json.dumps(payload), encoding="utf-8")

    rebuilt = shot_index.build_shot_index(video, tmp_path / "cache")

    assert rebuilt.cache_hit is False
    assert [(shot.start, shot.end) for shot in rebuilt.shots] == [
        (0.0, 2.0), (2.0, 6.0), (6.0, 10.0),
    ]
    assert fake_ffmpeg["detect"] == 2



def test_cache_with_non_midpoint_keyframe_timestamp_is_rejected_and_rebuilt(
    tmp_path, fake_ffmpeg,
):
    video = tmp_path / "source.mp4"
    video.write_bytes(b"video-content")
    first = shot_index.build_shot_index(video, tmp_path / "cache")
    index_file = tmp_path / "cache" / "shot-index" / first.cache_key / "index.json"
    payload = json.loads(index_file.read_text(encoding="utf-8"))

    # Keep the timestamp within the shot bounds so range-only validation is insufficient.
    payload["shots"][0]["keyframe_timestamp"] = 1.25
    index_file.write_text(json.dumps(payload), encoding="utf-8")

    rebuilt = shot_index.build_shot_index(video, tmp_path / "cache")

    assert rebuilt.cache_hit is False
    assert [shot.keyframe_timestamp for shot in rebuilt.shots] == [1.0, 4.0, 8.0]
    assert fake_ffmpeg["detect"] == 2


def test_nonempty_corrupt_keyframe_invalidates_cache_and_rebuilds(tmp_path, fake_ffmpeg):
    video = tmp_path / "source.mp4"
    video.write_bytes(b"video-content")
    first = shot_index.build_shot_index(video, tmp_path / "cache")
    frame_path = Path(first.shots[0].keyframe_path)
    index_file = frame_path.parent.parent / "index.json"
    payload = json.loads(index_file.read_text(encoding="utf-8"))

    assert payload["shots"][0]["keyframe_sha256"] == hashlib.sha256(
        frame_path.read_bytes()
    ).hexdigest()

    frame_path.write_bytes(b"corrupted-but-nonempty-jpeg")
    assert frame_path.stat().st_size > 0

    rebuilt = shot_index.build_shot_index(video, tmp_path / "cache")

    assert rebuilt.cache_hit is False
    assert rebuilt.cache_key == first.cache_key
    assert frame_path.read_bytes() == b"jpeg-fixture"
    rebuilt_payload = json.loads(index_file.read_text(encoding="utf-8"))
    assert rebuilt_payload["shots"][0]["keyframe_sha256"] == hashlib.sha256(
        frame_path.read_bytes()
    ).hexdigest()
    assert fake_ffmpeg["detect"] == 2


def test_legacy_schema_v2_cache_without_metadata_digest_is_rebuilt(
    tmp_path, fake_ffmpeg,
):
    video = tmp_path / "source.mp4"
    video.write_bytes(b"video-content")
    first = shot_index.build_shot_index(video, tmp_path / "cache")
    index_file = Path(first.shots[0].keyframe_path).parent.parent / "index.json"
    payload = json.loads(index_file.read_text(encoding="utf-8"))
    payload["schema_version"] = 2
    payload.pop("index_sha256", None)
    index_file.write_text(json.dumps(payload), encoding="utf-8")

    rebuilt = shot_index.build_shot_index(video, tmp_path / "cache")

    assert rebuilt.cache_hit is False
    assert fake_ffmpeg["detect"] == 2


@pytest.mark.parametrize("keyframe_width", [True, False, 15, 16.5, "640", None])
def test_non_integer_or_too_small_keyframe_width_is_rejected_before_subprocess(
    tmp_path, monkeypatch, keyframe_width,
):
    video = tmp_path / "source.mp4"
    video.write_bytes(b"video-content")
    monkeypatch.setattr(
        shot_index.subprocess, "run",
        lambda *args, **kwargs: (_ for _ in ()).throw(AssertionError("must not run")),
    )

    with pytest.raises(shot_index.ShotIndexError) as exc:
        shot_index.build_shot_index(
            video, tmp_path / "cache", keyframe_width=keyframe_width,
        )

    assert exc.value.code == "INVALID_KEYFRAME_WIDTH"


def test_load_shot_index_reads_cache_without_source_file(tmp_path, fake_ffmpeg):
    video = tmp_path / "source.mp4"
    video.write_bytes(b"video-content")
    built = shot_index.build_shot_index(video, tmp_path / "cache")

    # The source is gone after import; the compact identity persisted beside the
    # asset must still recover the shot boundaries without touching ffmpeg.
    video.unlink()
    loaded = shot_index.load_shot_index(
        tmp_path / "cache",
        asset_sha256=built.asset_sha256,
        cache_key=built.cache_key,
    )

    assert loaded is not None
    assert loaded.cache_hit is True
    assert loaded.asset_sha256 == built.asset_sha256
    assert loaded.cache_key == built.cache_key
    assert [(s.start, s.end) for s in loaded.shots] == [
        (0.0, 2.0), (2.0, 6.0), (6.0, 10.0),
    ]
    assert all(Path(s.keyframe_path).is_file() for s in loaded.shots)
    assert fake_ffmpeg["detect"] == 1
    assert fake_ffmpeg["extract"] == 3


def test_load_shot_index_returns_none_when_cache_absent(tmp_path):
    assert shot_index.load_shot_index(
        tmp_path / "cache",
        asset_sha256="a" * 64,
        cache_key="b" * 64,
    ) is None


def test_load_shot_index_rejects_malformed_cache_key(tmp_path):
    with pytest.raises(shot_index.ShotIndexError) as exc:
        shot_index.load_shot_index(
            tmp_path / "cache",
            asset_sha256="a" * 64,
            cache_key="../../outside",
        )
    assert exc.value.code == "INVALID_CACHE_KEY"



def test_index_cache_reader_rejects_in_place_mutation_after_payload_read(
    monkeypatch, tmp_path, fake_ffmpeg,
):
    video = tmp_path / "source.mp4"
    video.write_bytes(b"video-content")
    built = shot_index.build_shot_index(video, tmp_path / "cache")
    index_file = (
        tmp_path / "cache" / "shot-index" / built.cache_key / "index.json"
    )
    real_fstat = shot_index.os.fstat
    fstat_calls = 0

    def append_after_read(descriptor):
        nonlocal fstat_calls
        fstat_calls += 1
        if fstat_calls == 2:
            # Mutate the same inode after JSON has been read from the descriptor.
            with index_file.open("ab") as stream:
                stream.write(b" ")
        return real_fstat(descriptor)

    monkeypatch.setattr(shot_index.os, "fstat", append_after_read)

    loaded = shot_index.load_shot_index(
        tmp_path / "cache",
        asset_sha256=built.asset_sha256,
        cache_key=built.cache_key,
    )

    assert loaded is None
    assert fstat_calls == 2

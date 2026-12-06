"""Explicit FilmDocument unmatched-slot replacement and history contracts."""
from __future__ import annotations

from types import SimpleNamespace

import pytest

from video_director import film_document as fd
from video_director import prober


UNMATCHED_SAMPLE = """<!doctype html>
<html><head><meta charset="utf-8"></head><body>
<section id="video-main" data-label="Main">
<video id="clip-a" src="../assets/a.mp4#t=0,4" at="0"></video>
<unmatched id="u1" at="4" data-unmatched-duration="3.5" data-unmatched-requirement="Cavalry arrival" data-unmatched-reason="NO_CANDIDATE"></unmatched>
</section>
</body></html>"""


def _project(tmp_path, monkeypatch):
    root = tmp_path / "composer"
    root.mkdir()
    monkeypatch.setattr(fd.config, "composer_storage_root", lambda: root)
    project_id = "unmatched-replacement-project"
    project_root = root / project_id
    project_root.mkdir()
    (project_root / fd.FILM_NAME).write_text(UNMATCHED_SAMPLE, encoding="utf-8")
    state = fd.read_project_film(project_id)
    assert state["exists"]
    return project_id, state


def _asset_clip(asset_id, at, *, tag="video", duration=20.0, still_duration=3.5):
    if tag == "img":
        duration = still_duration
        filename = "replacement.jpg"
    elif tag == "audio":
        filename = "replacement.wav"
    else:
        filename = "replacement.mp4"
    return {
        "id": "generated-library-clip",
        "tag": tag,
        "attrs": {
            "id": "generated-library-clip",
            "src": f"../assets/{filename}#t=0,{duration:g}",
            "at": f"{at:g}",
            "title": "Selected library asset",
            "data-asset-id": asset_id,
        },
        "asset_id": asset_id,
        "duration": duration,
    }


def _patch_video_asset(monkeypatch, *, duration=20.0, probed_duration=20.0):
    monkeypatch.setattr(
        fd,
        "library_asset_clip",
        lambda project_id, asset_id, at, still_duration=5.0: _asset_clip(
            asset_id, at, duration=duration
        ),
    )
    monkeypatch.setattr(fd, "media_path_for_src", lambda project_id, src: "resolved-video.mp4")
    monkeypatch.setattr(
        prober,
        "probe_media",
        lambda path: SimpleNamespace(
            has_video_stream=True,
            has_audio_stream=False,
            duration=probed_duration,
        ),
    )


def _find_clip(document, clip_id):
    return next(
        clip
        for track in document["tracks"]
        for clip in track["clips"]
        if clip["id"] == clip_id
    )


def test_video_replacement_preserves_slot_identity_interval_and_undo_redo(tmp_path, monkeypatch):
    project_id, state = _project(tmp_path, monkeypatch)
    _patch_video_asset(monkeypatch)
    result = fd.edit_project_film(
        project_id,
        state["rev"],
        [{
            "op": "replace_unmatched",
            "clip": "u1",
            "asset_id": "asset-video-1",
            "source_in": 5,
        }],
        require_base=True,
        source="studio",
    )

    resolved = _find_clip(result["document"], "u1")
    assert resolved["tag"] == "video"
    assert resolved["id"] == "u1"
    assert resolved["attrs"]["id"] == "u1"
    assert resolved["attrs"]["at"] == "4"
    assert resolved["attrs"]["src"] == "../assets/replacement.mp4#t=5,8.5"
    assert resolved["attrs"]["data-asset-id"] == "asset-video-1"
    assert not any(key.startswith("data-unmatched-") for key in resolved["attrs"])
    assert result["ops"][0] == {
        "op": "replace_unmatched",
        "clip": "u1",
        "asset_id": "asset-video-1",
        "tag": "video",
        "at": "4",
        "duration": "3.5",
        "source_in": "5",
        "requirement": "Cavalry arrival",
        "reason": "NO_CANDIDATE",
    }

    undone = fd.undo_redo_project_film(project_id, result["rev"], "undo")
    restored = _find_clip(undone["document"], "u1")
    assert restored["tag"] == "unmatched"
    assert restored["attrs"]["data-unmatched-duration"] == "3.5"

    redone = fd.undo_redo_project_film(project_id, undone["rev"], "redo")
    assert _find_clip(redone["document"], "u1")["tag"] == "video"


def test_image_replacement_uses_the_slot_duration_and_zero_source_in(tmp_path, monkeypatch):
    project_id, state = _project(tmp_path, monkeypatch)
    monkeypatch.setattr(
        fd,
        "library_asset_clip",
        lambda project_id, asset_id, at, still_duration=5.0: _asset_clip(
            asset_id, at, tag="img", still_duration=still_duration
        ),
    )
    result = fd.edit_project_film(
        project_id,
        state["rev"],
        [{"op": "replace_unmatched", "clip": "u1", "asset_id": "asset-image-1"}],
        require_base=True,
        source="studio",
    )
    resolved = _find_clip(result["document"], "u1")
    assert resolved["tag"] == "img"
    assert resolved["attrs"]["src"] == "../assets/replacement.jpg#t=0,3.5"
    assert resolved["attrs"]["at"] == "4"


def test_replacement_rejects_short_audio_and_non_unmatched_assets(tmp_path, monkeypatch):
    project_id, state = _project(tmp_path, monkeypatch)
    monkeypatch.setattr(
        fd,
        "library_asset_clip",
        lambda project_id, asset_id, at, still_duration=5.0: _asset_clip(
            asset_id, at, duration=2.0
        ),
    )
    with pytest.raises(fd.FilmError) as short:
        fd.edit_project_film(
            project_id, state["rev"],
            [{"op": "replace_unmatched", "clip": "u1", "asset_id": "short-video"}],
            require_base=True, source="studio",
        )
    assert short.value.code == "UNMATCHED_REPLACEMENT_SOURCE_RANGE_UNAVAILABLE"
    assert fd.read_project_film(project_id)["rev"] == state["rev"]

    monkeypatch.setattr(
        fd,
        "library_asset_clip",
        lambda project_id, asset_id, at, still_duration=5.0: _asset_clip(
            asset_id, at, tag="audio", duration=20.0
        ),
    )
    with pytest.raises(fd.FilmError) as audio:
        fd.edit_project_film(
            project_id, state["rev"],
            [{"op": "replace_unmatched", "clip": "u1", "asset_id": "audio-asset"}],
            require_base=True, source="studio",
        )
    assert audio.value.code == "UNMATCHED_REPLACEMENT_ASSET_TYPE_UNSUPPORTED"

    with pytest.raises(fd.FilmError) as target:
        fd.edit_project_film(
            project_id, state["rev"],
            [{"op": "replace_unmatched", "clip": "clip-a", "asset_id": "video-asset"}],
            require_base=True, source="studio",
        )
    assert target.value.code == "UNMATCHED_REPLACEMENT_TARGET_INVALID"


def test_video_replacement_checks_the_real_media_duration(tmp_path, monkeypatch):
    project_id, state = _project(tmp_path, monkeypatch)
    _patch_video_asset(monkeypatch, duration=20.0, probed_duration=7.0)
    with pytest.raises(fd.FilmError) as exc:
        fd.edit_project_film(
            project_id, state["rev"],
            [{
                "op": "replace_unmatched", "clip": "u1",
                "asset_id": "asset-video-1", "source_in": 5,
            }],
            require_base=True, source="studio",
        )
    assert exc.value.code == "SOURCE_RANGE_OUT_OF_BOUNDS"
    assert fd.read_project_film(project_id)["rev"] == state["rev"]


def test_replacement_is_user_initiated_atomic_and_revision_bound(tmp_path, monkeypatch):
    project_id, state = _project(tmp_path, monkeypatch)
    def unexpected_resolve(*args, **kwargs):
        raise AssertionError("asset resolver must not run for rejected operations")
    monkeypatch.setattr(fd, "library_asset_clip", unexpected_resolve)

    with pytest.raises(fd.FilmError) as ai:
        fd.edit_project_film(
            project_id, state["rev"],
            [{"op": "replace_unmatched", "clip": "u1", "asset_id": "asset-video"}],
            require_base=True, source="ai_approved",
        )
    assert ai.value.code == "UNMATCHED_REPLACEMENT_REQUIRES_USER_ACTION"

    with pytest.raises(fd.FilmError) as atomic:
        fd.edit_project_film(
            project_id, state["rev"],
            [
                {"op": "replace_unmatched", "clip": "u1", "asset_id": "asset-video"},
                {"op": "remove", "clip": "clip-a"},
            ],
            require_base=True, source="studio",
        )
    assert atomic.value.code == "UNMATCHED_REPLACEMENT_MUST_BE_ATOMIC"

    with pytest.raises(fd.FilmError) as stale:
        fd.edit_project_film(
            project_id, "stale-revision",
            [{"op": "replace_unmatched", "clip": "u1", "asset_id": "asset-video"}],
            require_base=True, source="studio",
        )
    assert stale.value.code == "REVISION_CONFLICT"


def test_explicit_remove_of_unmatched_slot_is_undoable_and_redoable(tmp_path, monkeypatch):
    project_id, state = _project(tmp_path, monkeypatch)
    removed = fd.edit_project_film(
        project_id, state["rev"],
        [{"op": "remove", "clip": "u1"}],
        require_base=True, source="studio",
    )
    assert all(clip["id"] != "u1" for track in removed["document"]["tracks"] for clip in track["clips"])

    undone = fd.undo_redo_project_film(project_id, removed["rev"], "undo")
    assert _find_clip(undone["document"], "u1")["tag"] == "unmatched"

    redone = fd.undo_redo_project_film(project_id, undone["rev"], "redo")
    assert all(clip["id"] != "u1" for track in redone["document"]["tracks"] for clip in track["clips"])



def test_apply_ops_cannot_bypass_the_studio_asset_resolution_guard():
    document = fd.parse_film(UNMATCHED_SAMPLE)
    forged_replacement = {
        "id": "u1",
        "tag": "video",
        "attrs": {
            "id": "u1",
            "src": "../assets/forged.mp4#t=0,3.5",
            "at": "4",
            "data-asset-id": "forged-asset",
        },
    }
    with pytest.raises(fd.FilmError) as exc:
        fd.apply_ops(
            document,
            [{
                "op": "replace_unmatched",
                "clip": "u1",
                "asset_id": "forged-asset",
                "replacement": forged_replacement,
            }],
        )
    assert exc.value.code == "UNMATCHED_REPLACEMENT_REQUIRES_USER_ACTION"

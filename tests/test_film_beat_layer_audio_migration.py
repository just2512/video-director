"""Composition Beat layers and audio must become real FilmDocument clips."""
from __future__ import annotations

import json

from video_director import config, film_document as fd
from video_director.models import CompositionIR


def test_beat_layers_and_audio_are_migrated_and_tagged_without_duplicate_global_audio(tmp_path, monkeypatch):
    storage = tmp_path / "storage"
    monkeypatch.setenv("VIDEO_DIRECTOR_STORAGE_ROOT", str(storage))
    project_id = "beat-layer-audio-migration"
    project_root = config.project_dir(project_id)
    assets = project_root / "assets"
    assets.mkdir(parents=True, exist_ok=True)
    (assets / "base.png").write_bytes(b"not-decoded-by-migration")
    (assets / "overlay.png").write_bytes(b"not-decoded-by-migration")
    (assets / "effect.wav").write_bytes(b"not-decoded-by-migration")
    (assets / "manifest.json").write_text(json.dumps([
        {"id": "asset-base", "file": "assets/base.png", "type": "image"},
        {"id": "asset-overlay", "file": "assets/overlay.png", "type": "image"},
        {"id": "asset-sfx", "file": "assets/effect.wav", "type": "audio"},
    ]), encoding="utf-8")

    global_sfx = {
        "id": "sfx-shared", "type": "sfx", "asset_id": "asset-sfx",
        "start": 0.2, "duration": 0.3, "volume": 0.6, "source_in": 0,
    }
    ir = CompositionIR.model_validate({
        "project": {"width": 320, "height": 180, "fps": 30, "duration": 1},
        "scenes": [{
            "id": "scene-beats", "start": 0, "duration": 1, "text": "beat test",
            "layers": [{
                "id": "base-layer", "type": "image", "asset_id": "asset-base",
                "start": 0, "duration": 1,
            }],
            "beats": [{
                "id": "beat-hook", "role": "hook",
                "semantic_anchors": [{"id": "anchor-hook", "kind": "moment", "label": "开场强调"}],
                "layers": [{
                    "id": "beat-overlay", "type": "image", "asset_id": "asset-overlay",
                    "start": 0.25, "duration": 0.5, "fit_mode": "contain",
                }],
                "audio": [
                    global_sfx,
                    {**global_sfx, "volume": 0.2},
                ],
            }],
        }],
        "audio": [global_sfx],
    })

    result = fd.build_film_from_composition(project_id, ir)
    clips = [
        (track, clip)
        for track in result["document"]["tracks"]
        for clip in track["clips"]
    ]
    beat_layer_matches = [
        (track, clip) for track, clip in clips
        if clip["attrs"].get("data-source-id") == "beat-overlay"
    ]
    assert len(beat_layer_matches) == 1
    overlay_track, overlay_clip = beat_layer_matches[0]
    assert overlay_clip["attrs"]["data-source-beat-ids"] == '["beat-hook"]'
    assert overlay_clip["attrs"]["data-source-beat-roles"] == '["hook"]'
    assert json.loads(overlay_clip["attrs"]["data-source-semantic-anchors"]) == [{"id": "anchor-hook", "kind": "moment", "label": "开场强调"}]
    assert overlay_clip["attrs"]["data-source-beat-layer"] == "true"
    assert float(overlay_clip["attrs"]["at"]) == 0.25
    assert "object-fit:contain" in overlay_clip["attrs"]["style"]

    audio_matches = [
        clip for _, clip in clips
        if clip["attrs"].get("data-role") == "sfx" and (
            clip["attrs"].get("data-source-id") == "sfx-shared"
            or clip["attrs"].get("id", "").startswith("audio-beat-beat-hook-sfx-shared")
        )
    ]
    # Equal ID/content merges despite the normalized top-level track_id. A
    # same-ID clip with different volume is preserved as a second real clip.
    assert len(audio_matches) == 2
    original = next(clip for clip in audio_matches if clip["attrs"].get("id") == "audio-sfx-shared")
    distinct = next(clip for clip in audio_matches if clip is not original)
    assert original["attrs"]["data-source-beat-ids"] == '["beat-hook"]'
    assert original["attrs"]["data-source-beat-roles"] == '["hook"]'
    assert json.loads(original["attrs"]["data-source-semantic-anchors"]) == [{"id": "anchor-hook", "kind": "moment", "label": "开场强调"}]
    assert float(original["attrs"]["at"]) == 0.2
    assert float(original["attrs"]["volume"]) == 0.6
    assert float(distinct["attrs"]["volume"]) == 0.2
    assert any("ID 冲突但内容不同" in warning for warning in result["warnings"])
    assert not any("beats 分层内容未迁移" in warning for warning in result["warnings"])


def test_audio_lane_order_controls_film_track_order_not_clip_start(tmp_path, monkeypatch):
    storage = tmp_path / "storage"
    monkeypatch.setenv("VIDEO_DIRECTOR_STORAGE_ROOT", str(storage))
    project_id = "audio-lane-order-migration"
    root = config.project_dir(project_id)
    assets = root / "assets"
    assets.mkdir(parents=True, exist_ok=True)
    (assets / "tone.wav").write_bytes(b"not-decoded-by-migration")
    (assets / "base.png").write_bytes(b"not-decoded-by-migration")
    (assets / "manifest.json").write_text(json.dumps([
        {"id": "tone", "file": "assets/tone.wav", "type": "audio"},
        {"id": "base", "file": "assets/base.png", "type": "image"},
    ]), encoding="utf-8")

    ir = CompositionIR.model_validate({
        "project": {"width": 320, "height": 180, "fps": 24, "duration": 2},
        "scenes": [{
            "id": "scene", "start": 0, "duration": 2, "text": "lane order",
            "layers": [{
                "type": "image", "asset_id": "base", "start": 0, "duration": 2,
            }],
        }],
        "audio_tracks": [
            {"id": "lane-later", "name": "后置轨", "order": 9},
            {"id": "lane-first", "name": "前置轨", "order": 1},
        ],
        "audio": [
            {"id": "clip-early", "track_id": "lane-later", "type": "sfx",
             "asset_id": "tone", "start": 0, "duration": 0.2},
            {"id": "clip-late", "track_id": "lane-first", "type": "sfx",
             "asset_id": "tone", "start": 1, "duration": 0.2},
        ],
    })

    result = fd.build_film_from_composition(project_id, ir)
    audio_tracks = [
        track for track in result["document"]["tracks"]
        if track.get("clips") and track["clips"][0].get("tag") == "audio"
    ]
    assert [track["attrs"]["data-label"] for track in audio_tracks] == ["前置轨", "后置轨"]
    assert [track["attrs"]["data-source-track-order"] for track in audio_tracks] == ["1", "9"]
    assert [track["clips"][0]["attrs"]["data-source-id"] for track in audio_tracks] == [
        "clip-late", "clip-early",
    ]


def test_migrated_generated_narration_omits_synthetic_asset_id_and_keeps_metadata(
        tmp_path, monkeypatch):
    """Project synthesis narration is a local file; no Catalog identity is invented."""
    storage = tmp_path / "storage"
    monkeypatch.setenv("VIDEO_DIRECTOR_STORAGE_ROOT", str(storage))
    project_id = "narration-synthetic-identity"
    root = config.project_dir(project_id)
    audio_dir = root / "audio"
    audio_dir.mkdir(parents=True, exist_ok=True)
    (audio_dir / "narration.mp3").write_bytes(b"synthesized-narration")
    assets = root / "assets"
    assets.mkdir(parents=True, exist_ok=True)
    (assets / "still.png").write_bytes(b"not-decoded-by-migration")
    (assets / "manifest.json").write_text(json.dumps([
        {"id": "still-asset", "file": "assets/still.png", "type": "image"},
    ]), encoding="utf-8")

    ir = CompositionIR.model_validate({
        "project": {"width": 320, "height": 180, "fps": 24, "duration": 2},
        "scenes": [{
            "id": "scene-a", "start": 0, "duration": 2, "text": "旁白测试",
            "layers": [{
                "id": "still-layer", "type": "image", "asset_id": "still-asset",
                "start": 0, "duration": 2,
            }],
        }],
        "audio_tracks": [{
            "id": "audio-narration", "name": "旁白", "order": 0,
        }],
        "audio": [{
            "id": "narration-track", "track_id": "audio-narration",
            "type": "narration", "asset_id": None, "start": 0, "duration": 2,
            "source_in": 0, "source_out": 2, "volume": 0.75,
            "fadeIn": 0.1, "fadeOut": 0.2,
        }],
    })

    result = fd.build_film_from_composition(project_id, ir)
    narration_clips = [
        clip for track in result["document"]["tracks"]
        for clip in track.get("clips", [])
        if clip["attrs"].get("data-role") == "narration"
    ]
    assert len(narration_clips) == 1
    attrs = narration_clips[0]["attrs"]
    assert attrs["id"] == "audio-narration-track"
    assert attrs["src"] == "audio/narration.mp3#t=0,2"
    assert attrs["data-role"] == "narration"
    assert attrs["data-source-id"] == "narration-track"
    assert attrs["data-source-track-id"] == "audio-narration"
    assert float(attrs["at"]) == 0.0
    assert float(attrs["volume"]) == 0.75
    assert attrs.get("fade") == "0.1,0.2"
    assert "data-asset-id" not in attrs

    # The serialized authoritative timeline must also omit the synthetic attr.
    reparsed = fd.parse_film(fd.serialize_film(result["document"]))
    reparsed_narration = [
        clip for track in reparsed["tracks"] for clip in track.get("clips", [])
        if clip["attrs"].get("data-role") == "narration"
    ]
    assert len(reparsed_narration) == 1
    assert "data-asset-id" not in reparsed_narration[0]["attrs"]


def test_migrated_narration_with_real_asset_id_keeps_asset_identity(tmp_path, monkeypatch):
    storage = tmp_path / "storage"
    monkeypatch.setenv("VIDEO_DIRECTOR_STORAGE_ROOT", str(storage))
    project_id = "narration-real-identity"
    root = config.project_dir(project_id)
    assets = root / "assets"
    assets.mkdir(parents=True, exist_ok=True)
    (assets / "still.png").write_bytes(b"not-decoded-by-migration")
    (assets / "narration.wav").write_bytes(b"real-narration")
    (assets / "manifest.json").write_text(json.dumps([
        {"id": "still-asset", "file": "assets/still.png", "type": "image"},
        {"id": "narration-real", "file": "assets/narration.wav", "type": "audio"},
    ]), encoding="utf-8")

    ir = CompositionIR.model_validate({
        "project": {"width": 320, "height": 180, "fps": 24, "duration": 1},
        "scenes": [{
            "id": "scene-a", "start": 0, "duration": 1, "text": "真实旁白资产",
            "layers": [{
                "id": "still-layer", "type": "image", "asset_id": "still-asset",
                "start": 0, "duration": 1,
            }],
        }],
        "audio": [{
            "id": "narration-real-track", "type": "narration",
            "asset_id": "narration-real", "start": 0, "duration": 1,
            "source_in": 0, "source_out": 1, "volume": 0.9,
        }],
    })

    result = fd.build_film_from_composition(project_id, ir)
    narration_clips = [
        clip for track in result["document"]["tracks"]
        for clip in track.get("clips", [])
        if clip["attrs"].get("data-role") == "narration"
    ]
    assert len(narration_clips) == 1
    attrs = narration_clips[0]["attrs"]
    assert attrs["src"] == "assets/narration.wav#t=0,1"
    assert attrs["data-asset-id"] == "narration-real"
    assert float(attrs["volume"]) == 0.9

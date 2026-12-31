"""Regression tests for settled opacity geq elision in the renderer.

The production fix must not change pixels: opaque stills, RGBA stills with
alpha, and video layers are compared against the legacy all-frames geq path
(framemd5).  Compiler metadata and filter construction cover the fallback
branches (fade-out, unknown metadata, settle outside the clip).
"""
from __future__ import annotations

import subprocess
from pathlib import Path

from PIL import Image

from video_director import renderer
from video_director.models import AssetRef, Layer, LayerType
from video_director.registries.motion_compiler import (
    compile_layer_motion,
    compile_motion_to_ffmpeg,
)


def _ffmpeg_run(args: list[str]) -> None:
    completed = subprocess.run(
        [renderer._ffmpeg(), "-y", "-v", "error", *args],
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    assert completed.returncode == 0, completed.stderr


def _still(path: Path, color: str, *, rgba: bool = False) -> Path:
    source = f"color=c={color}:s=96x64:d=1,format=rgba" if rgba else f"color=c={color}:s=96x64:d=1"
    _ffmpeg_run(["-f", "lavfi", "-i", source, "-frames:v", "1", str(path)])
    return path


def _video(path: Path) -> Path:
    _ffmpeg_run([
        "-f", "lavfi", "-i", "testsrc2=s=96x64:r=24:d=1",
        "-c:v", "libx264", "-pix_fmt", "yuv420p", str(path),
    ])
    return path


def _framemd5(path: Path) -> list[str]:
    completed = subprocess.run(
        [renderer._ffmpeg(), "-v", "error", "-i", str(path), "-f", "framemd5", "-"],
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    assert completed.returncode == 0, completed.stderr
    return [line for line in completed.stdout.splitlines() if line and not line.startswith("#")]


def test_compile_motion_exposes_opacity_settle_metadata():
    fade = compile_motion_to_ffmpeg("motion.rise-fade", None, 0.55, 1080, 1920, fps=30)
    assert fade["opacity_final_value"] == 1.0
    assert fade["opacity_settled_at"] == 0.55

    card = compile_motion_to_ffmpeg("motion.card-assemble", None, 0.8, 1080, 1920, fps=30)
    assert card["opacity_final_value"] == 1.0
    assert card["opacity_settled_at"] == 0.8

    fade_out = compile_motion_to_ffmpeg("motion.fade-out", None, 0.5, 1080, 1920, fps=30)
    assert fade_out["opacity_final_value"] == 0.0
    assert fade_out["opacity_settled_at"] == 0.5

    no_opacity = compile_motion_to_ffmpeg("motion.slide-left", None, 0.5, 1080, 1920, fps=30)
    assert no_opacity["opacity_final_value"] is None
    assert no_opacity["opacity_settled_at"] is None

    layer = Layer(
        type=LayerType.image,
        asset_id="img",
        duration=10.0,
        motion_recipe_id="motion.card-assemble",
        motion_version="1.0.0",
        motion_instance={"duration": 0.8, "parameters": {}},
    )
    compiled = compile_layer_motion(layer, 1080, 1920, fps=30)
    assert compiled is not None
    assert compiled["opacity_final_value"] == 1.0
    assert compiled["opacity_settled_at"] == 0.8


def test_opacity_filter_enables_settle_only_for_fully_opaque_entrance():
    entrance = {
        "opacity_expr": "if(lt(T,0.800),T/0.800,1.0000)",
        "opacity_final_value": 1.0,
        "opacity_settled_at": 0.8,
    }
    optimized = renderer._opacity_alpha_filter(entrance, 10.0)
    assert ":enable='lt(t,0.800)'" in optimized
    assert ",lut=a=255:enable='gte(t,0.800)'" in optimized

    # Fade-out, unknown metadata and settle outside the clip keep legacy geq.
    for comp, clip_duration in [
        ({**entrance, "opacity_final_value": 0.0}, 10.0),
        ({**entrance, "opacity_settled_at": None}, 10.0),
        ({**entrance, "opacity_final_value": None}, 10.0),
        (entrance, 0.8),
        (entrance, 0.5),
        ({"opacity_expr": "0.5"}, 10.0),
    ]:
        legacy = renderer._opacity_alpha_filter(comp, clip_duration)
        assert "enable='lt(t," not in legacy
        assert ",lut=a=255" not in legacy


def test_image_opacity_fade_in_matches_legacy_frames_for_opaque_and_rgba(tmp_path: Path):
    motion_comp = compile_motion_to_ffmpeg("motion.fade-in", None, 0.55, 96, 64, fps=24)
    legacy_comp = {**motion_comp, "opacity_settled_at": None}
    for name, color, rgba in [("opaque", "0x336699", False), ("alpha50", "red@0.5", True)]:
        still = _still(tmp_path / f"{name}.png", color, rgba=rgba)
        if rgba:
            with Image.open(still) as image:
                assert image.mode == "RGBA"
                assert image.getpixel((0, 0))[3] < 255
        asset = AssetRef(id=name, type="image", file=str(still), width=96, height=64)
        optimized_out = tmp_path / f"{name}-optimized.mp4"
        legacy_out = tmp_path / f"{name}-legacy.mp4"
        renderer._render_image_layer_alpha_composite(
            asset, str(optimized_out), 96, 64, 24, 24, motion_comp
        )
        renderer._render_image_layer_alpha_composite(
            asset, str(legacy_out), 96, 64, 24, 24, legacy_comp
        )
        assert _framemd5(optimized_out) == _framemd5(legacy_out), name


def test_image_fade_out_keeps_legacy_filter_path(tmp_path: Path):
    still = _still(tmp_path / "white.png", "white")
    motion_comp = compile_motion_to_ffmpeg("motion.fade-out", None, 0.5, 96, 64, fps=24)
    assert still.is_file()
    assert ":enable='lt(t," not in renderer._opacity_alpha_filter(motion_comp, 1.0)


def test_video_opacity_fade_in_matches_legacy_frames(tmp_path: Path):
    clip = _video(tmp_path / "clip.mp4")
    asset = AssetRef(
        id="clip", type="video", file=str(clip), width=96, height=64, duration=1.0, fps=24,
    )
    layer = Layer(
        type=LayerType.video,
        asset_id="clip",
        duration=1.0,
        source_in=0.0,
        source_out=1.0,
        speed=1.0,
        motion_recipe_id="motion.fade-in",
        motion_version="1.0.0",
        motion_instance={"duration": 0.55, "parameters": {}},
    )
    motion_comp = compile_motion_to_ffmpeg("motion.fade-in", None, 0.55, 96, 64, fps=24)
    legacy_comp = {**motion_comp, "opacity_settled_at": None}
    optimized_out = tmp_path / "video-optimized.mp4"
    legacy_out = tmp_path / "video-legacy.mp4"
    renderer._render_video_layer_alpha_composite(
        layer, asset, str(optimized_out), 96, 64, 24, motion_comp
    )
    renderer._render_video_layer_alpha_composite(
        layer, asset, str(legacy_out), 96, 64, 24, legacy_comp
    )
    assert _framemd5(optimized_out) == _framemd5(legacy_out)

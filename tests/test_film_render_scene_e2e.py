from __future__ import annotations

from pathlib import Path
import json
import subprocess

import pytest
from PIL import Image


def _write_html_film_project(tmp_path: Path, monkeypatch) -> tuple[str, str]:
    from video_director import config, film_document as fd

    monkeypatch.setenv("VIDEO_DIRECTOR_STORAGE_ROOT", str(tmp_path / "composer"))
    project_id = "html-scene-e2e"
    project = config.project_dir(project_id)
    (project / "scenes").mkdir(parents=True, exist_ok=True)
    (project / "assets").mkdir(parents=True, exist_ok=True)
    Image.new("RGB", (20, 20), (255, 0, 0)).save(project / "assets" / "moving-red.png")
    Image.new("RGB", (20, 20), (0, 0, 255)).save(project / "assets" / "moving-blue.png")
    film_html = '''<!doctype html>
<html><head><meta charset="utf-8"><meta name="viewport" content="width=160,height=90">
<style>html,body{margin:0;width:100%;height:100%;overflow:hidden}</style></head>
<body><section id="visual" data-label="网页镜头">
<iframe id="scene-opening" src="scenes/opening.html#t=0,1" at="0"
 style="left:0px;top:0px;width:160px;height:90px"></iframe>
</section>
<section id="moving-red-track" data-label="红色动态蒙版层">
<img id="moving-red" src="assets/moving-red.png#t=0,1" at="0"
 data-film-transform='{"x":0.125,"y":0.5,"scale":1,"rotation":0,"opacity":1,"anchor":"center","stage_width":160,"stage_height":90,"base_width":20,"base_height":20}'
 data-film-keyframes='[{"property":"x","keyframes":[{"at":0,"value":0.125,"easing":"linear"},{"at":1,"value":0.75,"easing":"linear"}]},{"property":"camera_x","keyframes":[{"at":0,"value":0.5,"easing":"linear"},{"at":1,"value":0.45,"easing":"linear"}]},{"property":"camera_scale","keyframes":[{"at":0,"value":1,"easing":"linear"},{"at":1,"value":1.1,"easing":"linear"}]}]'
 data-film-mask-keyframes='[{"at":0,"easing":"linear","value":[[0,0],[0.55,0],[0.55,1],[0,1]]},{"at":1,"easing":"linear","value":[[0.45,0],[1,0],[1,1],[0.45,1]]}]'
 style="left:10px;top:35px;width:20px;height:20px;opacity:1;object-fit:contain;transform-origin:50% 50%;rotate:0deg"/>
</section>
<section id="moving-blue-track" data-label="非线性贝塞尔验证层">
<img id="moving-blue" src="assets/moving-blue.png#t=0,1" at="0"
 data-film-transform='{"x":0.125,"y":0.15,"scale":1,"rotation":0,"opacity":1,"anchor":"center","stage_width":160,"stage_height":90,"base_width":20,"base_height":20}'
 data-film-keyframes='[{"property":"x","keyframes":[{"at":0,"value":0.125,"easing":"linear"},{"at":1,"value":0.75,"easing":{"type":"bezier","x1":0.42,"y1":0,"x2":0.58,"y2":1}}]}]'
 style="left:10px;top:0px;width:20px;height:20px;opacity:1;object-fit:contain;transform-origin:50% 50%;rotate:0deg"/>
</section></body></html>'''
    scene_html = '''<!doctype html>
<html><head><meta charset="utf-8"><style>
html,body{margin:0;width:100%;height:100%;overflow:hidden}
#background{position:fixed;inset:0;background:#112233}
#title{position:fixed;left:8px;top:8px;color:#ffffff;font:700 14px sans-serif}
</style></head><body>
<div id="background"></div><h1 id="title">Opening</h1>
<script>
window.film={duration:1,ready:document.fonts.ready,frame:function(t){
  document.getElementById('background').style.backgroundColor=t<0.25?'rgb(17,34,51)':'rgb(51,34,17)';
  document.getElementById('title').textContent=t<0.25?'Opening':'Second beat';
}};
</script></body></html>'''
    (project / fd.FILM_NAME).write_text(film_html, encoding="utf-8")
    (project / "scenes" / "opening.html").write_text(scene_html, encoding="utf-8")
    state = fd.read_project_film(project_id)
    assert state["exists"]
    return project_id, state["rev"]


def test_render_resource_snapshot_pins_recursive_dependencies_and_rejects_changed_sources(tmp_path, monkeypatch):
    import os
    import threading
    from urllib.error import HTTPError
    from urllib.request import urlopen

    from video_director import config, film_document as fd, film_render
    from video_director.film_resource_snapshot import ResourceSnapshotError

    project_id, _revision = _write_html_film_project(tmp_path, monkeypatch)
    project = config.project_dir(project_id)
    scene = project / "scenes" / "opening.html"
    scene.write_text(
        scene.read_text(encoding="utf-8").replace(
            "</head>", '<link rel="stylesheet" href="theme.css"></head>'
        ).replace(
            "</body>", '<img src="../assets/palette.svg" alt="palette"></body>'
        ),
        encoding="utf-8",
    )
    css = project / "scenes" / "theme.css"
    css.write_text("#background{background-image:url('../assets/palette.svg')}\n", encoding="utf-8")
    palette = project / "assets" / "palette.svg"
    original_svg = '<svg xmlns="http://www.w3.org/2000/svg"><rect fill="#111111" width="4" height="4"/></svg>'
    changed_svg = original_svg.replace("#111111", "#222222")
    assert len(original_svg) == len(changed_svg)
    palette.write_text(original_svg, encoding="utf-8")

    state = fd.read_project_film(project_id)
    work_root = project / "render" / "snapshot-test.work"
    work_root.mkdir(parents=True)
    snapshot = film_render._snapshot_project_resources(project_id, state["doc"], work_root / "resources")

    assert snapshot.path_for("scenes/opening.html").is_file()
    assert snapshot.path_for("scenes/theme.css").is_file()
    assert snapshot.path_for("assets/palette.svg").read_text(encoding="utf-8") == original_svg
    report = snapshot.report()
    assert report["resource_count"] >= 5
    assert report["bytes_copied"] >= len(original_svg)
    assert report["copy_elapsed_ms"] >= 0

    server = film_render._RenderHTTPServer(("127.0.0.1", 0), project_id, snapshot)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        base = f"http://127.0.0.1:{server.server_address[1]}"
        with urlopen(base + f"/media?project_id={project_id}&src=assets/palette.svg") as response:
            assert response.status == 200
            assert response.read().decode("utf-8") == original_svg
        try:
            urlopen(base + f"/media?project_id={project_id}&src=assets/not-pinned.svg")
        except HTTPError as exc:
            assert exc.code == 404
        else:
            raise AssertionError("unregistered dynamic resources must fail closed")
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)

    before = palette.stat()
    palette.write_text(changed_svg, encoding="utf-8")
    os.utime(palette, ns=(before.st_atime_ns, before.st_mtime_ns))
    # The server continues to serve the immutable copied bytes, while publication
    # rejects the source change even though size and mtime were restored.
    assert snapshot.path_for("assets/palette.svg").read_text(encoding="utf-8") == original_svg
    with pytest.raises(ResourceSnapshotError, match="changed before publication"):
        snapshot.validate_sources()

    output_dir = project / "render"
    output_dir.mkdir(exist_ok=True)
    output_temp = work_root / "final.mp4"
    output_temp.write_bytes(b"candidate-mp4")
    output = output_dir / "film-final-test-revision.mp4"
    qc_report = {"source_revision": "test-revision", "status": "PASS"}
    with pytest.raises(film_render.FilmRenderError) as error:
        film_render._publish_render_artifacts(
            project_id, "test-revision", output_temp, output, qc_report, work_root, snapshot
        )
    assert error.value.code == "RESOURCE_REVISION_CONFLICT"
    assert not output.exists()
    assert not (project / "qc" / "film-final-test-revision.json").exists()


def test_render_snapshot_preflight_failure_cleans_partial_workdir(tmp_path, monkeypatch):
    from video_director import config, film_render

    project_id, revision = _write_html_film_project(tmp_path, monkeypatch)
    project = config.project_dir(project_id)
    (project / "assets" / "moving-red.png").unlink()

    with pytest.raises(film_render.FilmRenderError) as error:
        film_render.render_project_film(project_id, expected_revision=revision, fps=2)

    assert error.value.code == "RESOURCE_SNAPSHOT_FAILED"
    render_dir = project / "render"
    assert not list(render_dir.glob(f".film-render-{revision}-*.work"))


def test_film_render_accepts_frame_driven_html_scene_and_pins_revision(tmp_path, monkeypatch):
    pytest.importorskip("playwright.sync_api")
    from video_director import film_document as fd, film_render, prober, renderer

    try:
        renderer._ffmpeg()
    except Exception as exc:  # pragma: no cover - environment-dependent binary
        pytest.skip(f"FFmpeg is unavailable in this environment: {exc}")

    project_id, revision = _write_html_film_project(tmp_path, monkeypatch)
    # Four exported timestamps have exact corresponding browser-look samples; 0.99 remains a near-endpoint keyframe/mask check.
    sample_times = [0.0, 0.25, 0.5, 0.75, 0.99]
    look = film_render.look_project_film(project_id, expected_revision=revision, times=sample_times)
    assert look["ok"] is True
    assert look["revision"] == revision
    assert look["determinism_status"] == "PASS"
    assert Path(look["image_path"]).is_file()

    # The migrated FilmRuntime must apply frame(t)-driven Transform keyframes
    # to the actual rendered element, not merely persist the JSON attributes.
    with Image.open(look["image_path"]) as contact_sheet:
        sheet = contact_sheet.convert("RGB")
        # look sheets use at most three 640x360 tiles per row, with a 28px label band.
        assert sheet.width >= 1920 and sheet.height >= 776

        def red_centroid_xy(tile, *, minimum_pixels=200):
            pixels = [
                (x, y)
                for y in range(tile.height)
                for x in range(tile.width)
                if (lambda rgb: rgb[0] > 220 and rgb[1] < 60 and rgb[2] < 60)(tile.getpixel((x, y)))
            ]
            assert len(pixels) >= minimum_pixels, (
                f"red moving layer is absent from the sample ({len(pixels)} pixels)"
            )
            return (
                sum(x for x, _ in pixels) / len(pixels),
                sum(y for _, y in pixels) / len(pixels),
            )

        def red_centroid(tile):
            return red_centroid_xy(tile)[0]

        def blue_centroid_xy(tile, *, minimum_pixels=200):
            pixels = [
                (x, y)
                for y in range(tile.height)
                for x in range(tile.width)
                if (lambda rgb: rgb[2] > 220 and rgb[0] < 60 and rgb[1] < 80)(tile.getpixel((x, y)))
            ]
            assert len(pixels) >= minimum_pixels, (
                f"blue Bezier layer is absent from the sample ({len(pixels)} pixels)"
            )
            return (
                sum(x for x, _ in pixels) / len(pixels),
                sum(y for _, y in pixels) / len(pixels),
            )

        def bezier_progress(progress):
            # Match film-runtime.js filmBezierEase() for cubic-bezier(.42, 0, .58, 1).
            x = min(1.0, max(0.0, float(progress)))
            x1, y1, x2, y2 = 0.42, 0.0, 0.58, 1.0
            def cubic(u, first, second):
                inverse = 1.0 - u
                return 3 * inverse * inverse * u * first + 3 * inverse * u * u * second + u * u * u
            if x <= 0 or x >= 1:
                return x
            low, high = 0.0, 1.0
            for _ in range(28):
                middle = (low + high) * 0.5
                if cubic(middle, x1, x2) < x:
                    low = middle
                else:
                    high = middle
            return min(1.0, max(0.0, cubic((low + high) * 0.5, y1, y2)))

        first_tile = sheet.crop((0, 0, 640, 360))
        quarter_tile = sheet.crop((640, 0, 1280, 360))
        second_tile = sheet.crop((1280, 0, 1920, 360))
        # The fourth and fifth samples wrap to row two (cell height = 360 + 28).
        threequarter_tile = sheet.crop((0, 388, 640, 748))
        third_tile = sheet.crop((640, 388, 1280, 748))
        first_center, _ = red_centroid_xy(first_tile)
        quarter_center, _ = red_centroid_xy(quarter_tile)
        second_center, second_center_y = red_centroid_xy(second_tile)
        threequarter_center, _ = red_centroid_xy(threequarter_tile)
        third_center, _ = red_centroid_xy(third_tile)

        # This unmasked blue layer isolates actual Bezier interpolation from the
        # red layer's independently animated composition mask and camera transform.
        look_samples = [
            (0.0, first_tile),
            (0.25, quarter_tile),
            (0.5, second_tile),
            (0.75, threequarter_tile),
        ]
        blue_centers = {}
        for timestamp, tile in look_samples:
            blue_x, _ = blue_centroid_xy(tile)
            blue_center = blue_x / 4.0
            expected_x = (0.125 + (0.75 - 0.125) * bezier_progress(timestamp)) * 160.0
            assert abs(blue_center - expected_x) <= 1.5, {
                "source": "browser look", "timestamp": timestamp,
                "expected_bezier_center": expected_x, "observed_center": blue_center,
            }
            linear_center = (0.125 + (0.75 - 0.125) * timestamp) * 160.0
            if timestamp in (0.25, 0.75):
                assert abs(blue_center - linear_center) >= 5.0, {
                    "timestamp": timestamp, "bezier_center": blue_center,
                    "linear_center": linear_center,
                }
            blue_centers[timestamp] = blue_center

        assert quarter_center > first_center + 40, (
            f"Transform keyframes were not applied at t=0.25s: {first_center=}, {quarter_center=}"
        )
        assert second_center > first_center + 150, (
            f"Transform keyframes were not applied at t=0.5s: {first_center=}, {second_center=}"
        )
        assert threequarter_center > quarter_center + 40, (
            f"Transform keyframes were not applied at t=0.75s: {quarter_center=}, {threequarter_center=}"
        )
        assert third_center - first_center > 150, (
            f"Transform keyframes were not applied at t=0.99s: {first_center=}, {third_center=}"
        )
        # The mask is left-half at t=0 and right-half at t=1. Normalize measured
        # centroids back to the 160px composition space and relative to the known
        # transform centers; opposite-signed offsets prove frame(t) applied the
        # dynamic polygon rather than merely saving its keyframes.
        first_offset = first_center / 4.0 - 20.0
        final_time = 0.99
        final_x = 0.125 + (0.75 - 0.125) * final_time
        final_camera_x = 0.5 + (0.45 - 0.5) * final_time
        final_camera_scale = 1.0 + (1.1 - 1.0) * final_time
        expected_final_center = (
            0.5 + (final_x - final_camera_x) * final_camera_scale
        ) * 160.0
        third_offset = third_center / 4.0 - expected_final_center
        preview_scene_pixel = second_tile.getpixel((600, 320))
        assert first_offset < -2.0, f"left-half mask wasn't applied at t=0: offset={first_offset}"
        assert third_offset > 2.0, f"right-half mask wasn't applied at t={final_time}: offset={third_offset}"

    state = fd.read_project_film(project_id)
    result = film_render.render_project_film(project_id, state["rev"], fps=4)
    output = Path(result["mp4_path"])
    assert result["ok"] is True
    assert result["rendered_revision"] == revision
    assert result["current"] is True
    assert output.is_file() and output.stat().st_size > 0
    probe = prober.probe_media(str(output))
    assert probe.has_video_stream is True
    assert probe.duration is not None and abs(float(probe.duration) - 1.0) <= 0.15

    # Compare each encoded frame at 0.00/0.25/0.50/0.75 seconds to the
    # corresponding independently captured browser-look tile.
    exported_pattern = tmp_path / "exported-frame-%02d.png"
    extracted = subprocess.run(
        [
            renderer._ffmpeg(), "-y", "-loglevel", "error", "-i", str(output),
            "-vf", r"select=between(n\,0\,3)", "-fps_mode", "passthrough", "-frames:v", "4",
            str(exported_pattern),
        ],
        capture_output=True, text=True, timeout=45,
    )
    assert extracted.returncode == 0, extracted.stderr[-2000:]

    expected_samples = [
        (0.0, first_tile),
        (0.25, quarter_tile),
        (0.5, second_tile),
        (0.75, threequarter_tile),
    ]
    for frame_index, (timestamp, look_tile) in enumerate(expected_samples):
        exported_frame_path = tmp_path / f"exported-frame-{frame_index + 1:02d}.png"
        assert exported_frame_path.is_file() and exported_frame_path.stat().st_size > 0, {
            "frame_index": frame_index, "timestamp": timestamp,
            "files": sorted(path.name for path in tmp_path.glob("exported-frame-*.png")),
        }
        with Image.open(exported_frame_path) as exported:
            encoded_frame = exported.convert("RGB")
            assert encoded_frame.size == (160, 90), encoded_frame.size
            encoded_center_x, encoded_center_y = red_centroid_xy(encoded_frame, minimum_pixels=40)
            encoded_blue_x, _ = blue_centroid_xy(encoded_frame, minimum_pixels=40)
            look_blue_raw_x, _ = blue_centroid_xy(look_tile)
            look_blue_x = look_blue_raw_x / (look_tile.width / encoded_frame.width)
            assert abs(encoded_blue_x - look_blue_x) <= 1.5, {
                "timestamp": timestamp, "look_bezier_center": look_blue_x,
                "encoded_bezier_center": encoded_blue_x,
            }
            look_center_raw_x, look_center_raw_y = red_centroid_xy(look_tile)
            look_center_x = look_center_raw_x / (look_tile.width / encoded_frame.width)
            look_center_y = look_center_raw_y / (look_tile.height / encoded_frame.height)
            assert abs(encoded_center_x - look_center_x) <= 3.5, {
                "timestamp": timestamp, "look_center_x": look_center_x, "encoded_center_x": encoded_center_x,
            }
            assert abs(encoded_center_y - look_center_y) <= 3.5, {
                "timestamp": timestamp, "look_center_y": look_center_y, "encoded_center_y": encoded_center_y,
            }
            look_scene_pixel = look_tile.getpixel((600, 320))
            encoded_scene_pixel = encoded_frame.getpixel((150, 80))
            assert max(abs(int(look_channel) - int(encoded_channel))
                       for look_channel, encoded_channel in zip(look_scene_pixel, encoded_scene_pixel)) <= 18, {
                "timestamp": timestamp, "look_scene_pixel": look_scene_pixel,
                "encoded_scene_pixel": encoded_scene_pixel,
            }




def test_adjacent_clip_fades_match_browser_look_and_exported_mp4_frames(tmp_path, monkeypatch):
    """Fade-out/fade-in opacity is identical in browser preview and actual MP4 frames."""
    pytest.importorskip("playwright.sync_api")
    from video_director import config, film_document as fd, film_render, prober, renderer

    try:
        renderer._ffmpeg()
    except Exception as exc:  # pragma: no cover - environment-dependent binary
        pytest.skip(f"FFmpeg is unavailable in this environment: {exc}")

    project_id, _ = _write_html_film_project(tmp_path, monkeypatch)
    project = config.project_dir(project_id)
    (project / "assets").mkdir(parents=True, exist_ok=True)
    Image.new("RGB", (160, 90), (255, 0, 0)).save(project / "assets" / "fade-red.png")
    Image.new("RGB", (160, 90), (0, 0, 255)).save(project / "assets" / "fade-blue.png")

    film_path = project / fd.FILM_NAME
    film_path.write_text(
        """<!doctype html>
<html><head><meta charset="utf-8"><meta name="viewport" content="width=160,height=90">
<style>html,body{margin:0;width:100%;height:100%;overflow:hidden;background:#050505}</style></head>
<body><section id="video-main" data-label="淡化衔接">
  <img id="fade-red" src="assets/fade-red.png#t=0,1" at="0" fade="0,0.5"
       style="left:0px;top:0px;width:160px;height:90px;object-fit:fill"/>
  <img id="fade-blue" src="assets/fade-blue.png#t=0,1" at="1" fade="0.5,0"
       style="left:0px;top:0px;width:160px;height:90px;object-fit:fill"/>
</section></body></html>""",
        encoding="utf-8",
    )
    state = fd.read_project_film(project_id)
    assert state["exists"], state
    fade_clips = {clip["id"]: clip for track in state["doc"]["tracks"] for clip in track["clips"]}
    assert fd._parse_fade(fade_clips["fade-red"]["attrs"]["fade"]) == (0.0, 0.5)
    assert fd._parse_fade(fade_clips["fade-blue"]["attrs"]["fade"]) == (0.5, 0.0)
    revision = state["rev"]
    look_times = [0.25, 0.75, 1.25, 1.75]
    look = film_render.look_project_film(
        project_id, expected_revision=revision, times=look_times
    )
    assert look["ok"] is True, look
    assert look["revision"] == revision
    assert look["determinism_status"] == "PASS"
    with Image.open(look["image_path"]) as contact_sheet:
        sheet = contact_sheet.convert("RGB")
        tiles = [
            sheet.crop((0, 0, 640, 360)),
            sheet.crop((640, 0, 1280, 360)),
            sheet.crop((1280, 0, 1920, 360)),
            sheet.crop((0, 388, 640, 748)),
        ]
        look_pixels = [tile.getpixel((320, 180)) for tile in tiles]

    full_red, half_red, half_blue, full_blue = look_pixels
    assert full_red[0] > 220 and full_red[1] < 35 and full_red[2] < 35, full_red
    assert 70 < half_red[0] < full_red[0] - 45, half_red
    assert half_red[2] < 35, half_red
    assert full_blue[2] > 220 and full_blue[0] < 35 and full_blue[1] < 35, full_blue
    assert 70 < half_blue[2] < full_blue[2] - 45, half_blue
    assert half_blue[0] < 35, half_blue

    result = film_render.render_project_film(project_id, revision, fps=4)
    output = Path(result["mp4_path"])
    assert result["ok"] is True, result
    assert result["rendered_revision"] == revision
    assert result["current"] is True
    assert output.is_file() and output.stat().st_size > 0
    probe = prober.probe_media(str(output))
    assert probe.has_video_stream is True
    assert probe.duration is not None and abs(float(probe.duration) - 2.0) <= 0.15

    # Frames n=1,3,5,7 correspond to the exact preview times 0.25,0.75,1.25,1.75.
    pattern = tmp_path / "fade-export-%02d.png"
    extracted = subprocess.run(
        [
            renderer._ffmpeg(), "-y", "-loglevel", "error", "-i", str(output),
            "-vf", r"select=eq(n\,1)+eq(n\,3)+eq(n\,5)+eq(n\,7)",
            "-fps_mode", "passthrough", "-frames:v", "4", str(pattern),
        ],
        capture_output=True, text=True, timeout=45,
    )
    assert extracted.returncode == 0, extracted.stderr[-2000:]

    for index, (timestamp, look_pixel) in enumerate(zip(look_times, look_pixels), start=1):
        frame_path = tmp_path / f"fade-export-{index:02d}.png"
        assert frame_path.is_file() and frame_path.stat().st_size > 0, {
            "timestamp": timestamp,
            "files": sorted(path.name for path in tmp_path.glob("fade-export-*.png")),
        }
        with Image.open(frame_path) as frame:
            exported = frame.convert("RGB")
            assert exported.size == (160, 90), exported.size
            exported_pixel = exported.getpixel((80, 45))
            assert max(abs(int(a) - int(b)) for a, b in zip(look_pixel, exported_pixel)) <= 20, {
                "timestamp": timestamp,
                "browser_look_pixel": look_pixel,
                "exported_mp4_pixel": exported_pixel,
            }



def test_visual_crossfade_overlap_matches_browser_look_and_exported_mp4_frames(tmp_path, monkeypatch):
    """The overlapped visual crossfade renders the same frame pixels in look and final MP4."""
    pytest.importorskip("playwright.sync_api")
    from video_director import config, film_document as fd, film_render, prober, renderer

    try:
        renderer._ffmpeg()
    except Exception as exc:  # pragma: no cover - environment-dependent binary
        pytest.skip(f"FFmpeg is unavailable in this environment: {exc}")

    project_id, _ = _write_html_film_project(tmp_path, monkeypatch)
    project = config.project_dir(project_id)
    (project / "assets").mkdir(parents=True, exist_ok=True)
    Image.new("RGB", (160, 90), (255, 0, 0)).save(project / "assets" / "crossfade-red.png")
    Image.new("RGB", (160, 90), (0, 0, 255)).save(project / "assets" / "crossfade-blue.png")
    film_path = project / fd.FILM_NAME
    film_path.write_text(
        """<!doctype html>
<html><head><meta charset="utf-8"><meta name="viewport" content="width=160,height=90">
<style>html,body{margin:0;width:100%;height:100%;overflow:hidden;background:#050505}</style></head>
<body><section id="video-main" data-label="交叉淡化">
  <img id="crossfade-red" src="assets/crossfade-red.png#t=0,1" at="0"
       style="left:0px;top:0px;width:160px;height:90px;object-fit:fill"/>
  <img id="crossfade-blue" src="assets/crossfade-blue.png#t=0,1" at="0.5" fade="0.5,0"
       style="left:0px;top:0px;width:160px;height:90px;object-fit:fill"/>
</section></body></html>""",
        encoding="utf-8",
    )
    state = fd.read_project_film(project_id)
    assert state["exists"], state
    tracks = state["doc"]["tracks"]
    clips = {clip["id"]: clip for track in tracks for clip in track["clips"]}
    assert abs(float(clips["crossfade-red"]["attrs"]["at"])) < 0.001
    assert abs(float(clips["crossfade-blue"]["attrs"]["at"]) - 0.5) < 0.001
    assert fd._parse_fade(clips["crossfade-red"]["attrs"].get("fade")) == (0.0, 0.0)
    assert fd._parse_fade(clips["crossfade-blue"]["attrs"]["fade"]) == (0.5, 0.0)
    revision = state["rev"]

    look_times = [0.2, 0.7, 1.2, 1.4]
    look = film_render.look_project_film(project_id, expected_revision=revision, times=look_times)
    assert look["ok"] is True, look
    assert look["revision"] == revision
    assert look["determinism_status"] == "PASS"
    with Image.open(look["image_path"]) as contact_sheet:
        sheet = contact_sheet.convert("RGB")
        tiles = [
            sheet.crop((0, 0, 640, 360)),
            sheet.crop((640, 0, 1280, 360)),
            sheet.crop((1280, 0, 1920, 360)),
            sheet.crop((0, 388, 640, 748)),
        ]
        look_pixels = [tile.getpixel((320, 180)) for tile in tiles]

    full_red, blended, full_blue, blue_end = look_pixels
    assert full_red[0] > 220 and full_red[2] < 35, full_red
    assert blended[0] > blended[2] > 35, blended
    assert blended[0] < full_red[0] - 25 and blended[2] < full_blue[2] - 25, blended
    assert full_blue[2] > 220 and full_blue[0] < 35, full_blue
    assert blue_end[2] > 220 and blue_end[0] < 35, blue_end

    result = film_render.render_project_film(project_id, revision, fps=10)
    output = Path(result["mp4_path"])
    assert result["ok"] is True, result
    assert result["rendered_revision"] == revision
    assert result["current"] is True
    assert output.is_file() and output.stat().st_size > 0
    probe = prober.probe_media(str(output))
    assert probe.has_video_stream is True
    assert probe.duration is not None and abs(float(probe.duration) - 1.5) <= 0.15

    # Frames n=2,7,12,14 correspond exactly to the same 10fps sample times above.
    pattern = tmp_path / "crossfade-export-%02d.png"
    extracted = subprocess.run(
        [
            renderer._ffmpeg(), "-y", "-loglevel", "error", "-i", str(output),
            "-vf", r"select=eq(n\,2)+eq(n\,7)+eq(n\,12)+eq(n\,14)",
            "-fps_mode", "passthrough", "-frames:v", "4", str(pattern),
        ],
        capture_output=True, text=True, timeout=45,
    )
    assert extracted.returncode == 0, extracted.stderr[-2000:]
    for index, (timestamp, look_pixel) in enumerate(zip(look_times, look_pixels), start=1):
        frame_path = tmp_path / f"crossfade-export-{index:02d}.png"
        assert frame_path.is_file() and frame_path.stat().st_size > 0, {
            "timestamp": timestamp,
            "files": sorted(path.name for path in tmp_path.glob("crossfade-export-*.png")),
        }
        with Image.open(frame_path) as frame:
            exported = frame.convert("RGB")
            assert exported.size == (160, 90), exported.size
            exported_pixel = exported.getpixel((80, 45))
            assert max(abs(int(a) - int(b)) for a, b in zip(look_pixel, exported_pixel)) <= 20, {
                "timestamp": timestamp,
                "browser_look_pixel": look_pixel,
                "exported_mp4_pixel": exported_pixel,
            }


def test_visual_crossfade_fades_out_unmuted_video_audio_in_real_mp4(tmp_path, monkeypatch):
    """A visual overlap must also fade the outgoing video's native audio in the exported MP4."""
    pytest.importorskip("playwright.sync_api")
    from array import array
    import math
    import sys

    from video_director import config, film_document as fd, film_render, renderer

    try:
        ffmpeg = renderer._ffmpeg()
    except Exception as exc:  # pragma: no cover - environment-dependent binary
        pytest.skip(f"FFmpeg is unavailable in this environment: {exc}")

    project_id, _ = _write_html_film_project(tmp_path, monkeypatch)
    project = config.project_dir(project_id)
    assets = project / "assets"
    assets.mkdir(parents=True, exist_ok=True)

    def generate(*args: str) -> None:
        completed = subprocess.run(
            [ffmpeg, "-y", "-loglevel", "error", *args],
            capture_output=True, text=True, timeout=60,
        )
        assert completed.returncode == 0, completed.stderr[-2000:]

    # WebM/VP8 + Opus keeps the outgoing source broadly decodable by Chromium.
    # The incoming visual clip is a still image, so no second audio source or
    # independently-seeking video element can mask the outgoing audio envelope.
    for name, color, frequency in (
        ("video-a.webm", "red", 440),
    ):
        generate(
            "-f", "lavfi", "-i", f"color=c={color}:s=160x90:r=10:d=2",
            "-f", "lavfi", "-i", f"sine=frequency={frequency}:sample_rate=48000:duration=2",
            "-c:v", "libvpx", "-deadline", "realtime", "-cpu-used", "8", "-b:v", "100k",
            "-c:a", "libopus", "-b:a", "64k", "-shortest",
            str(assets / name),
        )

    film_path = project / fd.FILM_NAME
    film_path.write_text(
        """<!doctype html>
<html><head><meta charset="utf-8"><meta name="viewport" content="width=160,height=90">
<style>html,body{margin:0;width:100%;height:100%;overflow:hidden;background:#000}</style></head>
<body><section id="video-main" data-label="交叉淡化音频验收">
  <video id="outgoing" src="assets/video-a.webm#t=0,2" at="0"
    style="left:0px;top:0px;width:160px;height:90px;object-fit:cover"></video>
  <img id="incoming" src="assets/moving-blue.png#t=0,0.5" at="1.5" fade="0.5,0"
    style="left:0px;top:0px;width:160px;height:90px;object-fit:cover" />
</section></body></html>""",
        encoding="utf-8",
    )
    state = fd.read_project_film(project_id)
    assert state["exists"], state
    initial_revision = state["rev"]
    saved = fd.edit_project_film(
        project_id,
        initial_revision,
        [{
            "op": "set",
            "clip": "outgoing",
            "field": "volume_envelope",
            "value": [
                {"t": 0, "v": 1},
                {"t": 1.5, "v": 1},
                {"t": 2, "v": 0},
            ],
        }],
        require_base=True,
        source="crossfade-audio-e2e",
    )
    assert saved["ok"] is True, saved
    assert saved["base"] == initial_revision
    assert saved["rev"] != initial_revision
    state = fd.read_project_film(project_id)
    assert state["rev"] == saved["rev"]
    assert fd._parse_volume_envelope(
        next(c for t in state["doc"]["tracks"] for c in t["clips"] if c["id"] == "outgoing")["attrs"]["volume_envelope"]
    ) == [{"t": 0.0, "v": 1.0}, {"t": 1.5, "v": 1.0}, {"t": 2.0, "v": 0.0}]

    # Audio acceptance is independent of image frame rate; 2 fps avoids forcing Chromium
    # to seek every tenth of a second in the tiny WebM fixture while still rendering
    # the actual film document through the production browser/export path.
    result = film_render.render_project_film(project_id, state["rev"], fps=2)
    output = Path(result["mp4_path"])
    assert result["ok"] is True, result
    assert result["rendered_revision"] == state["rev"]
    assert result["current"] is True
    assert output.is_file() and output.stat().st_size > 0

    decoded = subprocess.run(
        [ffmpeg, "-v", "error", "-i", str(output), "-vn", "-ac", "1", "-ar", "48000",
         "-f", "f32le", "pipe:1"],
        capture_output=True, timeout=30,
    )
    assert decoded.returncode == 0, decoded.stderr.decode("utf-8", errors="replace")[-2000:]
    samples = array("f")
    samples.frombytes(decoded.stdout)
    if sys.byteorder != "little":
        samples.byteswap()

    def rms(start: float, end: float) -> float:
        chunk = samples[int(start * 48000):int(end * 48000)]
        assert chunk, (start, end, len(samples))
        return math.sqrt(sum(float(value) * float(value) for value in chunk) / len(chunk))

    before_fade = rms(0.6, 1.0)
    during_fade = rms(1.8, 1.9)
    tail_fade = rms(1.94, 1.99)
    assert before_fade > 0.02, {"before_fade_rms": before_fade}
    assert during_fade < before_fade * 0.55, {
        "before_fade_rms": before_fade, "during_fade_rms": during_fade,
        "hint": "The outgoing video's source audio must fade over the same 0.5s overlap.",
    }
    assert tail_fade < before_fade * 0.2, {
        "before_fade_rms": before_fade, "tail_fade_rms": tail_fade,
        "hint": "The outgoing video's audio should reach silence at its source out-point.",
    }

def test_offline_render_guard_blocks_external_scene_network_requests():
    from video_director.film_render import (
        FilmRenderError,
        _install_offline_network_policy,
        _raise_for_external_scene_resources,
    )

    class FakePage:
        def route(self, pattern, handler):
            self.pattern = pattern
            self.handler = handler

    class FakeRequest:
        def __init__(self, url):
            self.url = url

    class FakeRoute:
        def __init__(self, url):
            self.request = FakeRequest(url)
            self.action = None

        def continue_(self):
            self.action = "continue"

        def abort(self):
            self.action = "abort"

    page = FakePage()
    blocked = _install_offline_network_policy(page, "http://127.0.0.1:4567")
    local = FakeRoute("http://127.0.0.1:4567/media?src=assets%2Ffont.woff2")
    external = FakeRoute("https://fonts.example.test/font.css")
    file_url = FakeRoute("file:///etc/passwd")
    ftp_url = FakeRoute("ftp://assets.example.test/font.woff2")
    data_url = FakeRoute("data:image/png;base64,AAAA")
    page.handler(local)
    page.handler(external)
    page.handler(file_url)
    page.handler(ftp_url)
    page.handler(data_url)
    assert page.pattern == "**/*"
    assert local.action == "continue"
    assert external.action == "abort"
    assert file_url.action == "abort"
    assert ftp_url.action == "abort"
    assert data_url.action == "continue"
    assert blocked == [
        "https://fonts.example.test/font.css",
        "file:///etc/passwd",
        "ftp://assets.example.test/font.woff2",
    ]
    with pytest.raises(FilmRenderError) as raised:
        _raise_for_external_scene_resources(blocked)
    assert raised.value.code == "EXTERNAL_SCENE_RESOURCE"


def test_offline_scene_renderer_fails_for_missing_project_local_css_or_media_resources():
    from video_director.film_render import (
        FilmRenderError,
        _install_scene_resource_failure_monitor,
        _raise_for_scene_resource_failures,
    )

    class FakePage:
        def __init__(self):
            self.handlers = {}

        def on(self, event, handler):
            self.handlers[event] = handler

    class FakeRequest:
        def __init__(self, url, resource_type="stylesheet"):
            self.url = url
            self.resource_type = resource_type

    class FakeResponse:
        def __init__(self, url, status, resource_type="stylesheet"):
            self.url = url
            self.status = status
            self.request = FakeRequest(url, resource_type)

    base_url = "http://127.0.0.1:4567"
    page = FakePage()
    failures = _install_scene_resource_failure_monitor(page, base_url)
    page.handlers["response"](FakeResponse(base_url + "/media?src=assets%2Ftheme.css", 404))
    page.handlers["response"](FakeResponse(base_url + "/media?src=assets%2Ffont.woff2", 200))
    page.handlers["response"](FakeResponse(base_url + "/assets/missing-style.css", 404, "stylesheet"))
    page.handlers["response"](FakeResponse("https://remote.example/font.css", 404))
    page.handlers["requestfailed"](FakeRequest(base_url + "/media?src=assets%2Fbackground.webp", "image"))

    assert len(failures) == 3
    with pytest.raises(FilmRenderError) as error:
        _raise_for_scene_resource_failures(failures)
    assert error.value.code == "SCENE_RESOURCE_FAILED"
    assert "theme.css" in str(error.value)
    assert "missing-style.css" in str(error.value)
    assert "background.webp" in str(error.value)


def test_scene_resource_monitor_ignores_aborted_media_requests():
    """Chromium 视频 seek/重初始化会主动取消在途媒体请求（net::ERR_ABORTED）。

    这不是资源缺失；否则逐帧渲染多轨道 H.264 视频时，正常取消会被误判为
    SCENE_RESOURCE_FAILED 而拒绝导出。
    """
    from video_director.film_render import _install_scene_resource_failure_monitor

    class FakePage:
        def __init__(self):
            self.handlers = {}

        def on(self, event, handler):
            self.handlers[event] = handler

    class FakeRequest:
        def __init__(self, url, resource_type="media", failure=None):
            self.url = url
            self.resource_type = resource_type
            self.failure = failure

    class FakeResponse:
        def __init__(self, url, status, resource_type="stylesheet"):
            self.url = url
            self.status = status
            self.request = FakeRequest(url, resource_type)

    base_url = "http://127.0.0.1:4567"
    page = FakePage()
    failures = _install_scene_resource_failure_monitor(page, base_url)

    # 真正的网络失败仍被记录
    page.handlers["requestfailed"](
        FakeRequest(base_url + "/media?src=assets%2Fmissing.mp4", failure="net::ERR_CONNECTION_REFUSED")
    )
    # 浏览器主动取消的请求不算资源失败
    page.handlers["requestfailed"](
        FakeRequest(base_url + "/media?src=assets%2F1.mp4", failure="net::ERR_ABORTED")
    )

    assert len(failures) == 1
    assert "missing.mp4" in failures[0]



def test_film_render_aborts_when_document_changes_during_export(tmp_path, monkeypatch):
    """A render must use the revision captured before work starts and abort on mutation."""
    pytest.importorskip("playwright.sync_api")
    from video_director import config, film_document as fd, film_render, renderer

    try:
        renderer._ffmpeg()
    except Exception as exc:  # pragma: no cover - environment-dependent binary
        pytest.skip(f"FFmpeg is unavailable in this environment: {exc}")

    project_id, revision = _write_html_film_project(tmp_path, monkeypatch)
    project = config.project_dir(project_id)
    film_path = project / fd.FILM_NAME
    original_bytes = film_path.read_bytes()
    original_audio_specs = film_render._audio_specs
    mutation = {"done": False, "revision": None}

    def change_film_after_frames(pid, doc, duration, resource_snapshot=None):
        specs = original_audio_specs(pid, doc, duration, resource_snapshot)
        if not mutation["done"]:
            current = fd.read_project_film(project_id)
            assert current["rev"] == revision
            changed = fd.edit_project_film(
                project_id,
                revision,
                [{"op": "set", "clip": "moving-red", "field": "title",
                  "value": "由外部 Agent 在导出期间修改"}],
                require_base=True,
                source="concurrent-render-revision-test",
            )
            assert changed.get("ok") is True, changed
            mutation["done"] = True
            mutation["revision"] = changed["rev"]
        return specs

    monkeypatch.setattr(film_render, "_audio_specs", change_film_after_frames)
    with pytest.raises(film_render.FilmRenderError) as raised:
        film_render.render_project_film(project_id, expected_revision=revision, fps=2)

    assert mutation["done"] is True
    assert mutation["revision"] and mutation["revision"] != revision
    assert raised.value.code == "REVISION_CONFLICT"
    assert raised.value.status == 409
    assert film_path.read_bytes() != original_bytes
    output = project / "render" / f"film-final-{revision}.mp4"
    assert not output.exists(), "an obsolete MP4 must not be published"
    qc_dir = project / "qc"
    assert not qc_dir.exists() or not list(qc_dir.glob(f"film-final-{revision}.json"))


def test_look_aborts_before_publishing_when_film_changes_during_sampling(tmp_path, monkeypatch):
    """A contact sheet must not be published from an obsolete film revision."""
    pytest.importorskip("playwright.sync_api")
    from video_director import config, film_document as fd, film_render

    project_id, original_revision = _write_html_film_project(tmp_path, monkeypatch)
    project = config.project_dir(project_id)
    original_diff = film_render._frame_diff_stats
    mutation = {"count": 0, "revision": None}

    def change_document_after_final_sample(*args, **kwargs):
        result = original_diff(*args, **kwargs)
        mutation["count"] += 1
        if mutation["count"] == 2:
            current = fd.read_project_film(project_id)
            assert current["rev"] == original_revision
            changed = fd.edit_project_film(
                project_id,
                original_revision,
                [{"op": "set", "clip": "moving-red", "field": "at", "value": "0.1"}],
                require_base=True,
                source="concurrent-look-revision-test",
            )
            assert changed.get("ok") is True, changed
            mutation["revision"] = changed["rev"]
        return result

    # Two requested timestamps cause two reverse-order deterministic comparisons;
    # mutate only after the final comparison, immediately before contact-sheet publish.
    monkeypatch.setattr(film_render, "_frame_diff_stats", change_document_after_final_sample)
    with pytest.raises(film_render.FilmRenderError) as raised:
        film_render.look_project_film(
            project_id, expected_revision=original_revision, times=[0.0, 0.5]
        )

    assert mutation["count"] == 2
    assert mutation["revision"] and mutation["revision"] != original_revision
    assert raised.value.code == "REVISION_CONFLICT"
    assert raised.value.status == 409
    output = project / ".film" / "cache" / "look" / f"contact-{original_revision}.png"
    assert not output.exists(), "an obsolete preview contact sheet must not be published"
    assert not list(output.parent.glob(f"contact-{original_revision}.tmp.png")) if output.parent.exists() else True


def test_look_aborts_when_scene_dependency_changes_during_sampling(tmp_path, monkeypatch):
    """Look serves pinned bytes and rejects a contact sheet if a dependency changes."""
    pytest.importorskip("playwright.sync_api")
    import os

    from video_director import config, film_render

    project_id, revision = _write_html_film_project(tmp_path, monkeypatch)
    project = config.project_dir(project_id)
    scene = project / "scenes" / "opening.html"
    scene.write_text(
        scene.read_text(encoding="utf-8").replace(
            "</head>", '<link rel="stylesheet" href="theme.css"></head>'
        ),
        encoding="utf-8",
    )
    (project / "scenes" / "theme.css").write_text(
        "#background{background-image:url('../assets/palette.svg')}\n", encoding="utf-8"
    )
    palette = project / "assets" / "palette.svg"
    original_svg = '<svg xmlns="http://www.w3.org/2000/svg"><rect fill="#111111" width="4" height="4"/></svg>'
    changed_svg = original_svg.replace("#111111", "#222222")
    assert len(original_svg) == len(changed_svg)
    palette.write_text(original_svg, encoding="utf-8")

    original_diff = film_render._frame_diff_stats
    mutation = {"count": 0}

    def change_dependency_after_final_sample(*args, **kwargs):
        result = original_diff(*args, **kwargs)
        mutation["count"] += 1
        if mutation["count"] == 2:
            before = palette.stat()
            palette.write_text(changed_svg, encoding="utf-8")
            os.utime(palette, ns=(before.st_atime_ns, before.st_mtime_ns))
        return result

    monkeypatch.setattr(film_render, "_frame_diff_stats", change_dependency_after_final_sample)
    with pytest.raises(film_render.FilmRenderError) as error:
        film_render.look_project_film(project_id, expected_revision=revision, times=[0.0, 0.5])

    assert mutation["count"] == 2
    assert error.value.code == "RESOURCE_REVISION_CONFLICT"
    assert error.value.status == 409
    output = project / ".film" / "cache" / "look" / f"contact-{revision}.png"
    assert not output.exists()
    assert not list(output.parent.glob(f".contact-{revision}.*.tmp.png")) if output.parent.exists() else True


@pytest.mark.parametrize("expected_revision", ["", "   ", None])
def test_film_render_rejects_missing_or_blank_expected_revision_before_side_effects(
    tmp_path, monkeypatch, expected_revision,
):
    from video_director import config, film_render

    project_id, _revision = _write_html_film_project(tmp_path, monkeypatch)
    project = config.project_dir(project_id)
    with pytest.raises(film_render.FilmRenderError) as raised:
        film_render.render_project_film(project_id, expected_revision, fps=2)
    assert raised.value.code == "INVALID_REVISION"
    assert not (project / "render").exists(), "invalid revision must fail before creating export artifacts"


def test_export_aborts_before_publishing_when_film_changes_during_render(tmp_path, monkeypatch):
    """A real browser/FFmpeg render must not publish an obsolete film revision."""
    pytest.importorskip("playwright.sync_api")
    from video_director import config, film_document as fd, film_render, renderer

    try:
        renderer._ffmpeg()
    except Exception as exc:  # pragma: no cover - environment-dependent binary
        pytest.skip(f"FFmpeg is unavailable in this environment: {exc}")

    project_id, original_revision = _write_html_film_project(tmp_path, monkeypatch)
    project = config.project_dir(project_id)
    film_path = project / fd.FILM_NAME
    original_bytes = film_path.read_bytes()
    original_run_ffmpeg = film_render._run_ffmpeg
    mutation = {"done": False, "revision": None}

    def change_document_after_encode(*args, **kwargs):
        result = original_run_ffmpeg(*args, **kwargs)
        if not mutation["done"]:
            before = fd.read_project_film(project_id)
            assert before["rev"] == original_revision
            changed = fd.edit_project_film(
                project_id,
                original_revision,
                [{"op": "set", "clip": "moving-red", "field": "at", "value": "0.1"}],
                require_base=True,
                source="concurrent-render-revision-test",
            )
            assert changed.get("ok") is True, changed
            mutation["done"] = True
            mutation["revision"] = changed["rev"]
        return result

    # Change the authoritative document only after a real FFmpeg encoding pass.
    # The export must detect the newer revision before publishing the MP4.
    monkeypatch.setattr(film_render, "_run_ffmpeg", change_document_after_encode)
    with pytest.raises(film_render.FilmRenderError) as raised:
        film_render.render_project_film(project_id, expected_revision=original_revision, fps=2)

    assert mutation["done"] is True
    assert mutation["revision"] and mutation["revision"] != original_revision
    assert raised.value.code == "REVISION_CONFLICT"
    assert raised.value.status == 409
    assert film_path.read_bytes() != original_bytes
    output = project / "render" / f"film-final-{original_revision}.mp4"
    assert not output.exists(), "an obsolete revision must not be published as the current export"
    qc_dir = project / "qc"
    assert not qc_dir.exists() or not list(qc_dir.glob(f"film-final-{original_revision}.json"))

def test_film_render_reports_clip_id_for_authored_scene_frame_failure(tmp_path, monkeypatch):
    """A scene frame(t) exception is reported against its stable timeline clip ID."""
    pytest.importorskip("playwright.sync_api")
    from video_director import config, film_render

    project_id, revision = _write_html_film_project(tmp_path, monkeypatch)
    scene_path = config.project_dir(project_id) / "scenes" / "opening.html"
    scene_path.write_text(
        """<!doctype html>
<html><head><meta charset="utf-8"></head><body>
<script>
window.film = {
  duration: 1,
  ready: Promise.resolve(),
  frame: function () { throw new Error("intentional scene frame failure"); }
};
</script></body></html>""",
        encoding="utf-8",
    )

    with pytest.raises(film_render.FilmRenderError) as raised:
        film_render.look_project_film(
            project_id, expected_revision=revision, times=[0.25]
        )

    assert raised.value.code == "FRAME_RENDER_FAILED"
    assert "scene-opening" in str(raised.value)
    assert "intentional scene frame failure" in str(raised.value)

def test_migrated_project_external_revision_reopen_look_and_mp4_qc_share_one_revision(
    tmp_path, monkeypatch,
):
    """Create → migrate → externally edit → reopen → render/QC one authoritative revision."""
    pytest.importorskip("playwright.sync_api")
    from video_director import config, film_document as fd, film_render, prober, renderer, store
    from video_director.project_context import inspect_project_context

    try:
        renderer._ffmpeg()
    except Exception as exc:  # pragma: no cover - environment-dependent binary
        pytest.skip(f"FFmpeg is unavailable in this environment: {exc}")

    monkeypatch.setenv("VIDEO_DIRECTOR_STORAGE_ROOT", str(tmp_path / "storage"))
    project_id = "migrated-external-revision-render"
    store.create_project(project_id, "迁移后外部修订 E2E", {"name": "迁移后外部修订 E2E"})
    created = next(
        (row for row in store.list_projects() if row["project_id"] == project_id),
        None,
    )
    assert created is not None and created["stage"] == "CREATED"
    project_root = config.project_dir(project_id)
    assets = project_root / "assets"
    assets.mkdir(parents=True, exist_ok=True)
    Image.new("RGB", (160, 90), (32, 80, 144)).save(assets / "migration-still.png")
    (assets / "manifest.json").write_text(json.dumps([
        {"id": "migration-still", "file": "assets/migration-still.png", "type": "image"},
    ]), encoding="utf-8")

    from video_director import editor
    from video_director.models import CompositionIR

    ir = CompositionIR.model_validate({
        "project": {"width": 160, "height": 90, "fps": 2, "duration": 1.0},
        "scenes": [{
            "id": "scene-migrated-render", "start": 0, "duration": 1.0,
            "text": "迁移后导出", "layers": [{
                "id": "layer-migrated-render", "type": "image",
                "asset_id": "migration-still", "start": 0, "duration": 1.0,
            }],
        }],
    })
    migration = fd.build_film_from_composition(project_id, ir)
    monkeypatch.setattr(editor, "composition_version", lambda _pid: 1)
    initialized = fd.initialize_project_film(
        project_id, migration["document"], migration["pages"], 1, migration["warnings"]
    )
    assert initialized["ok"] is True

    archive = project_root / "migration" / "source-composition.json"
    archive_bytes = archive.read_bytes()
    archive_digest = __import__("hashlib").sha256(archive_bytes).hexdigest()
    manifest = json.loads((project_root / fd.MIGRATION_NAME).read_text(encoding="utf-8"))
    assert manifest["source_snapshot_sha256"] == archive_digest

    initial = fd.read_project_film(project_id)
    assert initial["rev"] == initialized["rev"]
    # scene.text 现在自动合成字幕轨，故 clip 总数含字幕 iframe；本测试针对画面片段。
    clip_ids = [
        clip["id"] for track in initial["doc"]["tracks"] for clip in track["clips"]
        if clip["tag"] != "iframe"
    ]
    assert len(clip_ids) == 1
    clip_id = clip_ids[0]
    before_context = inspect_project_context(project_id, {"type": "clip", "id": clip_id})
    assert before_context["authority"] == "film.html"
    assert before_context["revision"] == initial["rev"]
    assert before_context["selection"]["ids"] == [clip_id]

    # Simulate an external agent revision, then discard the in-memory state and reopen.
    external_edit = fd.edit_project_film(
        project_id,
        initial["rev"],
        [{"op": "set", "clip": clip_id, "field": "title", "value": "外部 Agent 已修改"}],
        require_base=True,
        source="external-agent-revision-e2e",
    )
    assert external_edit["ok"] is True
    assert external_edit["rev"] != initial["rev"]

    reopened = fd.read_project_film(project_id)
    assert reopened["rev"] == external_edit["rev"]
    reopened_context = inspect_project_context(
        project_id, {"type": "clip", "id": clip_id}
    )
    assert reopened_context["authority"] == "film.html"
    assert reopened_context["revision"] == external_edit["rev"]
    assert reopened_context["selection"]["ids"] == [clip_id]

    look = film_render.look_project_film(
        project_id, expected_revision=external_edit["rev"], times=[0.25, 0.75]
    )
    assert look["ok"] is True
    assert look["revision"] == external_edit["rev"]
    assert look["determinism_status"] == "PASS"
    assert Path(look["image_path"]).is_file()

    rendered = film_render.render_project_film(
        project_id, expected_revision=external_edit["rev"], fps=2
    )
    mp4 = Path(rendered["mp4_path"])
    qc_path = Path(rendered["qc_report_path"])
    assert rendered["ok"] is True
    assert rendered["rendered_revision"] == external_edit["rev"]
    assert rendered["current_revision"] == external_edit["rev"]
    assert rendered["current"] is True
    assert rendered["determinism_status"] == "PASS"
    assert mp4.is_file() and mp4.stat().st_size > 0
    assert qc_path.is_file()
    media = prober.probe_media(str(mp4))
    assert media.has_video_stream is True
    assert media.duration is not None and abs(float(media.duration) - 1.0) <= 0.2
    qc = json.loads(qc_path.read_text(encoding="utf-8"))
    assert qc["source_revision"] == external_edit["rev"]
    assert qc["status"] == rendered["qc_status"]

    # Render and QC must not rewrite the immutable source snapshot.
    assert archive.read_bytes() == archive_bytes
    assert __import__("hashlib").sha256(archive.read_bytes()).hexdigest() == archive_digest



def test_resource_snapshot_large_media_copy_is_streaming_and_reports_cost(tmp_path, monkeypatch):
    """Exercise a production-sized media object without loading it into Python memory."""
    import hashlib
    import time
    import tracemalloc

    from video_director import config
    from video_director.film_resource_snapshot import SceneResourceSnapshot

    project_id, _revision = _write_html_film_project(tmp_path, monkeypatch)
    project = config.project_dir(project_id)
    source = project / "assets" / "large-media-fixture.bin"
    block = bytes((index % 251 for index in range(1024 * 1024)))
    expected = hashlib.sha256()
    size_bytes = 64 * 1024 * 1024
    with source.open("wb") as handle:
        for _ in range(size_bytes // len(block)):
            handle.write(block)
            expected.update(block)

    snapshot_root = project / ".film" / "cache" / "resource-snapshot-scale"
    snapshot_root.parent.mkdir(parents=True, exist_ok=True)
    tracemalloc.start()
    started = time.perf_counter()
    snapshot = SceneResourceSnapshot(project_id, snapshot_root).build(
        ["assets/large-media-fixture.bin"]
    )
    snapshot.validate_sources()
    elapsed_ms = (time.perf_counter() - started) * 1000.0
    _current, peak_bytes = tracemalloc.get_traced_memory()
    tracemalloc.stop()

    copied = snapshot.path_for("assets/large-media-fixture.bin")
    assert copied is not None and copied.stat().st_size == size_bytes
    assert hashlib.sha256(copied.read_bytes()).hexdigest() == expected.hexdigest()
    report = snapshot.report()
    assert report["bytes_copied"] == size_bytes
    assert report["resource_count"] == 1
    assert report["copy_elapsed_ms"] >= 0
    # The implementation reads fixed 1 MiB chunks; heap usage must not scale with
    # the 64 MiB source object. This is a Python-heap bound, not an RSS claim.
    assert peak_bytes < 8 * 1024 * 1024
    summary_path = __import__("os").environ.get("GITHUB_STEP_SUMMARY")
    if summary_path:
        with open(summary_path, "a", encoding="utf-8") as summary:
            summary.write(
                "| Resource snapshot fixture | Result |\n"
                "|---|---:|\n"
                f"| Source bytes | {size_bytes} |\n"
                f"| Copy time (ms) | {report['copy_elapsed_ms']} |\n"
                f"| Copy + source validation (ms) | {elapsed_ms:.3f} |\n"
                f"| Python heap peak (bytes) | {peak_bytes} |\n"
            )


def test_resource_snapshot_rejects_metadata_preserving_rewrite_on_native_platform(tmp_path, monkeypatch):
    """The snapshot's content guard must not depend on POSIX-only file metadata."""
    import os

    from video_director import config
    from video_director.film_resource_snapshot import ResourceSnapshotError, SceneResourceSnapshot

    project_id, _revision = _write_html_film_project(tmp_path, monkeypatch)
    project = config.project_dir(project_id)
    source = project / "assets" / "portable-resource.bin"
    original = b"A" * 4096
    replacement = b"B" * 4096
    source.write_bytes(original)

    snapshot_root = project / ".film" / "cache" / "resource-snapshot-platform"
    snapshot_root.parent.mkdir(parents=True, exist_ok=True)
    snapshot = SceneResourceSnapshot(project_id, snapshot_root).build(
        ["assets/portable-resource.bin"]
    )
    pinned = snapshot.path_for("assets/portable-resource.bin")
    assert pinned is not None and pinned.read_bytes() == original

    before = source.stat()
    source.write_bytes(replacement)
    os.utime(source, ns=(before.st_atime_ns, before.st_mtime_ns))
    after = source.stat()
    assert after.st_size == before.st_size
    assert after.st_mtime_ns == before.st_mtime_ns

    with pytest.raises(ResourceSnapshotError, match="changed before publication"):
        snapshot.validate_sources()
    assert pinned.read_bytes() == original



def _catalog_semantic_update_process(storage_root, asset_id, barrier, field, value, results):
    import os
    os.environ["VIDEO_DIRECTOR_STORAGE_ROOT"] = str(storage_root)
    from video_director import asset_catalog as ac
    barrier.wait(timeout=15)
    try:
        if field == "description":
            updated = ac.update_asset_semantics(asset_id, description=value)
        else:
            updated = ac.update_asset_semantics(asset_id, tags=value)
        results.put(("ok", field, updated.get("description"), updated.get("tags")))
    except Exception as exc:
        results.put(("error", field, type(exc).__name__, str(exc)))


def test_catalog_semantic_read_modify_write_preserves_concurrent_fields_across_processes(tmp_path, monkeypatch):
    """Independent processes updating separate semantic fields must not clobber each other."""
    import multiprocessing

    storage = tmp_path / "composer"
    monkeypatch.setenv("VIDEO_DIRECTOR_STORAGE_ROOT", str(storage))
    from video_director import asset_catalog as ac

    ac._ensure_dirs()
    with ac._catalog_lock():
        ac._save_catalog({
            "shared-asset": {
                "id": "shared-asset",
                "description": "before",
                "tags": ["existing"],
                "file": str(tmp_path / "asset.png"),
            }
        })

    context = multiprocessing.get_context("spawn")
    barrier = context.Barrier(2)
    results = context.Queue()
    workers = [
        context.Process(
            target=_catalog_semantic_update_process,
            args=(storage, "shared-asset", barrier, "description", "description-from-process", results),
        ),
        context.Process(
            target=_catalog_semantic_update_process,
            args=(storage, "shared-asset", barrier, "tags", ["tag-from-process"], results),
        ),
    ]
    for worker in workers:
        worker.start()
    outcomes = [results.get(timeout=20) for _ in workers]
    for worker in workers:
        worker.join(timeout=20)
        assert not worker.is_alive(), "catalog semantic writer did not exit"
        assert worker.exitcode == 0

    assert all(item[0] == "ok" for item in outcomes), outcomes
    final = ac.get_asset("shared-asset")
    assert final["description"] == "description-from-process", final
    assert final["tags"] == ["tag-from-process"], final


# Functional tests for the opt-in real-media benchmark. These small fixtures verify
# report semantics only and are not used as representative performance evidence.
from scripts.benchmark_resource_snapshot import benchmark_snapshot


def test_benchmark_reports_real_project_resource_copy_and_hash_metrics(tmp_path, monkeypatch):
    import hashlib
    from video_director import config

    storage = tmp_path / "storage"
    monkeypatch.setenv("VIDEO_DIRECTOR_STORAGE_ROOT", str(storage))
    project_id = "resource-snapshot-benchmark-contract"
    config.init_project_dirs(config.project_dir(project_id))
    source = config.project_dir(project_id) / "assets" / "benchmark-contract.bin"
    source.parent.mkdir(parents=True, exist_ok=True)
    payload = (b"project-media-contract-" * 8192) + b"end"
    source.write_bytes(payload)

    result = benchmark_snapshot(project_id, ["assets/benchmark-contract.bin"])

    assert result["resource_count"] == 1
    assert result["source_bytes"] == len(payload)
    assert result["snapshot_logical_bytes"] == len(payload)
    assert result["snapshot_allocated_bytes"] >= len(payload)
    assert result["disk_increment_bytes"] == result["filesystem_free_delta_bytes"]
    assert "Project-volume free-space delta" in result["disk_increment_method"]
    assert result["snapshot_read_ms"] >= 0
    assert result["snapshot_copy_and_fsync_ms"] >= 0
    assert result["snapshot_hash_update_ms"] >= 0
    assert result["snapshot_build_elapsed_ms"] >= 0
    assert result["source_validation_hash_ms"] >= 0
    assert result["copied_hash_verification_ms"] >= 0
    expected = hashlib.sha256(payload).hexdigest()
    assert result["source_hashes_before_copy"][0]["sha256_before"] == expected
    assert result["snapshot_hashes"][0]["sha256"] == expected
    assert "not as a production-wide" in result["measurement_scope"]


def test_benchmark_rejects_missing_or_out_of_project_resource(tmp_path, monkeypatch):
    import pytest
    from video_director import config

    storage = tmp_path / "storage"
    monkeypatch.setenv("VIDEO_DIRECTOR_STORAGE_ROOT", str(storage))
    project_id = "resource-snapshot-benchmark-invalid"
    config.init_project_dirs(config.project_dir(project_id))

    with pytest.raises(Exception, match="existing regular file"):
        benchmark_snapshot(project_id, ["assets/missing.mp4"])


def test_composition_asset_metadata_is_preserved_on_migrated_clip_without_raw_path_leak(tmp_path, monkeypatch):
    """Mapped asset identity reaches the clip; descriptive/provenance fields remain explicit metadata."""
    from video_director import film_document as fd
    from video_director.models import CompositionIR

    storage = tmp_path / "storage"
    monkeypatch.setenv("VIDEO_DIRECTOR_STORAGE_ROOT", str(storage))
    project_id = "asset-metadata-migration-contract"
    project_root = storage / project_id
    (project_root / "assets").mkdir(parents=True)
    (project_root / "assets" / "still.png").write_bytes(b"asset-metadata-fixture")
    (project_root / "manifest.json").write_text(json.dumps({
        "assets": [{
            "id": "asset-still", "kind": "image", "path": "assets/still.png",
            "filename": "still.png", "mime_type": "image/png",
        }]
    }), encoding="utf-8")

    metadata = {
        "duration": 2.5,
        "width": 1920,
        "height": 1080,
        "fps": 24,
        "prompt": "wide establishing shot",
        "description": "A city skyline at dusk",
        "keywords": ["city", "dusk", "establishing"],
        "source": "user-upload",
        "license_note": "licensed for internal project use",
        "provenance": {"provider": "manual-import", "batch": "batch-17"},
        "rights_status": "cleared",
    }
    ir = CompositionIR.model_validate({
        "version": 1,
        "project": {"width": 640, "height": 360, "fps": 24, "duration": 2.5},
        "assets": [{
            "id": "asset-still", "type": "image", "file": "assets/still.png", **metadata,
        }],
        "scenes": [{
            "id": "scene-1", "start": 0, "duration": 2.5, "text": "Asset metadata migration fixture",
            "layers": [{
                "id": "layer-1", "type": "image", "asset_id": "asset-still",
                "start": 0, "duration": 2.5,
            }],
        }],
    })

    result = fd.build_film_from_composition(project_id, ir)
    clip = next(
        clip
        for track in result["document"]["tracks"]
        for clip in track["clips"]
        if clip["attrs"].get("data-asset-id") == "asset-still"
    )
    attrs = clip["attrs"]
    assert attrs["data-asset-id"] == "asset-still"
    assert attrs["src"].startswith("assets/still.png#t=")
    preserved = json.loads(attrs["data-source-asset-metadata"])
    assert preserved == {"type": "image", **metadata}
    assert "file" not in preserved
    assert "assets/still.png" not in json.dumps(preserved)


_EDIT_PARITY_KEYFRAMES = (
    '[{"property":"x","keyframes":['
    '{"at":0,"value":0.125,"easing":"linear"},'
    '{"at":1,"value":0.875,"easing":"linear"}]}]'
)
_EDIT_PARITY_TRANSFORM = (
    '{"x":0.125,"y":0.5,"scale":1,"rotation":0,"opacity":1,'
    '"anchor":"center","stage_width":160,"stage_height":90,'
    '"base_width":20,"base_height":20}'
)
_EDIT_PARITY_RED_STYLE = "left:10px;top:35px;width:20px;height:20px;object-fit:fill"
_EDIT_PARITY_GREEN_STYLE = "left:0px;top:0px;width:160px;height:90px;object-fit:fill"


def _write_edit_parity_fixture(tmp_path, monkeypatch, *, project_id, include_target=False):
    from video_director import config, renderer
    from video_director import film_document as fd

    monkeypatch.setenv("VIDEO_DIRECTOR_STORAGE_ROOT", str(tmp_path / "composer"))
    project = config.project_dir(project_id)
    assets = project / "assets"
    assets.mkdir(parents=True, exist_ok=True)
    ffmpeg = renderer._ffmpeg()
    for name, color in (("red.webm", "red"), ("green.webm", "lime")):
        generated = subprocess.run(
            [
                ffmpeg, "-y", "-loglevel", "error",
                "-f", "lavfi", "-i", f"color=c={color}:s=160x90:r=10:d=1",
                "-an", "-c:v", "libvpx", "-deadline", "realtime",
                "-cpu-used", "8", "-b:v", "100k", str(assets / name),
            ],
            capture_output=True, text=True, timeout=60, check=False,
        )
        assert generated.returncode == 0, generated.stderr[-1000:]
        assert (assets / name).is_file() and (assets / name).stat().st_size > 0
    target = ""
    if include_target:
        target = (
            '<section id="target-track" data-label="目标轨道">'
            '<video id="clip-b" src="assets/green.webm#t=0,0.2" at="0.4" '
            f'style="{_EDIT_PARITY_GREEN_STYLE}"></video></section>'
        )
    film_html = (
        '<!doctype html><html><head><meta charset="utf-8">'
        '<meta name="viewport" content="width=160,height=90">'
        '<style>html,body{margin:0;width:100%;height:100%;overflow:hidden;background:#000}</style>'
        '</head><body>'
        '<section id="video-main" data-label="主画面">'
        '<video id="clip-a" src="assets/red.webm#t=0,1" at="0" '
        f"data-film-transform='{_EDIT_PARITY_TRANSFORM}' "
        f"data-film-keyframes='{_EDIT_PARITY_KEYFRAMES}' "
        f'style="{_EDIT_PARITY_RED_STYLE}"></video>'
        '</section>'
        f'{target}</body></html>'
    )
    (project / fd.FILM_NAME).write_text(film_html, encoding="utf-8")
    state = fd.read_project_film(project_id)
    assert state["exists"], state
    return project_id, state["rev"], project


def _edit_parity_clips(project_id):
    from video_director import film_document as fd

    state = fd.read_project_film(project_id)
    assert state["exists"], state
    return {
        clip["id"]: clip
        for track in state["doc"]["tracks"]
        for clip in track["clips"]
    }, state["rev"]


def _edit_parity_keyframes(clip):
    return json.loads(clip["attrs"]["data-film-keyframes"])[0]["keyframes"]


def _edit_parity_red_stats(image):
    pixels = image.load()
    count = 0
    sum_x = 0.0
    sum_y = 0.0
    for y in range(image.height):
        for x in range(image.width):
            r, g, b = pixels[x, y]
            if r >= 120 and r - max(g, b) >= 80:
                count += 1
                sum_x += x
                sum_y += y
    if not count:
        return None
    return {
        "count": count,
        "cx": round(sum_x / count, 2),
        "cy": round(sum_y / count, 2),
    }


def _edit_parity_mean_abs_diff(left, right):
    left_pixels = left.load()
    right_pixels = right.load()
    total = 0
    for y in range(left.height):
        for x in range(left.width):
            a = left_pixels[x, y]
            b = right_pixels[x, y]
            total += abs(a[0] - b[0]) + abs(a[1] - b[1]) + abs(a[2] - b[2])
    return round(total / (left.width * left.height * 3), 3)


def _edit_parity_analyze(image, spec, label):
    color, expected_cx = spec
    center_pixel = image.getpixel((80, 45))
    if color == "green":
        assert center_pixel[1] > 220 and center_pixel[0] < 45 and center_pixel[2] < 45, (
            label, center_pixel)
        stats = _edit_parity_red_stats(image)
        assert stats is None or stats["count"] <= 5, (label, "unexpected red layer", stats)
        return {"kind": "green", "center_pixel": list(center_pixel)}
    stats = _edit_parity_red_stats(image)
    assert stats is not None, (label, "red keyframe layer missing", expected_cx)
    assert abs(stats["cx"] - expected_cx) <= 5.0, (
        label, "red centroid x", stats, expected_cx)
    assert abs(stats["cy"] - 45.0) <= 5.0, (label, "red centroid y", stats)
    assert 150 <= stats["count"] <= 650, (label, "red pixel area", stats)
    box_pixel = image.getpixel((round(expected_cx), 45))
    assert box_pixel[0] >= 120 and box_pixel[1] < 80 and box_pixel[2] < 80, (
        label, "expected red keyframe position", box_pixel)
    background_x = 150 if expected_cx < 80 else 5
    background_pixel = image.getpixel((background_x, 45))
    assert max(background_pixel) <= 35, (
        label, "expected black background away from keyframed layer",
        background_x, background_pixel)
    return {
        "kind": "red",
        "centroid": [stats["cx"], stats["cy"]],
        "count": stats["count"],
        "box_pixel": list(box_pixel),
        "background_pixel": list(background_pixel),
    }


def _assert_edit_look_and_mp4_parity(
        tmp_path, monkeypatch, project_id, revision, sample_times,
        expected, *, fps=10, expected_duration=None):
    from video_director import film_render, prober, renderer

    assert len(sample_times) == 4 and len(expected) == 4, (sample_times, expected)

    look = film_render.look_project_film(
        project_id, expected_revision=revision, times=sample_times)
    assert look["ok"] is True, look
    assert look["revision"] == revision
    assert look["determinism_status"] == "PASS"
    assert look["sample_times"] == sample_times
    resampling = getattr(Image, "Resampling", Image)
    crops = [
        (0, 0, 640, 360),
        (640, 0, 1280, 360),
        (1280, 0, 1920, 360),
        (0, 388, 640, 748),
    ]
    with Image.open(look["image_path"]) as contact_sheet:
        sheet = contact_sheet.convert("RGB")
        look_tiles = [
            sheet.crop(crop).resize((160, 90), resampling.BOX)
            for crop in crops[:len(sample_times)]
        ]
    look_analysis = [
        _edit_parity_analyze(tile, spec, ("browser_look", timestamp))
        for timestamp, tile, spec in zip(sample_times, look_tiles, expected)
    ]

    result = film_render.render_project_film(project_id, revision, fps=fps)
    output = Path(result["mp4_path"])
    assert result["ok"] is True, result
    assert result["rendered_revision"] == revision
    assert result["current"] is True
    assert result["fps"] == fps
    assert result["qc_status"] in {"PASS", "WARNING"}, result
    assert Path(result["qc_report_path"]).is_file()
    assert output.is_file() and output.stat().st_size > 0
    if expected_duration is not None:
        assert result["duration"] == pytest.approx(expected_duration, abs=0.15)
    probe = prober.probe_media(str(output))
    assert probe.has_video_stream is True
    if expected_duration is not None:
        assert probe.duration is not None
        assert abs(float(probe.duration) - expected_duration) <= 0.15

    frame_indices = [round(timestamp * fps) for timestamp in sample_times]
    selection = "+".join(f"eq(n\\,{index})" for index in frame_indices)
    pattern = tmp_path / f"{project_id}-edit-parity-export-%02d.png"
    extracted = subprocess.run(
        [
            renderer._ffmpeg(), "-y", "-loglevel", "error", "-i", str(output),
            "-vf", f"select={selection}", "-fps_mode", "passthrough",
            "-frames:v", str(len(frame_indices)), str(pattern),
        ],
        capture_output=True, text=True, timeout=60, check=False,
    )
    assert extracted.returncode == 0, extracted.stderr[-2000:]
    exported_analysis = []
    look_vs_mp4 = []
    for position, (timestamp, look_tile, spec) in enumerate(
            zip(sample_times, look_tiles, expected), start=1):
        frame_path = tmp_path / f"{project_id}-edit-parity-export-{position:02d}.png"
        assert frame_path.is_file() and frame_path.stat().st_size > 0, {
            "timestamp": timestamp,
            "files": sorted(path.name for path in tmp_path.glob(
                f"{project_id}-edit-parity-export-*.png"))}
        with Image.open(frame_path) as frame:
            exported = frame.convert("RGB")
            assert exported.size == (160, 90), exported.size
        mp4_info = _edit_parity_analyze(exported, spec, ("exported_mp4", timestamp))
        exported_analysis.append(mp4_info)
        look_info = look_analysis[position - 1]
        mean_diff = _edit_parity_mean_abs_diff(look_tile, exported)
        comparison = {
            "timestamp": timestamp,
            "frame_index": frame_indices[position - 1],
            "mean_abs_diff": mean_diff,
        }
        if spec[0] == "red":
            centroid_diff = [
                abs(a - b) for a, b in zip(look_info["centroid"], mp4_info["centroid"])
            ]
            comparison["centroid_diff"] = [round(value, 2) for value in centroid_diff]
            assert max(centroid_diff) <= 3.5, (
                "look/mp4 red centroid mismatch", comparison, look_info, mp4_info)
            box_diff = max(
                abs(a - b) for a, b in zip(look_info["box_pixel"], mp4_info["box_pixel"])
            )
            bg_diff = max(
                abs(a - b)
                for a, b in zip(look_info["background_pixel"], mp4_info["background_pixel"])
            )
            comparison["box_pixel_diff"] = box_diff
            comparison["background_pixel_diff"] = bg_diff
            assert box_diff <= 30, (
                "look/mp4 keyframe box pixel mismatch", comparison, look_info, mp4_info)
            assert bg_diff <= 25, (
                "look/mp4 background pixel mismatch", comparison, look_info, mp4_info)
        else:
            center_diff = max(
                abs(a - b)
                for a, b in zip(look_info["center_pixel"], mp4_info["center_pixel"])
            )
            comparison["center_pixel_diff"] = center_diff
            assert center_diff <= 25, (
                "look/mp4 green clip pixel mismatch", comparison, look_info, mp4_info)
        assert mean_diff <= 8.0, (
            "look/mp4 frame mean pixel mismatch", comparison)
        look_vs_mp4.append(comparison)

    evidence = {
        "project_id": project_id,
        "revision": revision,
        "fps": fps,
        "sample_times": sample_times,
        "expected": [
            {"kind": color, **({} if cx is None else {"center_x": cx})}
            for color, cx in expected
        ],
        "look_analysis": look_analysis,
        "mp4_analysis": exported_analysis,
        "look_vs_mp4": look_vs_mp4,
        "qc_status": result["qc_status"],
        "duration": result["duration"],
    }
    print("EDIT_PARITY_EVIDENCE " + json.dumps(evidence, ensure_ascii=False))
    return result, look, evidence


def test_insert_ripple_keyframes_match_browser_look_and_real_mp4(tmp_path, monkeypatch):
    pytest.importorskip("playwright.sync_api")
    from video_director import film_document as fd
    from video_director import renderer

    try:
        renderer._ffmpeg()
    except Exception as exc:  # pragma: no cover - environment-dependent binary
        pytest.skip(f"FFmpeg is unavailable in this environment: {exc}")

    project_id, revision, _project = _write_edit_parity_fixture(
        tmp_path, monkeypatch, project_id="edit-parity-insert")
    result = fd.edit_project_film(project_id, revision, [{
        "op": "insert_ripple", "track_id": "video-main", "at": 0.4,
        "clip": {
            "id": "inserted-green", "tag": "video",
            "attrs": {
                "src": "assets/green.webm#t=0,0.2", "at": "0.4",
                "style": _EDIT_PARITY_GREEN_STYLE,
            },
        },
    }], require_base=True, source="edit-parity-insert-test")
    clips, current_rev = _edit_parity_clips(project_id)
    assert current_rev == result["rev"]
    right_id = result["ops"][0]["split_ids"]["clip-a"]
    assert _edit_parity_keyframes(clips["clip-a"]) == [
        {"at": 0.0, "value": 0.125, "easing": "linear"},
        {"at": 0.4, "value": 0.425, "easing": "linear"},
    ]
    assert _edit_parity_keyframes(clips[right_id]) == [
        {"at": 0.0, "value": 0.425, "easing": "linear"},
        {"at": 0.6, "value": 0.875, "easing": "linear"},
    ]
    assert float(clips[right_id]["attrs"]["at"]) == pytest.approx(0.6)
    assert clips["inserted-green"]["attrs"]["at"] == "0.4"
    _assert_edit_look_and_mp4_parity(
        tmp_path, monkeypatch, project_id, result["rev"],
        [0.2, 0.5, 0.7, 0.9],
        [("red", 44.0), ("green", None), ("red", 80.0), ("red", 104.0)],
        expected_duration=1.2,
    )


def test_overwrite_keyframes_match_browser_look_and_real_mp4(tmp_path, monkeypatch):
    pytest.importorskip("playwright.sync_api")
    from video_director import film_document as fd
    from video_director import renderer

    try:
        renderer._ffmpeg()
    except Exception as exc:  # pragma: no cover - environment-dependent binary
        pytest.skip(f"FFmpeg is unavailable in this environment: {exc}")

    project_id, revision, _project = _write_edit_parity_fixture(
        tmp_path, monkeypatch, project_id="edit-parity-overwrite")
    state = fd.read_project_film(project_id)
    new_clip = {
        "id": "overwrite-green", "tag": "video",
        "attrs": {
            "src": "assets/green.webm#t=0,0.2", "at": "0.4",
            "style": _EDIT_PARITY_GREEN_STYLE,
        },
    }
    operations = fd.build_overwrite_operations(state["doc"], "video-main", new_clip, 0.4)
    result = fd.edit_project_film(project_id, revision, operations,
                                  require_base=True, source="edit-parity-overwrite-test")
    clips, current_rev = _edit_parity_clips(project_id)
    assert current_rev == result["rev"]
    assert _edit_parity_keyframes(clips["clip-a"]) == [
        {"at": 0.0, "value": 0.125, "easing": "linear"},
        {"at": 0.4, "value": 0.425, "easing": "linear"},
    ]
    assert clips["overwrite-green"]["attrs"]["at"] == "0.4"
    right = next(
        clip for clip in clips.values()
        if clip["attrs"].get("src", "").endswith("#t=0.6,1")
        and clip["attrs"].get("at") == "0.6"
    )
    assert _edit_parity_keyframes(right) == [
        {"at": 0.0, "value": 0.575, "easing": "linear"},
        {"at": 0.4, "value": 0.875, "easing": "linear"},
    ]
    _assert_edit_look_and_mp4_parity(
        tmp_path, monkeypatch, project_id, result["rev"],
        [0.2, 0.5, 0.7, 0.9],
        [("red", 44.0), ("green", None), ("red", 104.0), ("red", 128.0)],
        expected_duration=1.0,
    )


def test_ripple_delete_keyframes_match_browser_look_and_real_mp4(tmp_path, monkeypatch):
    pytest.importorskip("playwright.sync_api")
    from video_director import film_document as fd
    from video_director import renderer

    try:
        renderer._ffmpeg()
    except Exception as exc:  # pragma: no cover - environment-dependent binary
        pytest.skip(f"FFmpeg is unavailable in this environment: {exc}")

    project_id, revision, _project = _write_edit_parity_fixture(
        tmp_path, monkeypatch, project_id="edit-parity-ripple", include_target=True)
    result = fd.edit_project_film(project_id, revision, [{
        "op": "ripple_delete", "clip": "clip-b", "scope": "all",
        "split_ids": {"clip-a": "clip-a-right"},
    }], require_base=True, source="edit-parity-ripple-test")
    clips, current_rev = _edit_parity_clips(project_id)
    assert current_rev == result["rev"]
    assert "clip-b" not in clips
    assert _edit_parity_keyframes(clips["clip-a"]) == [
        {"at": 0.0, "value": 0.125, "easing": "linear"},
        {"at": 0.4, "value": 0.425, "easing": "linear"},
    ]
    right = clips["clip-a-right"]
    assert float(right["attrs"]["at"]) == pytest.approx(0.4)
    assert right["attrs"]["src"].endswith("#t=0.6,1")
    assert _edit_parity_keyframes(right) == [
        {"at": 0.0, "value": 0.575, "easing": "linear"},
        {"at": 0.4, "value": 0.875, "easing": "linear"},
    ]
    _assert_edit_look_and_mp4_parity(
        tmp_path, monkeypatch, project_id, result["rev"],
        [0.2, 0.4, 0.5, 0.7],
        [("red", 44.0), ("red", 92.0), ("red", 104.0), ("red", 128.0)],
        expected_duration=0.8,
    )


def test_cross_clip_split_keyframes_match_browser_look_and_real_mp4(tmp_path, monkeypatch):
    pytest.importorskip("playwright.sync_api")
    from video_director import film_document as fd
    from video_director import renderer

    try:
        renderer._ffmpeg()
    except Exception as exc:  # pragma: no cover - environment-dependent binary
        pytest.skip(f"FFmpeg is unavailable in this environment: {exc}")

    project_id, revision, _project = _write_edit_parity_fixture(
        tmp_path, monkeypatch, project_id="edit-parity-split")
    result = fd.edit_project_film(project_id, revision, [{
        "op": "split", "clip": "clip-a", "at": 0.4, "new_id": "clip-a-right",
    }], require_base=True, source="edit-parity-split-test")
    clips, current_rev = _edit_parity_clips(project_id)
    assert current_rev == result["rev"]
    assert _edit_parity_keyframes(clips["clip-a"]) == [
        {"at": 0.0, "value": 0.125, "easing": "linear"},
        {"at": 0.4, "value": 0.425, "easing": "linear"},
    ]
    right = clips["clip-a-right"]
    assert float(right["attrs"]["at"]) == pytest.approx(0.4)
    assert right["attrs"]["src"].endswith("#t=0.4,1")
    assert _edit_parity_keyframes(right) == [
        {"at": 0.0, "value": 0.425, "easing": "linear"},
        {"at": 0.6, "value": 0.875, "easing": "linear"},
    ]
    _assert_edit_look_and_mp4_parity(
        tmp_path, monkeypatch, project_id, result["rev"],
        [0.2, 0.5, 0.7, 0.9],
        [("red", 44.0), ("red", 80.0), ("red", 104.0), ("red", 128.0)],
        expected_duration=1.0,
    )


def _write_range_export_fixture(
    tmp_path, monkeypatch, *, include_audio=False, fps=10
):
    from video_director import config, film_document as fd, renderer

    monkeypatch.setenv("VIDEO_DIRECTOR_STORAGE_ROOT", str(tmp_path / "composer"))
    project_id = "range-export-e2e"
    project = config.project_dir(project_id)
    assets = project / "assets"
    scenes = project / "scenes"
    assets.mkdir(parents=True, exist_ok=True)
    scenes.mkdir(parents=True, exist_ok=True)
    ffmpeg = renderer._ffmpeg()
    video = subprocess.run(
        [ffmpeg, "-y", "-loglevel", "error", "-f", "lavfi",
         "-i", "color=c=0x00cc00:s=160x90:r=10:d=2", "-an",
         "-c:v", "libvpx", "-deadline", "realtime", "-cpu-used", "8",
         "-b:v", "100k", "-pix_fmt", "yuv420p", str(assets / "green.webm")],
        capture_output=True, text=True, timeout=60,
    )
    assert video.returncode == 0, video.stderr[-2000:]
    Image.new("RGB", (20, 20), (0, 0, 220)).save(assets / "blue.png")
    if include_audio:
        tone = subprocess.run(
            [ffmpeg, "-y", "-loglevel", "error", "-f", "lavfi",
             "-i", "sine=frequency=440:sample_rate=48000:duration=2",
             "-c:a", "pcm_s16le", str(assets / "tone.wav")],
            capture_output=True, text=True, timeout=60,
        )
        assert tone.returncode == 0, tone.stderr[-2000:]
    scene_html = '''<!doctype html>
<html><head><meta charset="utf-8"><style>
html,body{margin:0;width:100%;height:100%;overflow:hidden;background:#000}
#bg{position:fixed;inset:0}
</style></head><body><div id="bg"></div><script>
window.film={duration:2,ready:Promise.resolve(),frame:function(t){
  var idx=Math.round(t*10+0.0001);
  var r=Math.min(220,20+idx*15);
  var b=Math.max(20,220-idx*15);
  document.getElementById('bg').style.backgroundColor='rgb('+r+',40,'+b+')';
}};
</script></body></html>'''
    (scenes / "opening.html").write_text(scene_html, encoding="utf-8")
    audio_html = ""
    if include_audio:
        audio_html = (
            '<section id="audio-track" data-label="音频层">'
            '<audio id="tone" src="assets/tone.wav#t=0,2" at="0" speed="1.5" '
            'fade="0.2,0.3" volume="0.8"></audio></section>'
        )
    film_html = f'''<!doctype html>
<html><head><meta charset="utf-8"><meta name="viewport" content="width=160,height=90">
<meta name="film-fps" content="{fps}">
<style>html,body{{margin:0;width:100%;height:100%;overflow:hidden;background:#000}}</style>
</head><body>
<section id="scene-track" data-label="HTML场景">
<iframe id="scene-bg" src="scenes/opening.html#t=0,2" at="0"
 style="left:0px;top:0px;width:160px;height:90px"></iframe>
</section>
<section id="video-track" data-label="视频层">
<video id="video-green" src="assets/green.webm#t=0,2" at="0"
 style="left:0px;top:0px;width:40px;height:40px;object-fit:fill"></video>
</section>
<section id="image-track" data-label="图片层">
<img id="image-blue" src="assets/blue.png#t=0,2" at="0"
 style="left:140px;top:0px;width:20px;height:20px;object-fit:fill"/>
</section>
{audio_html}
</body></html>'''
    (project / fd.FILM_NAME).write_text(film_html, encoding="utf-8")
    state = fd.read_project_film(project_id)
    assert state["exists"], state
    if include_audio:
        saved = fd.edit_project_film(
            project_id, state["rev"],
            [{"op": "set", "clip": "tone", "field": "volume_envelope",
              "value": [{"t": 0, "v": 1}, {"t": 1.333333, "v": 0.25}]}],
            require_base=True, source="range-audio-fixture",
        )
        assert saved["ok"], saved
        state = fd.read_project_film(project_id)
    return project_id, state["rev"], project


def _extract_mp4_frames(ffmpeg: str, output: Path, tmp_path: Path, indices, prefix: str):
    selection = "+".join(f"eq(n\\,{index})" for index in indices)
    pattern = tmp_path / f"{prefix}-%02d.png"
    completed = subprocess.run(
        [ffmpeg, "-y", "-loglevel", "error", "-i", str(output),
         "-vf", f"select={selection}", "-fps_mode", "passthrough",
         "-frames:v", str(len(indices)), str(pattern)],
        capture_output=True, text=True, timeout=60,
    )
    assert completed.returncode == 0, completed.stderr[-2000:]
    return [tmp_path / f"{prefix}-{index + 1:02d}.png" for index in range(len(indices))]


def _decode_pcm(ffmpeg: str, path: Path):
    from array import array
    import sys
    completed = subprocess.run(
        [ffmpeg, "-v", "error", "-i", str(path), "-vn", "-ac", "1",
         "-ar", "48000", "-f", "f32le", "pipe:1"],
        capture_output=True, timeout=30,
    )
    assert completed.returncode == 0, completed.stderr.decode("utf-8", errors="replace")[-2000:]
    samples = array("f")
    samples.frombytes(completed.stdout)
    if sys.byteorder != "little":
        samples.byteswap()
    return samples


def _pcm_rms(samples, start: float, end: float) -> float:
    import math
    chunk = samples[int(start * 48000):int(end * 48000)]
    assert chunk, (start, end, len(samples))
    return math.sqrt(sum(float(value) * float(value) for value in chunk) / len(chunk))


def test_range_export_renders_exact_absolute_timeline_frames_and_multitrack(tmp_path, monkeypatch):
    pytest.importorskip("playwright.sync_api")
    from video_director import film_document as fd, film_render, prober, renderer

    try:
        ffmpeg = renderer._ffmpeg()
    except Exception as exc:  # pragma: no cover - environment-dependent binary
        pytest.skip(f"FFmpeg is unavailable in this environment: {exc}")

    project_id, revision, project = _write_range_export_fixture(tmp_path, monkeypatch)
    film_before = (project / fd.FILM_NAME).read_bytes()
    history_dir = project / ".video-director"
    assert not history_dir.exists()

    result = film_render.render_project_film(
        project_id, revision, fps=10, range_start_frame=3, range_end_frame=7
    )

    output = Path(result["mp4_path"])
    qc_path = Path(result["qc_report_path"])
    assert result["ok"] is True
    assert result["rendered_revision"] == revision
    assert result["current"] is True
    assert result["revision_status"] == "CURRENT"
    assert result["artifact_kind"] == "final-range"
    assert result["range_start_frame"] == 3
    assert result["range_end_frame"] == 7
    assert result["frame_count"] == 4
    assert result["duration"] == pytest.approx(0.4)
    assert result["timeline_frame_count"] == 20
    assert result["timeline_duration"] == pytest.approx(2.0)
    assert output.name == f"film-final-range-3-7-{revision}.mp4"
    assert qc_path.name == f"film-final-range-3-7-{revision}.json"
    assert output.is_file() and output.stat().st_size > 0
    assert qc_path.is_file()
    assert not (project / "render" / f"film-final-{revision}.mp4").exists()
    assert not (project / "qc" / f"film-final-{revision}.json").exists()

    probe = prober.probe_media(str(output))
    assert probe.has_video_stream is True
    assert probe.duration is not None and abs(float(probe.duration) - 0.4) <= 0.15
    qc = json.loads(qc_path.read_text(encoding="utf-8"))
    assert qc["status"] == "PASS"
    assert qc["artifact_kind"] == "final-range"
    assert qc["range_start_frame"] == 3
    assert qc["range_end_frame"] == 7
    assert qc["range_frame_count"] == 4
    assert qc["range_duration_seconds"] == pytest.approx(0.4)
    assert qc["output"]["frame_count"] == 4
    assert qc["output"]["duration_seconds"] == pytest.approx(0.4, abs=0.15)
    assert qc["visual_samples"][0]["frame"] == 0
    assert qc["visual_samples"][0]["timeline_frame"] == 3
    assert qc["visual_samples"][-1]["timeline_frame"] == 6
    assert qc["current_revision_match"] is True
    assert qc["source_revision"] == revision

    frames = _extract_mp4_frames(
        ffmpeg, output, tmp_path, [0, 1, 2, 3], "range-frame"
    )
    for output_index, frame_path in enumerate(frames):
        timeline_index = 3 + output_index
        with Image.open(frame_path) as frame:
            rgb = frame.convert("RGB")
        assert rgb.size == (160, 90)
        expected_r = min(220, 20 + timeline_index * 15)
        expected_b = max(20, 220 - timeline_index * 15)
        center = rgb.getpixel((80, 45))
        assert abs(center[0] - expected_r) <= 35, (timeline_index, center, expected_r)
        assert abs(center[1] - 40) <= 35, (timeline_index, center)
        assert abs(center[2] - expected_b) <= 35, (timeline_index, center, expected_b)
        video_pixel = rgb.getpixel((10, 10))
        assert video_pixel[1] > 150 and video_pixel[0] < 90 and video_pixel[2] < 90, (
            timeline_index, video_pixel
        )
        image_pixel = rgb.getpixel((150, 10))
        assert image_pixel[2] > 150 and image_pixel[0] < 90 and image_pixel[1] < 90, (
            timeline_index, image_pixel
        )

    assert (project / fd.FILM_NAME).read_bytes() == film_before
    assert fd.read_project_film(project_id)["rev"] == revision
    assert not history_dir.exists()


def test_range_export_audio_matches_full_timeline_mix_without_envelope_reset(tmp_path, monkeypatch):
    pytest.importorskip("playwright.sync_api")
    from video_director import film_document as fd, film_render, renderer

    try:
        ffmpeg = renderer._ffmpeg()
    except Exception as exc:  # pragma: no cover - environment-dependent binary
        pytest.skip(f"FFmpeg is unavailable in this environment: {exc}")

    project_id, revision, _project = _write_range_export_fixture(
        tmp_path, monkeypatch, include_audio=True
    )
    full = film_render.render_project_film(project_id, revision, fps=2)
    ranged = film_render.render_project_film(
        project_id, revision, fps=2, range_start_frame=1, range_end_frame=3
    )
    assert full["duration"] == pytest.approx(2.0)
    assert ranged["duration"] == pytest.approx(1.0)
    assert ranged["range_start_frame"] == 1 and ranged["range_end_frame"] == 3
    assert ranged["audio_tracks_mixed"] == 1

    full_pcm = _decode_pcm(ffmpeg, Path(full["mp4_path"]))
    range_pcm = _decode_pcm(ffmpeg, Path(ranged["mp4_path"]))
    assert len(full_pcm) >= 48000 * 2
    assert len(range_pcm) >= int(48000 * 0.9)
    full_slice = full_pcm[int(0.5 * 48000):int(1.5 * 48000)]
    count = min(len(full_slice), len(range_pcm))
    assert count >= int(48000 * 0.9)
    full_rms = _pcm_rms(full_slice[:count], 0.0, count / 48000)
    range_rms = _pcm_rms(range_pcm[:count], 0.0, count / 48000)
    assert full_rms > 0.02 and range_rms > 0.02
    assert abs(range_rms - full_rms) / full_rms < 0.25, (full_rms, range_rms)
    # Boundary windows must reflect the original envelope/fade instead of
    # restarting from the clip's local 0s or a fresh fade-in.
    for start, end in ((0.0, 0.2), (0.3, 0.5), (0.55, 0.7)):
        full_window = _pcm_rms(full_slice[:count], start, min(end, count / 48000))
        range_window = _pcm_rms(range_pcm[:count], start, min(end, count / 48000))
        assert abs(range_window - full_window) / max(full_window, 1e-6) < 0.30, (
            start, end, full_window, range_window
        )
    assert fd.read_project_film(project_id)["rev"] == revision


@pytest.mark.parametrize(
    ("start", "end"),
    [
        (1, None),
        (None, 2),
        (True, 2),
        (0, False),
        (0.0, 2),
        (0, 2.0),
        ("0", 2),
        (0, "2"),
        (-1, 2),
        (2, 2),
        (3, 2),
        (0, 21),
    ],
)
def test_range_export_invalid_bounds_fail_closed_before_workflow_or_artifacts(
    tmp_path, monkeypatch, start, end
):
    from video_director import film_document as fd, film_render, workflow_run as wf

    project_id, revision, project = _write_range_export_fixture(tmp_path, monkeypatch)
    created_runs = []
    monkeypatch.setattr(wf, "start_run", lambda *args, **kwargs: created_runs.append((args, kwargs)))
    with pytest.raises(fd.FilmError) as rejected:
        wf.run_film_render_async(
            project_id, revision, fps=10, range_start_frame=start, range_end_frame=end
        )
    assert rejected.value.code == "INVALID_FRAME_RANGE"
    assert rejected.value.status == 422
    with pytest.raises(film_render.FilmRenderError) as rejected_direct:
        film_render.render_project_film(
            project_id, revision, fps=10, range_start_frame=start, range_end_frame=end
        )
    assert rejected_direct.value.code == "INVALID_FRAME_RANGE"
    assert rejected_direct.value.status == 422
    assert created_runs == []
    assert not (project / "render").exists()
    assert not (project / "qc").exists()
    assert (project / fd.FILM_NAME).read_bytes()


def test_range_export_api_forwards_fields_and_rejects_invalid_bounds(tmp_path, monkeypatch):
    import importlib
    import threading
    import urllib.error
    import urllib.request
    from http.server import ThreadingHTTPServer
    from video_director import workflow_run as wf

    project_id, revision, project = _write_range_export_fixture(tmp_path, monkeypatch)
    import webui.server as web_server

    web_server = importlib.reload(web_server)
    web_server.COMPOSER_ROOT = tmp_path / "composer"
    server = ThreadingHTTPServer(("127.0.0.1", 0), web_server.Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()

    def post(payload):
        request = urllib.request.Request(
            f"http://127.0.0.1:{server.server_port}/api/editor/film/render",
            data=json.dumps(payload).encode("utf-8"),
            headers={"Content-Type": "application/json", "Connection": "close"},
            method="POST",
        )
        try:
            with urllib.request.urlopen(request, timeout=10) as response:
                return response.status, json.loads(response.read().decode("utf-8"))
        except urllib.error.HTTPError as error:
            return error.code, json.loads(error.read().decode("utf-8"))

    try:
        status, response = post({
            "project_id": project_id, "expected_revision": revision,
            "fps": 10, "range_start_frame": 0,
        })
        assert status == 422, response
        assert response["code"] == "INVALID_FRAME_RANGE"

        captured = []
        monkeypatch.setattr(
            wf, "run_film_render_async",
            lambda *args, **kwargs: captured.append((args, kwargs)) or "range-api-run",
        )
        status, response = post({
            "project_id": project_id, "expected_revision": revision,
            "fps": 10, "range_start_frame": 2, "range_end_frame": 6,
        })
        assert status == 202, response
        assert response["ok"] is True
        assert response["run_id"] == "range-api-run"
        assert response["range_start_frame"] == 2
        assert response["range_end_frame"] == 6
        assert captured[0][0][:2] == (project_id, revision)
        assert captured[0][1]["range_start_frame"] == 2
        assert captured[0][1]["range_end_frame"] == 6
        assert not (project / "render").exists()
        assert not (project / "qc").exists()
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


def test_range_export_workflow_entrypoint_forwards_range_fields_to_worker(
    tmp_path, monkeypatch
):
    from video_director import workflow_run as wf

    project_id, revision, _project = _write_range_export_fixture(tmp_path, monkeypatch)
    starts = []
    threads = []

    class CapturedThread:
        def __init__(self, *args, **kwargs):
            self.args = args
            self.kwargs = kwargs
            self.started = False
            threads.append(self)

        def start(self):
            self.started = True

    monkeypatch.setattr(
        wf, "start_run",
        lambda kind, **kwargs: starts.append((kind, kwargs)) or "range-workflow-run",
    )
    monkeypatch.setattr(wf.threading, "Thread", CapturedThread)
    run_id = wf.run_film_render_async(
        project_id, revision, fps=10, range_start_frame=1, range_end_frame=3
    )
    assert run_id == "range-workflow-run"
    assert starts[0][0] == "film_render_final"
    assert len(threads) == 1 and threads[0].started is True
    assert threads[0].kwargs["args"][4] == "final"
    assert threads[0].kwargs["kwargs"]["range_start_frame"] == 1
    assert threads[0].kwargs["kwargs"]["range_end_frame"] == 3


def test_range_export_worker_forwards_range_fields_and_accepts_timeline_end(
    tmp_path, monkeypatch
):
    from video_director import film_document as fd, film_render, prober, workflow_run as wf

    project_id, revision, _project = _write_range_export_fixture(tmp_path, monkeypatch)
    state = fd.read_project_film(project_id)
    assert film_render.validate_frame_range_for_document(
        state["doc"], 10, 18, 20
    ) == (18, 20)
    with pytest.raises(film_render.FilmRenderError) as rejected:
        film_render.validate_frame_range_for_document(state["doc"], 10, 18, 21)
    assert rejected.value.code == "INVALID_FRAME_RANGE"

    captured = {}
    output = tmp_path / "worker-range.mp4"
    qc = tmp_path / "worker-range.json"
    output.write_bytes(b"worker-range-mp4")
    qc.write_text("{}", encoding="utf-8")

    def fake_render(pid, **kwargs):
        captured["pid"] = pid
        captured.update(kwargs)
        return {
            "mp4_path": str(output), "qc_report_path": str(qc),
            "duration": 0.2, "rendered_revision": revision, "current": True,
        }

    class FakeProbe:
        has_video_stream = True
        duration = 0.2

    monkeypatch.setattr(film_render, "render_project_film", fake_render)
    monkeypatch.setattr(prober, "probe_media", lambda _path: FakeProbe())
    monkeypatch.setattr(wf, "step_update", lambda *args, **kwargs: None)
    monkeypatch.setattr(
        wf, "finish_run",
        lambda run_id, status, result=None: captured.update(
            {"status": status, "result": result}
        ),
    )
    wf._film_render_worker(
        "range-worker-run", project_id, revision, 10, "final",
        range_start_frame=2, range_end_frame=4,
    )
    assert captured["pid"] == project_id
    assert captured["expected_revision"] == revision
    assert captured["fps"] == 10
    assert captured["range_start_frame"] == 2
    assert captured["range_end_frame"] == 4
    assert captured["status"] == wf.COMPLETED
    assert captured["result"]["verified"] is True


def test_range_export_revision_change_publishes_neither_range_mp4_nor_qc(tmp_path, monkeypatch):
    pytest.importorskip("playwright.sync_api")
    from video_director import film_document as fd, film_render, renderer

    try:
        renderer._ffmpeg()
    except Exception as exc:  # pragma: no cover - environment-dependent binary
        pytest.skip(f"FFmpeg is unavailable in this environment: {exc}")

    project_id, revision, project = _write_range_export_fixture(tmp_path, monkeypatch)
    original_run_ffmpeg = film_render._run_ffmpeg
    mutation = {"done": False, "revision": None}

    def change_document_after_encode(*args, **kwargs):
        result = original_run_ffmpeg(*args, **kwargs)
        if not mutation["done"]:
            changed = fd.edit_project_film(
                project_id, revision,
                [{"op": "set", "clip": "video-green", "field": "title",
                  "value": "在区间导出期间修改"}],
                require_base=True, source="range-revision-change-test",
            )
            assert changed.get("ok") is True, changed
            mutation["done"] = True
            mutation["revision"] = changed["rev"]
        return result

    monkeypatch.setattr(film_render, "_run_ffmpeg", change_document_after_encode)
    with pytest.raises(film_render.FilmRenderError) as rejected:
        film_render.render_project_film(
            project_id, revision, fps=4, range_start_frame=1, range_end_frame=3
        )
    assert mutation["done"] is True and mutation["revision"] != revision
    assert rejected.value.code == "REVISION_CONFLICT"
    assert rejected.value.status == 409
    assert not (project / "render" / f"film-final-range-1-3-{revision}.mp4").exists()
    assert not (project / "qc" / f"film-final-range-1-3-{revision}.json").exists()
    assert not (project / "render" / f"film-final-{revision}.mp4").exists()


def test_full_and_range_exports_do_not_overwrite_each_other(tmp_path, monkeypatch):
    pytest.importorskip("playwright.sync_api")
    from video_director import film_document as fd, film_render, renderer

    try:
        renderer._ffmpeg()
    except Exception as exc:  # pragma: no cover - environment-dependent binary
        pytest.skip(f"FFmpeg is unavailable in this environment: {exc}")

    project_id, revision, project = _write_range_export_fixture(tmp_path, monkeypatch)
    film_before = (project / fd.FILM_NAME).read_bytes()
    full = film_render.render_project_film(project_id, revision, fps=2)
    first = film_render.render_project_film(
        project_id, revision, fps=2, range_start_frame=0, range_end_frame=1
    )
    second = film_render.render_project_film(
        project_id, revision, fps=2, range_start_frame=1, range_end_frame=2
    )
    full_path = Path(full["mp4_path"])
    first_path = Path(first["mp4_path"])
    second_path = Path(second["mp4_path"])
    assert full_path.name == f"film-final-{revision}.mp4"
    assert first_path.name == f"film-final-range-0-1-{revision}.mp4"
    assert second_path.name == f"film-final-range-1-2-{revision}.mp4"
    assert len({full_path.name, first_path.name, second_path.name}) == 3
    for item in (full, first, second):
        assert Path(item["mp4_path"]).is_file()
        assert Path(item["qc_report_path"]).is_file()
        assert Path(item["qc_report_path"]).name.endswith(".json")
    assert full_path.read_bytes() != first_path.read_bytes()
    assert (project / fd.FILM_NAME).read_bytes() == film_before
    assert fd.read_project_film(project_id)["rev"] == revision


def test_range_export_preserves_unmatched_final_and_placeholder_gates(tmp_path, monkeypatch):
    pytest.importorskip("playwright.sync_api")
    from video_director import film_document as fd, film_render, renderer

    try:
        renderer._ffmpeg()
    except Exception as exc:  # pragma: no cover - environment-dependent binary
        pytest.skip(f"FFmpeg is unavailable in this environment: {exc}")

    project_id, _revision, project = _write_range_export_fixture(tmp_path, monkeypatch)
    state = fd.read_project_film(project_id)
    document = state["doc"]
    document["tracks"].append({
        "id": "unmatched-track",
        "attrs": {"data-label": "未匹配"},
        "clips": [fd.create_unmatched_slot(
            "People crossing a night street", 1.0, at=0,
            reason="NO_CANDIDATE", clip_id="slot-range-1",
        )],
    })
    (project / fd.FILM_NAME).write_bytes(fd.serialize_film(document).encode("utf-8"))
    revision = fd.read_project_film(project_id)["rev"]

    with pytest.raises(film_render.FilmRenderError) as rejected:
        film_render.render_project_film(
            project_id, revision, fps=2, range_start_frame=0, range_end_frame=1
        )
    assert rejected.value.code == "UNMATCHED_SLOTS_PRESENT"
    assert rejected.value.status == 409
    assert not (project / "render").exists()

    result = film_render.render_project_film(
        project_id, revision, fps=2, range_start_frame=0, range_end_frame=1,
        unmatched_export_mode="placeholder",
    )
    output = Path(result["mp4_path"])
    qc_path = Path(result["qc_report_path"])
    assert result["delivery_status"] == "NON_FINAL"
    assert result["finalizable"] is False
    assert result["artifact_kind"] == "non-final-range"
    assert result["range_start_frame"] == 0 and result["range_end_frame"] == 1
    assert output.name == f"film-non-final-range-0-1-{revision}.mp4"
    assert qc_path.name == f"film-non-final-range-0-1-{revision}.json"
    assert output.is_file() and output.stat().st_size > 0
    report = json.loads(qc_path.read_text(encoding="utf-8"))
    assert report["status"] == "NON_FINAL"
    assert report["artifact_kind"] == "non-final-range"
    assert report["finalizable"] is False
    assert report["unmatched_slot_ids"] == ["slot-range-1"]
    assert not (project / "render" / f"film-final-{revision}.mp4").exists()
    assert not (project / "render" / f"film-final-range-0-1-{revision}.mp4").exists()
    assert not (project / "qc" / f"film-final-range-0-1-{revision}.json").exists()


def test_studio_range_export_browser_ui_in_out_invalidation_and_download(tmp_path, monkeypatch):
    pytest.importorskip("playwright.sync_api")
    import importlib
    import threading
    from http.server import ThreadingHTTPServer
    from playwright.sync_api import sync_playwright
    from video_director import config, film_document as fd

    monkeypatch.setenv("VIDEO_DIRECTOR_STORAGE_ROOT", str(tmp_path / "composer"))
    project_id = "range-ui-project"
    project = config.project_dir(project_id)
    (project / "assets").mkdir(parents=True)
    Image.new("RGB", (20, 20), (200, 30, 30)).save(project / "assets" / "still.png")
    film_html = '''<!doctype html>
<html><head><meta charset="utf-8"><meta name="viewport" content="width=160,height=90">
<meta name="film-fps" content="10">
<style>html,body{margin:0;width:100%;height:100%;overflow:hidden;background:#000}</style>
</head><body><section id="video-main" data-label="Main">
<img id="clip-a" src="assets/still.png#t=0,1" at="0"
 style="left:0px;top:0px;width:160px;height:90px;object-fit:fill"/>
</section></body></html>'''
    (project / fd.FILM_NAME).write_text(film_html, encoding="utf-8")
    initial = fd.read_project_film(project_id)
    revision = initial["rev"]
    second_project_id = "range-ui-project-two"
    second_project = config.project_dir(second_project_id)
    (second_project / "assets").mkdir(parents=True)
    Image.new("RGB", (20, 20), (30, 30, 200)).save(second_project / "assets" / "still.png")
    (second_project / fd.FILM_NAME).write_text(film_html, encoding="utf-8")
    second_revision = fd.read_project_film(second_project_id)["rev"]
    render_dir = project / "render"
    qc_dir = project / "qc"
    render_dir.mkdir()
    qc_dir.mkdir()
    mp4_path = render_dir / f"film-final-range-2-6-{revision}.mp4"
    qc_path = qc_dir / f"film-final-range-2-6-{revision}.json"
    mp4_path.write_bytes(b"range-ui-mp4")
    qc_path.write_text('{"status":"PASS"}', encoding="utf-8")

    import webui.server as web_server

    web_server = importlib.reload(web_server)
    web_server.COMPOSER_ROOT = tmp_path / "composer"
    server = ThreadingHTTPServer(("127.0.0.1", 0), web_server.Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    render_requests = []
    run_id = "range-ui-run"

    def handle_render(route):
        payload = json.loads(route.request.post_data or "{}")
        render_requests.append(payload)
        route.fulfill(
            status=202,
            content_type="application/json",
            body=json.dumps({
                "ok": True, "run_id": run_id, "project_id": project_id,
                "expected_revision": payload.get("expected_revision"),
                "range_start_frame": payload.get("range_start_frame"),
                "range_end_frame": payload.get("range_end_frame"),
            }),
        )

    def handle_workflow(route):
        expected = render_requests[-1].get("expected_revision", revision)
        start = render_requests[-1].get("range_start_frame", 2)
        end = render_requests[-1].get("range_end_frame", 6)
        route.fulfill(
            status=200,
            content_type="application/json",
            body=json.dumps({
                "run_id": run_id, "status": "COMPLETED", "current": None,
                "result": {
                    "ok": True, "verified": True,
                    "mp4_path": str(mp4_path), "qc_report_path": str(qc_path),
                    "rendered_revision": expected, "current_revision": expected,
                    "current": True, "revision_status": "CURRENT",
                    "width": 160, "height": 90,
                    "duration": (end - start) / 10.0,
                    "frame_count": end - start,
                    "range_start_frame": start, "range_end_frame": end,
                    "artifact_kind": "final-range",
                    "qc_status": "PASS", "determinism_status": "PASS",
                    "audio_signal_status": "NOT_PRESENT", "warnings": [],
                },
            }, ensure_ascii=False),
        )

    try:
        with sync_playwright() as playwright:
            browser = playwright.chromium.launch(headless=True)
            context = browser.new_context(viewport={"width": 1440, "height": 1000})
            page = context.new_page()
            page_errors = []
            page.on("pageerror", lambda error: page_errors.append(str(error)))
            page.route("**/api/editor/film/render", handle_render)
            page.route("**/api/workflows/" + run_id, handle_workflow)
            try:
                page.set_default_navigation_timeout(10_000)
                response = page.goto(
                    f"http://127.0.0.1:{server.server_port}/",
                    wait_until="domcontentloaded",
                )
                assert response and response.status == 200
                page.wait_for_function("typeof window.filmStudioToggle === 'function'")
                page.locator("#tab-editor").click()
                page.locator("#pane-editor").wait_for(state="visible")
                page.wait_for_function(
                    "() => { const select=document.querySelector('#editor-project'); return !!select && select.options.length>0; }"
                )
                page.evaluate("""pid => {
                  const select=document.querySelector('#editor-project');
                  let option=[...select.options].find(item=>item.value===pid);
                  if(!option){option=new Option(pid,pid);select.add(option);}
                  select.value=pid;
                  select.dispatchEvent(new Event('change',{bubbles:true}));
                }""", project_id)
                page.locator("#film-studio-panel.fs-studio-expanded").wait_for(state="visible")
                page.locator('#fs-timeline .fs-clip[data-clip="clip-a"]').wait_for(state="visible")
                range_button = page.locator('#fs-react-toolbar [data-film-action="render-range"]')
                range_button.wait_for(state="visible")
                status = page.locator('#fs-react-toolbar [data-export-range-status="true"]')
                clear_button = page.locator('#fs-react-toolbar [data-film-action="export-range-clear"]')

                # Frame 0 is a valid In value, so Clear must stay enabled and reset both bounds.
                page.evaluate("window.filmStudioSeek(0)")
                page.wait_for_function(
                    "() => Math.abs((window.filmStudioStore?.getField('playhead') ?? -1)) < 0.001",
                    timeout=5000,
                )
                page.locator('#fs-react-toolbar [data-film-action="export-range-in"]').click()
                page.wait_for_function(
                    "() => window.filmStudioStore?.getField('exportRangeStartFrame') === 0 && window.filmStudioStore?.getField('exportRangeEndFrame') === null",
                    timeout=5000,
                )
                assert clear_button.is_enabled()
                assert range_button.is_disabled()
                assert "帧 0" in status.inner_text()
                clear_button.click()
                page.wait_for_function(
                    "() => window.filmStudioStore?.getField('exportRangeStartFrame') === null && window.filmStudioStore?.getField('exportRangeEndFrame') === null",
                    timeout=5000,
                )
                assert range_button.is_disabled()
                assert "In 未设置 / Out 未设置" in status.inner_text()

                # In=0 with Out=0 is invalid, but Clear remains available and resets both bounds.
                page.locator('#fs-react-toolbar [data-film-action="export-range-in"]').click()
                page.wait_for_function(
                    "() => window.filmStudioStore?.getField('exportRangeStartFrame') === 0",
                    timeout=5000,
                )
                page.locator('#fs-react-toolbar [data-film-action="export-range-out"]').click()
                page.wait_for_function(
                    "() => window.filmStudioStore?.getField('exportRangeEndFrame') === 0",
                    timeout=5000,
                )
                assert clear_button.is_enabled()
                assert range_button.is_disabled()
                clear_button.click()
                page.wait_for_function(
                    "() => window.filmStudioStore?.getField('exportRangeStartFrame') === null && window.filmStudioStore?.getField('exportRangeEndFrame') === null",
                    timeout=5000,
                )
                assert range_button.is_disabled()
                assert "In 未设置 / Out 未设置" in status.inner_text()

                page.evaluate("window.filmStudioSeek(0.2)")
                page.wait_for_function(
                    "() => Math.abs((window.filmStudioStore?.getField('playhead') ?? -1) - 0.2) < 0.001",
                    timeout=5000,
                )
                page.locator('#fs-react-toolbar [data-film-action="export-range-in"]').click()
                page.wait_for_function(
                    "() => window.filmStudioStore?.getField('exportRangeStartFrame') === 2",
                    timeout=5000,
                )
                status = page.locator('#fs-react-toolbar [data-export-range-status="true"]')
                assert "帧 2" in status.inner_text()
                assert "00:00.200" in status.inner_text()
                assert range_button.is_disabled()

                page.evaluate("window.filmStudioSeek(0.6)")
                page.wait_for_function(
                    "() => Math.abs((window.filmStudioStore?.getField('playhead') ?? -1) - 0.6) < 0.001",
                    timeout=5000,
                )
                page.locator('#fs-react-toolbar [data-film-action="export-range-out"]').click()
                page.wait_for_function(
                    "() => window.filmStudioStore?.getField('exportRangeEndFrame') === 6",
                    timeout=5000,
                )
                assert "区间 2–6 帧（0.400 秒）" in status.inner_text()
                assert range_button.is_enabled()

                range_button.click()
                page.wait_for_function(
                    "() => window.filmStudioStore?.getField('rendering') === true",
                    timeout=5000,
                )
                page.locator("#fs-render-result").wait_for(state="visible", timeout=10_000)
                page.wait_for_function(
                    "() => window.filmStudioStore?.getField('rendering') === false",
                    timeout=5000,
                )
                assert render_requests == [{
                    "project_id": project_id,
                    "expected_revision": revision,
                    "range_start_frame": 2,
                    "range_end_frame": 6,
                }], render_requests
                result_text = page.locator("#fs-render-result-text").inner_text()
                assert "区间帧 2–6" in result_text
                assert "0.40 秒" in result_text
                assert revision in result_text
                link = page.locator("#fs-render-download")
                assert link.is_visible()
                assert link.get_attribute("href") == "/file?path=" + __import__("urllib.parse").parse.quote(str(mp4_path), safe="")
                assert page.locator("#fs-qc-download").is_visible()

                edited = fd.edit_project_film(
                    project_id, revision,
                    [{"op": "set", "clip": "clip-a", "field": "title", "value": "UI revision changed"}],
                    require_base=True, source="range-ui-revision-change",
                )
                assert edited.get("ok") is True, edited
                new_revision = edited["rev"]
                assert new_revision != revision
                page.evaluate("window.filmStudioReload()")
                page.wait_for_function(
                    "arg => window.filmStudioStore?.getField('revision') === arg",
                    arg=new_revision, timeout=15000,
                )
                page.wait_for_function(
                    "() => window.filmStudioStore?.getField('exportRangeStartFrame') === null && window.filmStudioStore?.getField('exportRangeEndFrame') === null",
                    timeout=5000,
                )
                assert page.evaluate("window.filmStudioStore?.getField('exportRangeProjectId')") == ""
                assert page.evaluate("window.filmStudioStore?.getField('exportRangeRevision')") == ""
                range_button = page.locator('#fs-react-toolbar [data-film-action="render-range"]')
                assert range_button.is_disabled()
                assert "当前播放头帧" in status.inner_text()

                # A second range selection is bound to the new revision, then
                # invalidated again when the Studio switches projects.
                page.evaluate("window.filmStudioSeek(0.1)")
                page.locator('#fs-react-toolbar [data-film-action="export-range-in"]').click()
                page.wait_for_function(
                    "() => window.filmStudioStore?.getField('exportRangeStartFrame') === 1",
                    timeout=5000,
                )
                page.evaluate("window.filmStudioSeek(0.3)")
                page.locator('#fs-react-toolbar [data-film-action="export-range-out"]').click()
                page.wait_for_function(
                    "() => window.filmStudioStore?.getField('exportRangeEndFrame') === 3",
                    timeout=5000,
                )
                assert range_button.is_enabled()
                page.evaluate("""pid => {
                  const select=document.querySelector('#editor-project');
                  let option=[...select.options].find(item=>item.value===pid);
                  if(!option){option=new Option(pid,pid);select.add(option);}
                  select.value=pid;
                  select.dispatchEvent(new Event('change',{bubbles:true}));
                }""", second_project_id)
                page.wait_for_function(
                    "arg => window.filmStudioStore?.getField('projectId') === arg.projectId && window.filmStudioStore?.getField('revision') === arg.revision",
                    arg={"projectId": second_project_id, "revision": second_revision},
                    timeout=15000,
                )
                assert second_revision
                page.wait_for_function(
                    "() => window.filmStudioStore?.getField('exportRangeStartFrame') === null && window.filmStudioStore?.getField('exportRangeEndFrame') === null",
                    timeout=5000,
                )
                assert page.evaluate("window.filmStudioStore?.getField('exportRangeProjectId')") == ""
                assert page.evaluate("window.filmStudioStore?.getField('exportRangeRevision')") == ""
                range_button = page.locator('#fs-react-toolbar [data-film-action="render-range"]')
                assert range_button.is_disabled()
                assert not page_errors, page_errors
            finally:
                context.close()
                browser.close()
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)

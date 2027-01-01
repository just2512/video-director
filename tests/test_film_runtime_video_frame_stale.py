"""Offline runtime must re-seek when the presented frame is stale.

`currentTime` can already be close to the next target while the last RVFC
presented frame still belongs to the previous timeline frame.  The runtime
must not accept that stale presentation or report a mismatch; it has to seek
and confirm a fresh presented frame.

The static contract assertions below came from #544.  The browser section
drives the real `film-runtime.html` inside Chromium with real ffmpeg-generated
media and covers stale presentation, source-frame snapping, overshoot retry
from pre-roll and paused-seek presentation during an overshoot retry.
"""
from __future__ import annotations

import asyncio
import json
import subprocess
import threading
from http.server import ThreadingHTTPServer
from pathlib import Path

import pytest

SOURCE_FPS = 25
SOURCE_DURATION = 8.0
# 12/25 is an exact source frame timestamp for the generated 25 fps webm.
TARGET_TIME = 0.48
# 5.5/25 is the midpoint between source frames 5 (0.20s) and 6 (0.24s).
SNAP_TARGET_TIME = 5.5 / SOURCE_FPS
SNAP_EXPECTED_TIME = 6 / SOURCE_FPS
FRAME_TOLERANCE = 0.5 / SOURCE_FPS + 0.002


def test_prepare_frame_entry_reseeks_when_presented_media_time_is_stale():
    root = Path(__file__).resolve().parents[1]
    runtime = (root / "webui" / "static" / "js" / "film-runtime.js").read_text(
        encoding="utf-8"
    )
    prepare = runtime[
        runtime.index("async function prepareFrameEntry"):runtime.index(
            "function renderFrame", runtime.index("async function prepareFrameEntry")
        )
    ]
    assert "var presentationTolerance=0.5/Math.max(1,sourceFps)+0.002;" in prepare
    assert "Math.round(desired*sourceFps)" in prepare
    assert "if(Math.abs(snapped-desired)<=0.5/Math.max(1,sourceFps)+0.002)desired=snapped;" in prepare
    assert "await new Promise(function(resolve){setTimeout(resolve,100);});" in prepare
    assert prepare.index("await new Promise(function(resolve){setTimeout(resolve,100);});") > prepare.index("if(!error||!error.filmFrameOvershot)throw error;")
    assert (
        "var lastPresented=Number(entry.lastPresentedMediaTime);" in prepare
    )
    assert (
        "var presentationStale=Number.isFinite(lastPresented)&&"
        "Math.abs(lastPresented-desired)>presentationTolerance;" in prepare
    )
    assert (
        "var needsSeek=Math.abs(finite(el.currentTime,0)-desired)>seekThreshold"
        "||presentationStale;" in prepare
    )
    assert prepare.index("presentationStale") < prepare.index(
        "if(tag==='video'&&needsSeek){"
    )
    assert "if(tag==='video'&&!needsSeek&&!Number.isFinite(entry.lastPresentedMediaTime)){" in prepare

    helper = runtime[
        runtime.index("function waitForPresentedVideoFrame"):runtime.index(
            "function nextFrame()", runtime.index("function waitForPresentedVideoFrame")
        )
    ]
    assert "mediaTime>desired+timeTolerance" in helper
    assert "overshootError.filmFrameOvershot=true;" in helper
    assert "if(!error||!error.filmFrameOvershot)throw error;" in prepare
    assert "for(var retryAttempt=1;retryAttempt<=2&&!presented;retryAttempt++){" in prepare
    assert "frameWait.startPlayback();" in prepare
    assert "if(!retryError||!retryError.filmFrameOvershot||retryAttempt>=2)throw retryError;" in prepare
    assert "maxWaitRate" in helper
    assert "var waitPlaybackRate=Math.min(originalPlaybackRate,waitRateCap);" in helper
    assert (
        "frameWait=waitForPresentedVideoFrame(el,entry,clip,desired,entry.lastPresentedFrames,"
        "entry.lastPresentedMediaTime,frameNumber,t,0.25);" in prepare
    )


def _make_media_project(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    from video_director import film_document as fd
    from video_director import renderer

    storage = tmp_path / "composer"
    storage.mkdir()
    monkeypatch.setenv("VIDEO_DIRECTOR_STORAGE_ROOT", str(storage))
    project_id = "offline-video-frame-regression"
    project = storage / project_id
    (project / "assets").mkdir(parents=True)
    completed = subprocess.run(
        [
            renderer._ffmpeg(), "-y", "-v", "error", "-f", "lavfi",
            "-i", f"testsrc=size=160x90:rate={SOURCE_FPS}:duration={int(SOURCE_DURATION)}",
            "-an", "-c:v", "libvpx", "-deadline", "realtime", "-cpu-used", "8",
            "-b:v", "100k", "-pix_fmt", "yuv420p", "-r", str(SOURCE_FPS),
            str(project / "assets" / "video.webm"),
        ],
        capture_output=True, text=True, timeout=120, check=False,
    )
    assert completed.returncode == 0, completed.stderr
    film_html = (
        "<!doctype html>\n<html><head><meta charset=\"utf-8\">"
        "<meta name=\"viewport\" content=\"width=320,height=180\">\n"
        "<style>html,body{margin:0;width:100%;height:100%;overflow:hidden;background:#000}\n"
        "#clip{position:absolute;left:0;top:0;width:320px;height:180px}</style></head>\n"
        "<body><section id=\"video-track\" data-label=\"video\">\n"
        f"<video id=\"clip\" src=\"assets/video.webm#t=0,{SOURCE_DURATION:g}\" at=\"0\" speed=\"1\"></video>\n"
        "</section></body></html>"
    )
    (project / fd.FILM_NAME).write_text(film_html, encoding="utf-8")
    state = fd.read_project_film(project_id)
    payload = fd.film_payload(project_id, state)
    for track in payload.get("tracks", []):
        for clip in track.get("clips", []):
            if clip.get("tag") == "video":
                clip["source_fps"] = float(SOURCE_FPS)
    return storage, payload, state["rev"]


def _start_runtime_server(storage: Path):
    import importlib

    import webui.server as web_server

    web_server = importlib.reload(web_server)
    web_server.COMPOSER_ROOT = storage
    server = ThreadingHTTPServer(("127.0.0.1", 0), web_server.Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    return server, thread


def _instrumentation_script() -> str:
    return r"""() => {
      const filmTest = {
        callbacks: [], seeks: [], plays: [], pauses: [],
        target: null, tolerance: 0.022,
        forceOvershoot: false, overshootDone: false,
        pauseAfterOvershoot: false, rejectPlayAfterOvershoot: false,
      };
      window.__filmTest = filmTest;
      window.__resetFilmTest = function(target, options) {
        options = options || {};
        filmTest.callbacks = [];
        filmTest.seeks = [];
        filmTest.plays = [];
        filmTest.pauses = [];
        filmTest.target = target;
        filmTest.tolerance = options.tolerance;
        filmTest.forceOvershoot = !!options.forceOvershoot;
        filmTest.overshootDone = false;
        filmTest.pauseAfterOvershoot = false;
        filmTest.rejectPlayAfterOvershoot = !!options.rejectPlayAfterOvershoot;
      };
      const currentTimeDescriptor = Object.getOwnPropertyDescriptor(HTMLMediaElement.prototype, 'currentTime');
      Object.defineProperty(HTMLMediaElement.prototype, 'currentTime', {
        configurable: true,
        get() { return currentTimeDescriptor.get.call(this); },
        set(value) {
          if (this.tagName === 'VIDEO') {
            filmTest.seeks.push({
              value: Number(value),
              atMs: performance.now(),
              paused: !!this.paused,
              afterOvershoot: filmTest.pauseAfterOvershoot,
            });
          }
          return currentTimeDescriptor.set.call(this, value);
        },
      });
      const originalPlay = HTMLMediaElement.prototype.play;
      HTMLMediaElement.prototype.play = function() {
        if (this.tagName === 'VIDEO') {
          const record = {
            atMs: performance.now(),
            currentTime: Number(this.currentTime),
            paused: !!this.paused,
            afterOvershoot: filmTest.pauseAfterOvershoot,
          };
          filmTest.plays.push(record);
          if (filmTest.rejectPlayAfterOvershoot && filmTest.pauseAfterOvershoot) {
            record.rejected = true;
            return Promise.reject(new Error('paused seek must present the retry target without another play()'));
          }
        }
        return originalPlay.call(this);
      };
      const originalPause = HTMLMediaElement.prototype.pause;
      HTMLMediaElement.prototype.pause = function() {
        if (this.tagName === 'VIDEO') {
          filmTest.pauses.push({
            atMs: performance.now(),
            currentTime: Number(this.currentTime),
            afterOvershoot: filmTest.overshootDone,
          });
          if (filmTest.forceOvershoot && filmTest.overshootDone) {
            filmTest.pauseAfterOvershoot = true;
          }
        }
        return originalPause.call(this);
      };
      const originalRvfc = HTMLVideoElement.prototype.requestVideoFrameCallback;
      if (typeof originalRvfc === 'function') {
        HTMLVideoElement.prototype.requestVideoFrameCallback = function(callback) {
          return originalRvfc.call(this, (now, metadata) => {
            let delivered = metadata;
            const record = {
              atMs: performance.now(),
              mediaTime: metadata ? Number(metadata.mediaTime) : null,
              presentedFrames: metadata ? Number(metadata.presentedFrames) : null,
              paused: !!this.paused,
              currentTime: Number(this.currentTime),
              synthetic: false,
              afterOvershoot: filmTest.pauseAfterOvershoot,
            };
            // Simulate a heavy decoder that keeps presenting frames past the
            // requested source time until the runtime reacts to the overshoot
            // by pausing and re-seeking.
            if (filmTest.forceOvershoot && filmTest.target !== null && !filmTest.pauseAfterOvershoot) {
              filmTest.overshootDone = true;
              const presentedFrames = Number(metadata && metadata.presentedFrames);
              delivered = Object.assign({}, metadata || {}, {
                mediaTime: Number(filmTest.target) + 0.35,
                presentedFrames: Number.isFinite(presentedFrames) ? presentedFrames + 1 : 1,
              });
              record.mediaTime = delivered.mediaTime;
              record.presentedFrames = delivered.presentedFrames;
              record.synthetic = true;
              record.afterOvershoot = true;
            }
            filmTest.callbacks.push(record);
            return callback.call(this, now, delivered);
          });
        };
      }
    }"""


async def _open_runtime(page, server_port: int, payload: dict, revision: str) -> None:
    await page.goto(
        f"http://127.0.0.1:{server_port}/static/film-runtime.html",
        wait_until="load",
    )
    await page.evaluate(_instrumentation_script())
    await page.evaluate("""() => {
      window.__filmRuntimeMessages = [];
      window.addEventListener('message', event => {
        if (event.origin === window.location.origin) window.__filmRuntimeMessages.push(event.data);
      });
    }""")
    await page.evaluate(
        "(args) => window.postMessage({type:'film-runtime:load',data:args.data,rev:args.rev},"
        "window.location.origin)",
        {"data": payload, "rev": revision},
    )
    await page.wait_for_function(
        "(rev) => window.__filmRuntimeMessages.some(m => m.type==='film-runtime:loaded' && m.rev===rev)",
        arg=revision, timeout=15000,
    )


async def _render_frame(page, time: float, frame: int) -> dict:
    await page.evaluate(
        "(args) => window.postMessage({type:'film-runtime:render-frame',time:args.time,frame:args.frame},"
        "window.location.origin)",
        {"time": time, "frame": frame},
    )
    await page.wait_for_function(
        "(frame) => window.__filmRuntimeMessages.some(m => m.type==='film-runtime:frame-ready'"
        " && m.frame===frame)",
        arg=frame, timeout=25000,
    )
    messages = await page.evaluate(
        "(frame) => window.__filmRuntimeMessages.filter(m => m.type==='film-runtime:frame-ready'"
        " && m.frame===frame)",
        frame,
    )
    return messages[-1]


async def _reset_film_test(page, target: float, **options) -> None:
    await page.evaluate(
        "(options) => window.__resetFilmTest(options.target, options)",
        {"target": target, "tolerance": FRAME_TOLERANCE, **options},
    )


async def _records(page) -> dict:
    return await page.evaluate("() => window.__filmTest")


def _emit_evidence(name: str, evidence: dict) -> None:
    print(
        "RUNTIME_VIDEO_FRAME_EVIDENCE="
        + json.dumps({"case": name, **evidence}, ensure_ascii=False, sort_keys=True),
        flush=True,
    )


def _run_browser_scenario(tmp_path, monkeypatch, scenario):
    pytest.importorskip("playwright.async_api")
    from playwright.async_api import async_playwright

    storage, payload, revision = _make_media_project(tmp_path, monkeypatch)
    server, thread = _start_runtime_server(storage)

    async def runner():
        async with async_playwright() as playwright:
            browser = await playwright.chromium.launch(headless=True, args=["--no-sandbox"])
            page = await browser.new_page(viewport={"width": 400, "height": 300})
            try:
                await _open_runtime(page, server.server_port, payload, revision)
                return await scenario(page)
            finally:
                await browser.close()

    try:
        return asyncio.run(runner())
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


def _matching_callbacks(records: dict, target: float, tolerance: float) -> list[dict]:
    return [
        callback
        for callback in records["callbacks"]
        if not callback["synthetic"]
        and callback["mediaTime"] is not None
        and abs(callback["mediaTime"] - target) <= tolerance
    ]


def test_browser_stale_presented_media_time_forces_fresh_reseek(tmp_path, monkeypatch):
    async def scenario(page):
        baseline = await _render_frame(page, 0.0, 1)
        assert not baseline.get("error"), baseline
        await _reset_film_test(page, TARGET_TIME)
        direct = await page.evaluate(
            """(t) => new Promise(resolve => {
              const video = document.querySelector('video[data-clip-id="clip"]');
              const started = performance.now();
              let done = false;
              const finish = (seeked) => {
                if (done) return;
                done = true;
                resolve({
                  seeked,
                  currentTime: Number(video.currentTime),
                  paused: !!video.paused,
                  elapsedMs: performance.now() - started,
                });
              };
              video.addEventListener('seeked', () => finish(true), {once: true});
              setTimeout(() => finish(false), 5000);
              video.currentTime = t;
            })""",
            TARGET_TIME + 0.005,
        )
        assert direct["seeked"] is True
        assert abs(direct["currentTime"] - (TARGET_TIME + 0.005)) <= 0.002
        message = await _render_frame(page, TARGET_TIME, 2)
        records = await _records(page)
        return message, direct, records

    message, direct, records = _run_browser_scenario(tmp_path, monkeypatch, scenario)
    assert not message.get("error"), message
    matched = _matching_callbacks(records, TARGET_TIME, FRAME_TOLERANCE)
    assert matched, records
    fresh_seeks = [
        seek for seek in records["seeks"]
        if abs(seek["value"] - TARGET_TIME) <= 1e-6
    ]
    assert fresh_seeks, records
    presented = matched[-1]["mediaTime"]
    _emit_evidence("stale_presentation", {
        "targetMediaTime": TARGET_TIME,
        "staleCurrentTime": direct["currentTime"],
        "actualPresentedMediaTime": presented,
        "sourceFps": SOURCE_FPS,
        "tolerance": FRAME_TOLERANCE,
        "runtimeSeekValues": [seek["value"] for seek in records["seeks"]],
        "presentedFrames": matched[-1]["presentedFrames"],
    })


def test_browser_source_frame_snapping_selects_single_grid_frame(tmp_path, monkeypatch):
    async def scenario(page):
        baseline = await _render_frame(page, 0.0, 1)
        assert not baseline.get("error"), baseline
        await _reset_film_test(page, SNAP_TARGET_TIME)
        message = await _render_frame(page, SNAP_TARGET_TIME, 2)
        records = await _records(page)
        return message, records

    message, records = _run_browser_scenario(tmp_path, monkeypatch, scenario)
    assert not message.get("error"), message
    snapped_seeks = [
        seek for seek in records["seeks"]
        if abs(seek["value"] - SNAP_EXPECTED_TIME) <= 1e-6
    ]
    assert snapped_seeks, {
        "target": SNAP_TARGET_TIME,
        "expected": SNAP_EXPECTED_TIME,
        "seeks": records["seeks"],
    }
    matched = _matching_callbacks(records, SNAP_EXPECTED_TIME, 0.004)
    assert matched, {
        "target": SNAP_TARGET_TIME,
        "expected": SNAP_EXPECTED_TIME,
        "callbacks": records["callbacks"],
    }
    presented = matched[-1]["mediaTime"]
    _emit_evidence("source_frame_snap", {
        "requestedMediaTime": SNAP_TARGET_TIME,
        "snappedTargetMediaTime": SNAP_EXPECTED_TIME,
        "actualPresentedMediaTime": presented,
        "sourceFps": SOURCE_FPS,
        "runtimeSeekValues": [seek["value"] for seek in records["seeks"]],
        "presentedFrames": matched[-1]["presentedFrames"],
    })


def test_browser_overshoot_retries_from_preroll_and_confirms_target(tmp_path, monkeypatch):
    async def scenario(page):
        baseline = await _render_frame(page, 0.0, 1)
        assert not baseline.get("error"), baseline
        await _reset_film_test(page, 1.0, forceOvershoot=True)
        message = await _render_frame(page, 1.0, 2)
        records = await _records(page)
        return message, records

    message, records = _run_browser_scenario(tmp_path, monkeypatch, scenario)
    assert not message.get("error"), message
    synthetic = [callback for callback in records["callbacks"] if callback["synthetic"]]
    assert synthetic, records
    assert synthetic[0]["mediaTime"] > 1.0 + FRAME_TOLERANCE, synthetic
    retry_seeks = [
        seek for seek in records["seeks"]
        if seek["afterOvershoot"] and abs(seek["value"] - 1.0) <= 1e-6
    ]
    assert retry_seeks, records["seeks"]
    matched = _matching_callbacks(records, 1.0, FRAME_TOLERANCE)
    assert matched, records
    presented = matched[-1]["mediaTime"]
    _emit_evidence("overshoot_retry", {
        "targetMediaTime": 1.0,
        "overshootPresentedMediaTime": synthetic[0]["mediaTime"],
        "actualPresentedMediaTime": presented,
        "sourceFps": SOURCE_FPS,
        "tolerance": FRAME_TOLERANCE,
        "retrySeekValues": [seek["value"] for seek in retry_seeks],
        "playCalls": records["plays"],
        "presentedFrames": matched[-1]["presentedFrames"],
        "pausedAtConfirmation": matched[-1]["paused"],
    })


def test_browser_overshoot_retry_confirms_while_paused_without_extra_play(tmp_path, monkeypatch):
    async def scenario(page):
        baseline = await _render_frame(page, 0.0, 1)
        assert not baseline.get("error"), baseline
        await _reset_film_test(
            page, 1.0, forceOvershoot=True, rejectPlayAfterOvershoot=True
        )
        message = await _render_frame(page, 1.0, 2)
        records = await _records(page)
        return message, records

    message, records = _run_browser_scenario(tmp_path, monkeypatch, scenario)
    assert not message.get("error"), message
    synthetic = [callback for callback in records["callbacks"] if callback["synthetic"]]
    assert synthetic, records
    matched = _matching_callbacks(records, 1.0, FRAME_TOLERANCE)
    assert matched, records
    paused_matches = [
        callback for callback in matched
        if callback["paused"] and callback["afterOvershoot"]
    ]
    assert paused_matches, matched
    retry_plays = [play for play in records["plays"] if play["afterOvershoot"]]
    assert retry_plays == [], retry_plays
    retry_seeks = [
        seek for seek in records["seeks"]
        if seek["afterOvershoot"] and abs(seek["value"] - 1.0) <= 1e-6
    ]
    assert retry_seeks, records["seeks"]
    presented = paused_matches[-1]["mediaTime"]
    _emit_evidence("paused_seek_retry", {
        "targetMediaTime": 1.0,
        "overshootPresentedMediaTime": synthetic[0]["mediaTime"],
        "actualPresentedMediaTime": presented,
        "sourceFps": SOURCE_FPS,
        "tolerance": FRAME_TOLERANCE,
        "retrySeekValues": [seek["value"] for seek in retry_seeks],
        "pausedAtConfirmation": True,
        "playCalls": records["plays"],
        "presentedFrames": paused_matches[-1]["presentedFrames"],
    })

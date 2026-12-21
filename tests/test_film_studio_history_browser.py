"""Real Chromium acceptance for the React Studio Project History and A/B compare panel."""
from __future__ import annotations

import asyncio
import base64
import hashlib
import importlib
import io
import json
import threading
from contextlib import asynccontextmanager
from http.server import ThreadingHTTPServer
from pathlib import Path
from urllib.parse import quote

import pytest
from PIL import Image
from playwright.async_api import async_playwright

from video_director import film_document as fd
from video_director import history_read_service as read_service
from video_director import project_version_store as store_module

PROJECT_ID = "history-ui"
A_COLOR = (220, 30, 30)
B_COLOR = (30, 200, 40)
LIVE_COLOR = (30, 40, 220)
PNG_PREFIX = "data:image/png;base64,"
STYLE = "left:0px;top:0px;width:160px;height:90px"


def _film(scene_src: str = "scenes/a.html", label: str = "scene") -> str:
    return (
        '<!doctype html><html><head><meta charset="utf-8">'
        '<meta name="viewport" content="width=160,height=90">'
        '<style>html,body{margin:0;width:100%;height:100%;overflow:hidden}</style>'
        f'</head><body><section id="scene" data-label="{label}">'
        f'<iframe id="scene-frame" src="{scene_src}#t=0,2" at="0" '
        f'style="{STYLE}"></iframe></section></body></html>'
    )


def _scene(color: tuple[int, int, int]) -> str:
    r, g, b = color
    css = f"rgb({r},{g},{b})"
    return (
        '<!doctype html><html><head><meta charset="utf-8">'
        f'<style>html,body{{margin:0;width:100%;height:100%;background:{css};overflow:hidden}}'
        f'#background{{position:fixed;inset:0;background:{css}}}</style></head>'
        '<body><div id="background"></div><script>'
        'window.film={duration:2,ready:Promise.resolve(),frame:function(t){'
        f'document.getElementById("background").style.backgroundColor="{css}";'
        '}};</script></body></html>'
    )


def _sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _write(root: Path, rel: str, data: bytes) -> Path:
    path = root / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)
    return path


def _make_project(storage: Path) -> Path:
    root = storage / PROJECT_ID
    root.mkdir(parents=True, exist_ok=True)
    _write(root, "film.html", _film().encode("utf-8"))
    _write(root, "scenes/a.html", _scene(A_COLOR).encode("utf-8"))
    _write(root, "img/p.png", b"")
    fd.parse_film((root / "film.html").read_text(encoding="utf-8"))
    return root


def _save(label: str) -> dict:
    return store_module.ProjectVersionStore(PROJECT_ID).save(label=label)


def _history_fingerprint(root: Path) -> dict[str, tuple]:
    history = root / ".video-director" / "history"
    state: dict[str, tuple] = {}
    if not history.exists():
        return state
    for path in sorted(history.rglob("*")):
        rel = path.relative_to(history).as_posix()
        if path.is_symlink():
            state[rel] = ("link", str(path.readlink()))
        elif path.is_dir():
            state[rel] = ("dir",)
        elif path.is_file():
            data = path.read_bytes()
            state[rel] = ("file", len(data), _sha(data))
        else:
            state[rel] = ("other",)
    return state


def _center_pixel(png_bytes: bytes) -> tuple[int, int, int]:
    with Image.open(io.BytesIO(png_bytes)) as image:
        rgb = image.convert("RGB")
        return rgb.getpixel((rgb.width // 2, rgb.height // 2))


def _assert_color(actual: tuple[int, int, int], expected: tuple[int, int, int],
                  tolerance: int = 24) -> None:
    assert all(abs(int(a) - int(e)) <= tolerance
               for a, e in zip(actual, expected)), (actual, expected)


def _decode_png_data_url(value: str) -> bytes:
    assert value.startswith(PNG_PREFIX), value[:80]
    raw = base64.b64decode(value[len(PNG_PREFIX):], validate=True)
    assert raw.startswith(b"\x89PNG\r\n\x1a\n")
    return raw


class _DrainingThreadingHTTPServer(ThreadingHTTPServer):
    """ThreadingHTTPServer that waits for its request-handler threads on close."""

    daemon_threads = False
    block_on_close = True


def _server_threads() -> set[int]:
    return {item.ident for item in threading.enumerate() if item.is_alive()}


def _drain_server(server, thread, baseline: set[int]) -> None:
    server.shutdown()
    server.server_close()
    thread.join(timeout=5)
    assert not thread.is_alive(), "serve_forever thread is still running after close"
    leftover = sorted(
        item.name for item in threading.enumerate()
        if item.is_alive() and item.ident not in baseline
    )
    assert leftover == [], f"server threads outlived server_close: {leftover}"


async def _open_studio(page, port: int, project_id: str) -> None:
    response = await page.goto(f"http://127.0.0.1:{port}/", wait_until="domcontentloaded")
    assert response and response.status == 200
    await page.locator("#tab-editor").click()
    await page.locator("#pane-editor").wait_for(state="visible")
    await page.wait_for_function(
        "() => { const select=document.querySelector('#editor-project'); return !!select && select.options.length > 0; }"
    )
    await page.evaluate("""(pid) => {
      const select=document.querySelector('#editor-project');
      let option=[...select.options].find(item=>item.value===pid);
      if(!option){option=new Option(pid,pid);select.add(option);}
      select.value=pid;
    }""", project_id)
    await page.evaluate("window.filmStudioToggle()")
    await page.locator("#film-studio-panel.fs-studio-expanded").wait_for(state="visible")


def test_studio_history_panel_renders_real_historical_ab_compare(tmp_path, monkeypatch):
    storage = tmp_path / "composer"
    storage.mkdir(parents=True, exist_ok=True)
    run_temp = tmp_path / "run-temp"
    run_temp.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("VIDEO_DIRECTOR_STORAGE_ROOT", str(storage))
    monkeypatch.setenv("VIDEO_DIRECTOR_RUN_TEMP", str(run_temp))

    root = _make_project(storage)
    version_a = _save("v1")["version_id"]
    _write(root, "scenes/a.html", _scene(B_COLOR).encode("utf-8"))
    version_b = _save("v2")["version_id"]

    # Live workspace is changed to a third picture without saving a history version.
    _write(root, "scenes/live.html", _scene(LIVE_COLOR).encode("utf-8"))
    _write(root, "film.html", _film("scenes/live.html", label="live").encode("utf-8"))
    fd.parse_film((root / "film.html").read_text(encoding="utf-8"))
    live_revision = fd.read_project_film(PROJECT_ID)["rev"]
    manifest_a = read_service.read_manifest(PROJECT_ID, version_a)
    manifest_b = read_service.read_manifest(PROJECT_ID, version_b)
    revision_a = manifest_a["film_revision"]
    revision_b = manifest_b["film_revision"]
    assert live_revision not in {revision_a, revision_b}
    assert version_a != version_b

    film_before = (root / "film.html").read_bytes()
    history_before = _history_fingerprint(root)

    import webui.server as web_server
    web_server = importlib.reload(web_server)
    web_server.COMPOSER_ROOT = storage
    web_server.STORAGE = storage.parent
    server = _DrainingThreadingHTTPServer(("127.0.0.1", 0), web_server.Handler)
    baseline = _server_threads()
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()

    async def scenario() -> None:
        page_errors: list[str] = []
        requests: list[dict] = []
        async with async_playwright() as playwright:
            browser = await playwright.chromium.launch(headless=True, args=["--no-sandbox"])
            context = await browser.new_context(viewport={"width": 1440, "height": 1000})
            page = await context.new_page()
            page.on("pageerror", lambda error: page_errors.append(str(error)))
            page.on("request", lambda request: requests.append({
                "method": request.method,
                "url": request.url,
            }))
            try:
                # 1. Opening the Studio project must really call the versions GET API.
                async with page.expect_response(
                    lambda response: "/api/editor/film/history/versions" in response.url
                    and response.request.method == "GET",
                    timeout=30000,
                ) as versions_info:
                    await _open_studio(page, server.server_port, PROJECT_ID)
                versions_response = await versions_info.value
                assert versions_response.status == 200
                versions_json = await versions_response.json()
                assert versions_json["ok"] is True
                assert versions_json["project_id"] == PROJECT_ID
                assert versions_json["status"] == "READY"
                version_rows = {row["version_id"]: row for row in versions_json["versions"]}
                assert {version_a, version_b} <= set(version_rows)
                assert version_rows[version_a]["label"] == "v1"
                assert version_rows[version_b]["label"] == "v2"

                await page.locator('#fs-react-history-panel #fs-history-studio-panel').wait_for(
                    state="visible", timeout=20000)
                await page.wait_for_function(
                    """() => document.querySelector('[data-testid="history-version-status"]')
                      ?.getAttribute('data-history-status') === 'READY'""",
                    timeout=20000,
                )

                # Single React root / portal arrangement (no second root, no duplicate panels).
                shell = await page.evaluate("""() => ({
                  reactRoots: document.querySelectorAll('#fs-react-root').length,
                  panelSlot: document.querySelectorAll('#fs-react-history-panel').length,
                  panelSlotInsideSideInspector: !!document.querySelector(
                    '#fs-side-inspector #fs-react-history-panel #fs-history-studio-panel'),
                  versionLists: document.querySelectorAll('[data-testid="history-version-list"]').length,
                  compareViews: document.querySelectorAll('[data-testid="history-ab-compare-view"]').length,
                  storeProjectId: document.querySelector('#fs-react-film-store-state')
                    ?.getAttribute('data-film-project-id') || null,
                  storeRevision: document.querySelector('#fs-react-film-store-state')
                    ?.getAttribute('data-film-revision') || null,
                })""")
                assert shell["reactRoots"] == 1, shell
                assert shell["panelSlot"] == 1, shell
                assert shell["panelSlotInsideSideInspector"] is True, shell
                assert shell["versionLists"] == 1 and shell["compareViews"] == 1, shell
                assert shell["storeProjectId"] == PROJECT_ID, shell
                assert shell["storeRevision"] == live_revision, shell

                # 2. Selecting version A in the list updates the compare A selector.
                await page.select_option('[data-testid="history-ab-version-a"]', value="")
                select_a = page.locator(f'[data-testid="history-version-select-{version_a}"]')
                await select_a.scroll_into_view_if_needed()
                await select_a.click()
                await page.wait_for_function(
                    """(vid) => {
                      const button=document.querySelector(`[data-testid="history-version-select-${vid}"]`);
                      const item=document.querySelector(`[data-testid="history-version-item-${vid}"]`);
                      const select=document.querySelector('[data-testid="history-ab-version-a"]');
                      return button?.getAttribute('data-selected') === 'true'
                        && item?.getAttribute('data-selected') === 'true'
                        && select?.value === vid;
                    }""",
                    arg=version_a,
                    timeout=10000,
                )

                # 3. Selecting B, entering compare time and submitting calls the real compare API.
                await page.select_option('[data-testid="history-ab-version-b"]', value=version_b)
                await page.fill('[data-testid="history-ab-time"]', "0.5")
                async with page.expect_response(
                    lambda response: "/api/editor/film/history/compare" in response.url
                    and response.request.method == "POST",
                    timeout=120000,
                ) as compare_info:
                    await page.locator('[data-testid="history-ab-submit"]').click()
                compare_response = await compare_info.value
                assert compare_response.status == 200
                compare_json = await compare_response.json()
                assert compare_json["ok"] is True
                assert compare_json["project_id"] == PROJECT_ID
                assert compare_json["status"] == "COMPARABLE"
                assert compare_json["comparable"] is True
                assert compare_json["time_seconds"] == 0.5
                images = compare_json["images"]
                assert images["schema"] == "video-director-history-ab-images/1"
                assert images["status"] == "READY"
                base_side, target_side = images["base"], images["target"]
                assert base_side["version_id"] == version_a
                assert target_side["version_id"] == version_b
                assert base_side["status"] == "READY" and target_side["status"] == "READY"
                assert base_side["source"] == "history" and target_side["source"] == "history"
                assert base_side["revision"] == revision_a
                assert target_side["revision"] == revision_b
                assert base_side["revision"] != live_revision
                assert target_side["revision"] != live_revision

                await page.wait_for_function(
                    """() => document.querySelector('[data-testid="history-ab-compare-view"]')
                      ?.getAttribute('data-history-ab-status') === 'result'""",
                    timeout=30000,
                )

                # 4. DOM shows the real historical PNGs and provenance from the API.
                dom = await page.evaluate("""() => {
                  const node = (id) => document.querySelector(`[data-testid="${id}"]`);
                  const provenance = (id) => {
                    const el = node(id);
                    return {
                      text: el ? (el.innerText || '') : '',
                      titles: el ? Array.from(el.querySelectorAll('[title]'))
                        .map(item => item.getAttribute('title') || '') : [],
                    };
                  };
                  return {
                    status: node('history-ab-compare-view')?.getAttribute('data-history-ab-status'),
                    baseSrc: node('history-ab-base-image')?.getAttribute('src') || null,
                    targetSrc: node('history-ab-target-image')?.getAttribute('src') || null,
                    baseProvenance: provenance('history-ab-base-provenance'),
                    targetProvenance: provenance('history-ab-target-provenance'),
                    statusText: node('history-ab-status')?.innerText || '',
                    versionA: node('history-ab-version-a')?.value || null,
                    versionB: node('history-ab-version-b')?.value || null,
                    timeValue: node('history-ab-time')?.value || null,
                  };
                }""")
                assert dom["status"] == "result"
                assert dom["versionA"] == version_a and dom["versionB"] == version_b
                assert dom["timeValue"] == "0.5"
                assert "COMPARABLE" in dom["statusText"] and "READY" in dom["statusText"]
                assert "time=0.5s" in dom["statusText"]
                assert dom["baseSrc"] == base_side["image"]["data_url"]
                assert dom["targetSrc"] == target_side["image"]["data_url"]
                for side, key in ((base_side, "base"), (target_side, "target")):
                    raw = _decode_png_data_url(side["image"]["data_url"])
                    assert side["image"]["mime_type"] == "image/png"
                    assert len(raw) == side["image"]["byte_length"]
                    assert _sha(raw) == side["image"]["sha256"]
                dom_base_png = _decode_png_data_url(dom["baseSrc"])
                dom_target_png = _decode_png_data_url(dom["targetSrc"])
                assert dom_base_png == _decode_png_data_url(base_side["image"]["data_url"])
                assert dom_target_png == _decode_png_data_url(target_side["image"]["data_url"])
                pixel_a = _center_pixel(dom_base_png)
                pixel_b = _center_pixel(dom_target_png)
                _assert_color(pixel_a, A_COLOR)
                _assert_color(pixel_b, B_COLOR)
                assert pixel_a != pixel_b
                _assert_color(pixel_a, A_COLOR)
                assert max(abs(a - e) for a, e in zip(pixel_a, LIVE_COLOR)) > 80
                assert max(abs(b - e) for b, e in zip(pixel_b, LIVE_COLOR)) > 80
                assert base_side["image"]["sha256"] != target_side["image"]["sha256"]

                base_provenance = dom["baseProvenance"]
                target_provenance = dom["targetProvenance"]
                for side_key, version_id, revision, provenance in (
                    ("base", version_a, revision_a, base_provenance),
                    ("target", version_b, revision_b, target_provenance),
                ):
                    sha = (base_side if side_key == "base" else target_side)["image"]["sha256"]
                    text = provenance["text"]
                    titles = set(provenance["titles"])
                    assert version_id in text and version_id in titles, provenance
                    assert revision[:12] in text and revision in titles, provenance
                    assert "source:" in text and "history" in text, provenance
                    assert sha[:12] in text and sha in titles, provenance
                    assert "status:" in text and "READY" in text, provenance

                # 5. Live workspace is the third picture; historical A/B still match A/B, not live.
                assert shell["storeRevision"] == live_revision
                _assert_color(pixel_a, A_COLOR)
                _assert_color(pixel_b, B_COLOR)
                assert max(abs(a - e) for a, e in zip(pixel_a, LIVE_COLOR)) > 80
                assert max(abs(b - e) for b, e in zip(pixel_b, LIVE_COLOR)) > 80

                # 6. Browser computed style is a real two-column grid, not just a class name.
                layout = await page.evaluate("""() => {
                  const base = document.querySelector('[data-testid="history-ab-base-panel"]');
                  const target = document.querySelector('[data-testid="history-ab-target-panel"]');
                  if (!base || !target) return null;
                  const grid = base.parentElement;
                  const style = getComputedStyle(grid);
                  const baseRect = base.getBoundingClientRect();
                  const targetRect = target.getBoundingClientRect();
                  const gridRect = grid.getBoundingClientRect();
                  const image = document.querySelector('[data-testid="history-ab-base-image"]');
                  return {
                    gridClass: grid.className,
                    display: style.display,
                    gridTemplateColumns: style.gridTemplateColumns,
                    columnGap: parseFloat(style.columnGap) || 0,
                    gridWidth: gridRect.width,
                    base: {left: baseRect.left, top: baseRect.top, width: baseRect.width},
                    target: {left: targetRect.left, top: targetRect.top, width: targetRect.width},
                    image: image ? {width: image.getBoundingClientRect().width,
                                    naturalWidth: image.naturalWidth} : null,
                  };
                }""")
                assert layout is not None
                assert layout["display"] == "grid", layout
                columns = layout["gridTemplateColumns"].split()
                assert len(columns) == 2, layout
                assert all(float(value.replace("px", "")) > 0 for value in columns), layout
                assert layout["target"]["left"] > layout["base"]["left"], layout
                assert abs(layout["target"]["top"] - layout["base"]["top"]) <= 4, layout
                assert layout["base"]["width"] > 0 and layout["target"]["width"] > 0, layout
                expected_width = (layout["base"]["width"] + layout["target"]["width"]
                                  + layout["columnGap"])
                assert abs(expected_width - layout["gridWidth"]) <= 4, layout
                assert layout["image"] and layout["image"]["width"] > 0, layout
                assert layout["image"]["naturalWidth"] > 0, layout

                # 8. Compare is read-only for film.html, FilmDocument revision and History data.
                assert (root / "film.html").read_bytes() == film_before
                assert fd.read_project_film(PROJECT_ID)["rev"] == live_revision
                assert _history_fingerprint(root) == history_before

                # 9. No history write or film edit/command path was used by the panel.
                film_posts = [
                    item["url"] for item in requests
                    if item["method"] == "POST" and "/api/editor/film/" in item["url"]
                ]
                compare_posts = [url for url in film_posts if url.endswith("/history/compare")]
                allowed_posts = [url for url in film_posts
                                 if url.endswith("/history/compare") or url.endswith("/look")]
                assert len(compare_posts) == 1, film_posts
                assert len(allowed_posts) == len(film_posts), film_posts
                for forbidden in ("/api/editor/film/edit", "/api/editor/film/command",
                                  "/api/editor/film/apply-proposal", "/api/editor/film/initialize",
                                  "/api/editor/film/insert-asset", "/api/editor/film/undo",
                                  "/api/editor/film/redo", "/api/editor/film/render"):
                    assert not any(forbidden in item["url"] for item in requests), (forbidden, requests)

                # 7. Zero page errors for the whole flow.
                assert page_errors == [], page_errors
            finally:
                await context.close()
                await browser.close()

    try:
        asyncio.run(scenario())
    finally:
        _drain_server(server, thread, baseline)

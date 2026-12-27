"""Real Chromium acceptance for B6 phase 2 built-in Workbench Host."""
from __future__ import annotations

import asyncio
import importlib
import io
import json
import threading
from http.server import ThreadingHTTPServer
from pathlib import Path

from PIL import Image
from playwright.async_api import async_playwright

from video_director import film_document as fd

FILM = '''<!doctype html>
<html><head><meta charset="utf-8"><meta name="viewport" content="width=320,height=180"></head>
<body><section id="image-track" data-label="image">
<img id="i1" src="img/p.png#t=0,4" at="0"
 style="left:0px;top:0px;width:320px;height:180px;object-fit:contain">
</section></body></html>'''

PLUGIN_STATE_REL = ".video-director/plugin-state/state.json"
REVIEW_STATE_REL = ".video-director/reviews/review-state.json"
REVIEW_STATE_BYTES = json.dumps({
    "schema": "video-director-review-state/1", "items": [],
}, ensure_ascii=False).encode("utf-8")


def _plugin_state_bytes(disabled: list[str]) -> bytes:
    return json.dumps({
        "schema": "video-director-plugin-state/1",
        "disabled": disabled,
    }, ensure_ascii=False).encode("utf-8")


def _make_project(storage: Path, project_id: str, *, disabled: list[str] | None = None) -> Path:
    root = storage / project_id
    (root / "img").mkdir(parents=True, exist_ok=True)
    buffer = io.BytesIO()
    Image.new("RGB", (16, 9), (40, 80, 120)).save(buffer, format="PNG")
    (root / "img" / "p.png").write_bytes(buffer.getvalue())
    (root / "film.html").write_text(FILM, encoding="utf-8")
    review_path = root / REVIEW_STATE_REL
    review_path.parent.mkdir(parents=True, exist_ok=True)
    review_path.write_bytes(REVIEW_STATE_BYTES)
    if disabled is not None:
        state_path = root / PLUGIN_STATE_REL
        state_path.parent.mkdir(parents=True, exist_ok=True)
        state_path.write_bytes(_plugin_state_bytes(disabled))
    return root


def _start_server(storage: Path):
    import webui.server as web_server
    web_server = importlib.reload(web_server)
    web_server.COMPOSER_ROOT = storage
    web_server.STORAGE = storage.parent
    server = ThreadingHTTPServer(("127.0.0.1", 0), web_server.Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    return server, thread


def _stop_server(server, thread) -> None:
    server.shutdown()
    server.server_close()
    thread.join(timeout=5)


async def _select_project(page, project_id: str) -> None:
    await page.evaluate("""(pid) => {
      const select=document.querySelector('#editor-project');
      let option=[...select.options].find(item=>item.value===pid);
      if(!option){option=new Option(pid,pid);select.add(option);}
      select.value=pid;
    }""", project_id)


async def _open_studio(page, port: int, project_id: str, *, wait_host: bool = True) -> None:
    response = await page.goto(f"http://127.0.0.1:{port}/", wait_until="domcontentloaded")
    assert response and response.status == 200
    await page.locator("#tab-editor").click()
    await page.locator("#pane-editor").wait_for(state="visible")
    await page.wait_for_function(
        "() => { const select=document.querySelector('#editor-project'); return !!select && select.options.length > 0; }"
    )
    await _select_project(page, project_id)
    await page.evaluate("window.filmStudioToggle()")
    await page.locator("#film-studio-panel.fs-studio-expanded").wait_for(state="visible")
    await page.locator('#fs-timeline .fs-clip[data-clip="i1"]').wait_for(state="visible", timeout=20000)
    if wait_host:
        await _wait_host_ready(page, project_id)


async def _wait_host_ready(page, project_id: str) -> None:
    await page.wait_for_function(
        """(pid) => {
          const host=document.querySelector('#fs-react-workbench-host [data-workbench-host="true"]');
          return !!host && host.getAttribute('data-workbench-status') === 'ready'
            && host.getAttribute('data-workbench-project-id') === pid;
        }""",
        arg=project_id,
        timeout=20000,
    )


async def _rows(page) -> dict[str, dict]:
    return await page.evaluate("""() => {
      const result={};
      for (const row of document.querySelectorAll('#fs-workbench-host [data-workbench-id]')) {
        result[row.getAttribute('data-workbench-id')] = {
          state: row.getAttribute('data-workbench-state'),
          apiState: row.getAttribute('data-workbench-api-state'),
          entrypoint: row.getAttribute('data-workbench-entrypoint'),
          hasToggle: !!row.querySelector('[data-workbench-toggle]'),
          togglePressed: row.querySelector('[data-workbench-toggle]')?.getAttribute('aria-pressed') || null,
          isCore: !!row.querySelector('[data-workbench-core]'),
          warning: row.querySelector('[data-workbench-unsupported]')?.textContent || '',
        };
      }
      return result;
    }""")


async def _panel_attr(page, name: str) -> str | None:
    return await page.evaluate(
        "(name) => document.querySelector('#film-studio-panel').getAttribute(name)", name)


def test_workbench_host_lists_builtins_and_gates_color_and_screening(tmp_path, monkeypatch):
    storage = tmp_path / "composer"
    storage.mkdir()
    monkeypatch.setenv("VIDEO_DIRECTOR_STORAGE_ROOT", str(storage))
    run_temp = tmp_path / "run-temp"
    run_temp.mkdir()
    monkeypatch.setenv("VIDEO_DIRECTOR_RUN_TEMP", str(run_temp))
    project_id = "wb-host"
    root = _make_project(storage, project_id)
    film_before = (root / "film.html").read_bytes()
    revision_before = fd.read_project_film(project_id)["rev"]
    review_before = (root / REVIEW_STATE_REL).read_bytes()
    server, thread = _start_server(storage)

    async def scenario() -> None:
        async with async_playwright() as playwright:
            browser = await playwright.chromium.launch(headless=True, args=["--no-sandbox"])
            page = await browser.new_page(viewport={"width": 1440, "height": 1000})
            errors: list[str] = []
            page.on("pageerror", lambda error: errors.append(str(error)))
            try:
                await _open_studio(page, server.server_port, project_id)
                assert await page.locator('[data-workbench-host="true"]').is_visible()
                rows = await _rows(page)
                assert list(rows) == [
                    "video-director.edit", "video-director.screening",
                    "video-director.color", "video-director.history",
                ], rows
                assert all(row["state"] == "enabled" for row in rows.values()), rows
                assert rows["video-director.edit"]["isCore"] is True
                assert rows["video-director.edit"]["hasToggle"] is False
                for plugin_id in ("video-director.screening", "video-director.color",
                                  "video-director.history"):
                    assert rows[plugin_id]["hasToggle"] is True, rows[plugin_id]

                shell = await page.evaluate("""() => ({
                  reactRoots: document.querySelectorAll('#fs-react-root').length,
                  storeNodes: document.querySelectorAll('#fs-react-film-store-state').length,
                  storeGlobal: typeof window.filmStudioStore === 'object' && window.filmStudioStore !== null,
                  hostInsideSide: !!document.querySelector('#fs-side-inspector #fs-react-workbench-host #fs-workbench-host'),
                  historyPanel: !!document.querySelector('#fs-side-inspector #fs-react-history-panel #fs-history-studio-panel'),
                  scopesPanel: !!document.querySelector('#fs-side-inspector #fs-scopes-panel'),
                  storeProject: document.querySelector('#fs-react-film-store-state')
                    ?.getAttribute('data-film-project-id') || null,
                  screeningAttr: document.querySelector('#film-studio-panel')
                    ?.getAttribute('data-workbench-screening') || null,
                })""")
                assert shell["reactRoots"] == 1 and shell["storeNodes"] == 1, shell
                assert shell["storeGlobal"] is True, shell
                assert shell["hostInsideSide"] and shell["historyPanel"] and shell["scopesPanel"], shell
                assert shell["storeProject"] == project_id, shell
                assert shell["screeningAttr"] == "enabled", shell

                await page.locator("#fs-review-toolbar").wait_for(state="visible", timeout=20000)
                await page.locator("#fs-filmstrip").wait_for(state="visible", timeout=20000)

                # Disable Color: Grade workbench and Scopes are gated, data untouched.
                await page.locator('[data-workbench-toggle="video-director.color"]').click()
                await page.wait_for_function(
                    "() => document.querySelector('[data-workbench-id=\"video-director.color\"]')"
                    "?.getAttribute('data-workbench-state') === 'disabled'"
                )
                await page.wait_for_function(
                    "() => document.querySelector('#film-studio-panel')"
                    "?.getAttribute('data-workbench-color') === 'disabled'"
                )
                assert await page.locator(
                    '#fs-side-inspector .fs-workbench-disabled[data-workbench-disabled="color"]'
                ).is_visible()
                assert await page.locator("#fs-scopes-panel").count() == 0
                await page.evaluate("window.filmStudioSelectClip('i1')")
                await page.wait_for_function(
                    "() => document.querySelector('#fs-inspector [data-clip-form-id]')"
                    "?.getAttribute('data-clip-form-id') === 'i1'"
                )
                assert await page.locator(
                    '#fs-inspector [data-workbench-disabled="color"]').is_visible()
                assert await page.locator("#fs-inspector .fs-grade-workbench").count() == 0
                assert (root / "film.html").read_bytes() == film_before
                assert fd.read_project_film(project_id)["rev"] == revision_before

                # Disable Screening: legacy FilmStrip/review entries hidden via CSS.
                await page.locator('[data-workbench-toggle="video-director.screening"]').click()
                await page.wait_for_function(
                    "() => document.querySelector('[data-workbench-id=\"video-director.screening\"]')"
                    "?.getAttribute('data-workbench-state') === 'disabled'"
                )
                await page.wait_for_function(
                    "() => document.querySelector('#film-studio-panel')"
                    "?.getAttribute('data-workbench-screening') === 'disabled'"
                )
                hidden = await page.evaluate("""() => ({
                  filmstrip: getComputedStyle(document.querySelector('#fs-filmstrip')).display,
                  toolbar: getComputedStyle(document.querySelector('#fs-review-toolbar')).display,
                  filmstripPresent: document.querySelectorAll('#fs-filmstrip').length,
                  toolbarPresent: document.querySelectorAll('#fs-review-toolbar').length,
                  timelineVisible: !!document.querySelector('#fs-timeline [data-react-timeline-surface="true"]'),
                  playEnabled: !document.querySelector('#fs-play-toggle')?.disabled,
                  renderEnabled: !document.querySelector('[data-film-action="render"]')?.disabled,
                  inspectorApplyEnabled: !document.querySelector('#fs-apply-clip-inspector')?.disabled,
                })""")
                assert hidden["filmstrip"] == "none" and hidden["toolbar"] == "none", hidden
                assert hidden["filmstripPresent"] == 1 and hidden["toolbarPresent"] == 1, hidden
                assert hidden["timelineVisible"] and hidden["playEnabled"], hidden
                assert hidden["renderEnabled"] and hidden["inspectorApplyEnabled"], hidden
                assert (root / "film.html").read_bytes() == film_before
                assert fd.read_project_film(project_id)["rev"] == revision_before
                assert (root / REVIEW_STATE_REL).read_bytes() == review_before

                # Re-enable both: existing entries return without data loss.
                await page.locator('[data-workbench-toggle="video-director.screening"]').click()
                await page.wait_for_function(
                    "() => document.querySelector('#film-studio-panel')"
                    "?.getAttribute('data-workbench-screening') === 'enabled'"
                )
                await page.wait_for_function(
                    "() => getComputedStyle(document.querySelector('#fs-review-toolbar')).display !== 'none'"
                )
                await page.locator('[data-workbench-toggle="video-director.color"]').click()
                await page.wait_for_function(
                    "() => document.querySelector('#film-studio-panel')"
                    "?.getAttribute('data-workbench-color') === 'enabled'"
                )
                await page.wait_for_function(
                    "() => !!document.querySelector('#fs-scopes-panel')"
                )
                assert await page.locator("#fs-inspector .fs-grade-workbench").is_visible()
                assert await page.locator("#fs-review-toolbar").is_visible()
                assert await page.locator("#fs-filmstrip").is_visible()
                assert (root / "film.html").read_bytes() == film_before
                assert fd.read_project_film(project_id)["rev"] == revision_before
                assert (root / REVIEW_STATE_REL).read_bytes() == review_before
                assert not errors, errors
            finally:
                await browser.close()

    try:
        asyncio.run(scenario())
    finally:
        _stop_server(server, thread)


def test_workbench_host_project_switch_reloads_state_and_ignores_stale_response(
    tmp_path, monkeypatch,
):
    storage = tmp_path / "composer"
    storage.mkdir()
    monkeypatch.setenv("VIDEO_DIRECTOR_STORAGE_ROOT", str(storage))
    run_temp = tmp_path / "run-temp"
    run_temp.mkdir()
    monkeypatch.setenv("VIDEO_DIRECTOR_RUN_TEMP", str(run_temp))
    project_a = "wb-alpha"
    project_b = "wb-beta"
    root_a = _make_project(storage, project_a)
    root_b = _make_project(storage, project_b, disabled=["video-director.screening"])
    film_a_before = (root_a / "film.html").read_bytes()
    film_b_before = (root_b / "film.html").read_bytes()
    server, thread = _start_server(storage)

    async def scenario() -> None:
        async with async_playwright() as playwright:
            browser = await playwright.chromium.launch(headless=True, args=["--no-sandbox"])
            page = await browser.new_page(viewport={"width": 1440, "height": 1000})
            errors: list[str] = []
            page.on("pageerror", lambda error: errors.append(str(error)))
            release_a = asyncio.Event()
            a_intercepted = asyncio.Event()

            async def hold_alpha_plugins(route):
                request = route.request
                if request.method == "GET" and f"project_id={project_a}" in request.url:
                    a_intercepted.set()
                    try:
                        await asyncio.wait_for(release_a.wait(), timeout=20)
                    except TimeoutError:
                        # A timeout releases the delayed response on purpose.
                        pass
                try:
                    await route.continue_()
                except Exception:  # noqa: BLE001, S110 - aborted stale request is expected
                    pass

            await page.route("**/api/editor/film/plugins*", hold_alpha_plugins)
            try:
                await _open_studio(page, server.server_port, project_a, wait_host=False)
                await asyncio.wait_for(a_intercepted.wait(), timeout=20)
                await page.wait_for_function(
                    "() => document.querySelector('[data-workbench-host=\"true\"]')"
                    "?.getAttribute('data-workbench-status') === 'loading'"
                )

                # Switch to B while A's plugin response is still delayed.
                await _select_project(page, project_b)
                await page.evaluate("window.editorLoad()")
                await page.wait_for_function(
                    "(pid) => document.querySelector('#fs-react-film-store-state')"
                    "?.getAttribute('data-film-project-id') === pid",
                    arg=project_b, timeout=20000,
                )
                await _wait_host_ready(page, project_b)
                rows_b = await _rows(page)
                assert rows_b["video-director.screening"]["state"] == "disabled", rows_b
                assert rows_b["video-director.color"]["state"] == "enabled", rows_b
                assert await _panel_attr(page, "data-workbench-screening") == "disabled"

                # Release the old A response: it must not overwrite B's UI.
                release_a.set()
                await page.wait_for_timeout(1000)
                host_state = await page.evaluate("""() => ({
                  projectId: document.querySelector('#fs-workbench-host')?.getAttribute('data-workbench-project-id'),
                  storeProject: document.querySelector('#fs-react-film-store-state')
                    ?.getAttribute('data-film-project-id') || null,
                  screeningAttr: document.querySelector('#film-studio-panel')
                    ?.getAttribute('data-workbench-screening') || null,
                })""")
                assert host_state["projectId"] == project_b, host_state
                assert host_state["storeProject"] == project_b, host_state
                assert host_state["screeningAttr"] == "disabled", host_state
                rows_b_after = await _rows(page)
                assert rows_b_after["video-director.screening"]["state"] == "disabled"

                # Switching back to A reloads A's own default (enabled) state.
                await _select_project(page, project_a)
                await page.evaluate("window.editorLoad()")
                await page.wait_for_function(
                    "(pid) => document.querySelector('#fs-react-film-store-state')"
                    "?.getAttribute('data-film-project-id') === pid",
                    arg=project_a, timeout=20000,
                )
                await _wait_host_ready(page, project_a)
                rows_a = await _rows(page)
                assert rows_a["video-director.screening"]["state"] == "enabled", rows_a
                assert await _panel_attr(page, "data-workbench-screening") == "enabled"
                assert (root_a / "film.html").read_bytes() == film_a_before
                assert (root_b / "film.html").read_bytes() == film_b_before
                assert not errors, errors
            finally:
                await browser.close()

    try:
        asyncio.run(scenario())
    finally:
        _stop_server(server, thread)


def test_workbench_host_switch_after_ready_never_exposes_previous_project_state(
    tmp_path, monkeypatch,
):
    storage = tmp_path / "composer"
    storage.mkdir()
    monkeypatch.setenv("VIDEO_DIRECTOR_STORAGE_ROOT", str(storage))
    run_temp = tmp_path / "run-temp"
    run_temp.mkdir()
    monkeypatch.setenv("VIDEO_DIRECTOR_RUN_TEMP", str(run_temp))
    project_a = "wb-ready-alpha"
    project_b = "wb-ready-beta"
    root_a = _make_project(storage, project_a)
    root_b = _make_project(storage, project_b)
    film_a_before = (root_a / "film.html").read_bytes()
    film_b_before = (root_b / "film.html").read_bytes()
    revision_a_before = fd.read_project_film(project_a)["rev"]
    revision_b_before = fd.read_project_film(project_b)["rev"]
    server, thread = _start_server(storage)

    async def scenario() -> None:
        async with async_playwright() as playwright:
            browser = await playwright.chromium.launch(headless=True, args=["--no-sandbox"])
            page = await browser.new_page(viewport={"width": 1440, "height": 1000})
            errors: list[str] = []
            page.on("pageerror", lambda error: errors.append(str(error)))
            release_b = asyncio.Event()
            b_intercepted = asyncio.Event()

            async def hold_beta_plugins(route):
                request = route.request
                if request.method == "GET" and f"project_id={project_b}" in request.url:
                    b_intercepted.set()
                    try:
                        await asyncio.wait_for(release_b.wait(), timeout=20)
                    except TimeoutError:
                        # A timeout releases the delayed response on purpose.
                        pass
                try:
                    await route.continue_()
                except Exception:  # noqa: BLE001, S110 - aborted stale request is expected
                    pass

            try:
                await _open_studio(page, server.server_port, project_a)
                rows_a_initial = await _rows(page)
                assert rows_a_initial["video-director.screening"]["state"] == "enabled"
                await page.locator('[data-workbench-toggle="video-director.screening"]').click()
                await page.wait_for_function(
                    "() => document.querySelector('[data-workbench-id=\"video-director.screening\"]')"
                    "?.getAttribute('data-workbench-state') === 'disabled'"
                )
                await page.wait_for_function(
                    "() => document.querySelector('#film-studio-panel')"
                    "?.getAttribute('data-workbench-screening') === 'disabled'"
                )
                rows_a_ready = await _rows(page)
                assert rows_a_ready["video-director.screening"]["state"] == "disabled"
                assert rows_a_ready["video-director.color"]["state"] == "enabled"

                await page.route("**/api/editor/film/plugins*", hold_beta_plugins)
                await page.evaluate("""() => {
                  const snapshot = () => {
                    const host=document.querySelector('#fs-react-workbench-host [data-workbench-host="true"]');
                    const panel=document.querySelector('#film-studio-panel');
                    const store=document.querySelector('#fs-react-film-store-state');
                    const rows={};
                    for (const row of document.querySelectorAll('#fs-workbench-host [data-workbench-id]')) {
                      rows[row.getAttribute('data-workbench-id')] = {
                        state: row.getAttribute('data-workbench-state'),
                        entrypoint: row.getAttribute('data-workbench-entrypoint'),
                      };
                    }
                    return {
                      storeProject: store?.getAttribute('data-film-project-id') || null,
                      hostProjectId: host?.getAttribute('data-workbench-project-id') || null,
                      hostStatus: host?.getAttribute('data-workbench-status') || null,
                      screeningAttr: panel?.getAttribute('data-workbench-screening') || null,
                      rows,
                    };
                  };
                  window.__wbSwitchSnapshots = [snapshot()];
                  window.__wbSwitchTrace = {loadingCreates: []};
                  const observer = new MutationObserver(() => {
                    window.__wbSwitchSnapshots.push(snapshot());
                  });
                  for (const id of ['film-studio-panel','fs-react-film-store-state','fs-react-workbench-host']) {
                    const node = document.getElementById(id);
                    if (node) observer.observe(node, {attributes: true, childList: true, subtree: true});
                  }
                  window.__wbSwitchObserver = observer;
                  const originalSetAttribute = Element.prototype.setAttribute;
                  Element.prototype.setAttribute = function(name, value) {
                    if (name === 'data-workbench-loading' && String(value) === 'true') {
                      window.__wbSwitchTrace.loadingCreates.push({
                        storeProject: document.querySelector('#fs-react-film-store-state')
                          ?.getAttribute('data-film-project-id') || null,
                        hostProjectId: document.querySelector(
                          '#fs-react-workbench-host [data-workbench-host="true"]'
                        )?.getAttribute('data-workbench-project-id') || null,
                        hostStatus: document.querySelector(
                          '#fs-react-workbench-host [data-workbench-host="true"]'
                        )?.getAttribute('data-workbench-status') || null,
                        rowIds: [...document.querySelectorAll('#fs-workbench-host [data-workbench-id]')]
                          .map(row => row.getAttribute('data-workbench-id')),
                      });
                    }
                    return originalSetAttribute.call(this, name, value);
                  };
                }""")

                await _select_project(page, project_b)
                await page.evaluate("window.editorLoad()")
                await asyncio.wait_for(b_intercepted.wait(), timeout=20)
                await page.wait_for_function(
                    "(pid) => document.querySelector('#fs-react-film-store-state')"
                    "?.getAttribute('data-film-project-id') === pid && "
                    "document.querySelector('#fs-react-workbench-host [data-workbench-host=\"true\"]')"
                    "?.getAttribute('data-workbench-project-id') === pid && "
                    "document.querySelector('#fs-react-workbench-host [data-workbench-host=\"true\"]')"
                    "?.getAttribute('data-workbench-status') === 'loading'",
                    arg=project_b, timeout=20000,
                )
                await page.wait_for_function(
                    "() => document.querySelector('#film-studio-panel')"
                    "?.getAttribute('data-workbench-screening') === 'enabled'",
                    timeout=20000,
                )
                during_b_loading = await page.evaluate("""() => {
                  window.__wbSwitchObserver?.disconnect();
                  const host=document.querySelector('#fs-react-workbench-host [data-workbench-host="true"]');
                  const panel=document.querySelector('#film-studio-panel');
                  return {
                    snapshots: window.__wbSwitchSnapshots,
                    trace: window.__wbSwitchTrace,
                    hostProjectId: host?.getAttribute('data-workbench-project-id') || null,
                    hostStatus: host?.getAttribute('data-workbench-status') || null,
                    rowIds: [...document.querySelectorAll('#fs-workbench-host [data-workbench-id]')]
                      .map(row => row.getAttribute('data-workbench-id')),
                    screeningAttr: panel?.getAttribute('data-workbench-screening') || null,
                    colorAttr: panel?.getAttribute('data-workbench-color') || null,
                    historyAttr: panel?.getAttribute('data-workbench-history') || null,
                    toolbarDisplay: getComputedStyle(document.querySelector('#fs-review-toolbar')).display,
                    filmstripDisplay: getComputedStyle(document.querySelector('#fs-filmstrip')).display,
                    timelineVisible: !!document.querySelector('#fs-timeline [data-react-timeline-surface="true"]'),
                  };
                }""")
                b_snapshots = [
                    item for item in during_b_loading["snapshots"]
                    if item["storeProject"] == project_b
                ]
                assert b_snapshots, during_b_loading
                for item in b_snapshots:
                    assert item["hostProjectId"] == project_b, item
                    assert item["hostStatus"] == "loading", item
                    assert item["rows"] == {}, item
                # The render-phase hook derives B's loading state in the same render
                # that switches the project. If loading is only applied by a passive
                # effect after the store already points at B, the first B render can
                # still expose A's ready/disabled host state.
                loading_creates = during_b_loading["trace"]["loadingCreates"]
                assert loading_creates, during_b_loading["trace"]
                for item in loading_creates:
                    assert item["storeProject"] == project_a, item
                assert during_b_loading["hostProjectId"] == project_b, during_b_loading
                assert during_b_loading["hostStatus"] == "loading", during_b_loading
                assert during_b_loading["rowIds"] == [], during_b_loading
                assert during_b_loading["screeningAttr"] == "enabled", during_b_loading
                assert during_b_loading["colorAttr"] == "enabled", during_b_loading
                assert during_b_loading["historyAttr"] == "enabled", during_b_loading
                assert during_b_loading["toolbarDisplay"] != "none", during_b_loading
                assert during_b_loading["filmstripDisplay"] != "none", during_b_loading
                assert during_b_loading["timelineVisible"], during_b_loading

                release_b.set()
                await _wait_host_ready(page, project_b)
                rows_b_ready = await _rows(page)
                assert rows_b_ready["video-director.screening"]["state"] == "enabled", rows_b_ready
                assert rows_b_ready["video-director.color"]["state"] == "enabled", rows_b_ready
                assert await _panel_attr(page, "data-workbench-screening") == "enabled"

                await _select_project(page, project_a)
                await page.evaluate("window.editorLoad()")
                await page.wait_for_function(
                    "(pid) => document.querySelector('#fs-react-film-store-state')"
                    "?.getAttribute('data-film-project-id') === pid",
                    arg=project_a, timeout=20000,
                )
                await _wait_host_ready(page, project_a)
                rows_a_back = await _rows(page)
                assert rows_a_back["video-director.screening"]["state"] == "disabled", rows_a_back
                assert await _panel_attr(page, "data-workbench-screening") == "disabled"
                assert (root_a / "film.html").read_bytes() == film_a_before
                assert (root_b / "film.html").read_bytes() == film_b_before
                assert fd.read_project_film(project_a)["rev"] == revision_a_before
                assert fd.read_project_film(project_b)["rev"] == revision_b_before
                assert not errors, errors
            finally:
                release_b.set()
                await browser.close()

    try:
        asyncio.run(scenario())
    finally:
        _stop_server(server, thread)


def test_workbench_host_reports_unknown_and_mismatched_entrypoints(tmp_path, monkeypatch):
    storage = tmp_path / "composer"
    storage.mkdir()
    monkeypatch.setenv("VIDEO_DIRECTOR_STORAGE_ROOT", str(storage))
    run_temp = tmp_path / "run-temp"
    run_temp.mkdir()
    monkeypatch.setenv("VIDEO_DIRECTOR_RUN_TEMP", str(run_temp))
    project_id = "wb-unknown"
    _make_project(storage, project_id)
    server, thread = _start_server(storage)
    payload = {
        "ok": True,
        "project_id": project_id,
        "plugins": [
            {
                "id": "video-director.edit", "version": "1.0.0", "api_version": "1",
                "type": "workbench", "entrypoint": "studio/workbenches/timeline",
                "capabilities": ["film.edit.timeline.read"],
                "permissions": {"project_read": True, "project_write": True, "network": False},
                "state": "enabled",
            },
            {
                "id": "video-director.mystery", "version": "1.0.0", "api_version": "1",
                "type": "workbench", "entrypoint": "unknown/entrypoint",
                "capabilities": ["film.grade.read"],
                "permissions": {"project_read": True, "project_write": False, "network": False},
                "state": "enabled",
            },
            {
                "id": "video-director.wrong-id", "version": "1.0.0", "api_version": "1",
                "type": "workbench", "entrypoint": "studio/workbenches/color",
                "capabilities": ["film.grade.read"],
                "permissions": {"project_read": True, "project_write": False, "network": False},
                "state": "enabled",
            },
        ],
        "diagnostics": [{
            "source": "future.json", "plugin_id": "video-director.future",
            "code": "UNSUPPORTED_PLUGIN_API_VERSION",
            "reason": "插件 API 版本 '9' 不受支持；当前仅支持 '1'",
        }],
    }

    async def scenario() -> None:
        async with async_playwright() as playwright:
            browser = await playwright.chromium.launch(headless=True, args=["--no-sandbox"])
            page = await browser.new_page(viewport={"width": 1440, "height": 1000})
            errors: list[str] = []
            page.on("pageerror", lambda error: errors.append(str(error)))

            async def fulfill_plugins(route):
                if route.request.method == "GET":
                    await route.fulfill(
                        status=200,
                        content_type="application/json",
                        body=json.dumps(payload, ensure_ascii=False),
                    )
                else:
                    await route.continue_()

            await page.route("**/api/editor/film/plugins*", fulfill_plugins)
            try:
                await _open_studio(page, server.server_port, project_id)
                rows = await _rows(page)
                assert rows["video-director.edit"]["state"] == "enabled"
                assert rows["video-director.edit"]["isCore"] is True
                mystery = rows["video-director.mystery"]
                assert mystery["state"] == "unavailable" and mystery["hasToggle"] is False, mystery
                assert "unknown/entrypoint" in mystery["warning"], mystery
                mismatch = rows["video-director.wrong-id"]
                assert mismatch["state"] == "unavailable" and mismatch["hasToggle"] is False, mismatch
                assert "不匹配" in mismatch["warning"], mismatch
                for missing_id in ("video-director.screening", "video-director.history"):
                    assert rows[missing_id]["state"] == "unavailable", rows[missing_id]
                    assert rows[missing_id]["hasToggle"] is False, rows[missing_id]
                diagnostic = await page.evaluate("""() => {
                  const node=document.querySelector('[data-workbench-diagnostic-code="UNSUPPORTED_PLUGIN_API_VERSION"]');
                  return node ? node.textContent : null;
                }""")
                assert diagnostic and "UNSUPPORTED_PLUGIN_API_VERSION" in diagnostic
                assert await page.locator('[data-workbench-diagnostics="true"]').is_visible()
                assert not errors, errors
            finally:
                await browser.close()

    try:
        asyncio.run(scenario())
    finally:
        _stop_server(server, thread)

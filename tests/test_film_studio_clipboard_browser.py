"""Real Chromium acceptance for clipboard/duplicate linked-group clone semantics."""
from __future__ import annotations

import importlib
import json
import threading
from contextlib import contextmanager
from http.server import ThreadingHTTPServer

from playwright.sync_api import Error as PlaywrightError
from playwright.sync_api import sync_playwright

from video_director import film_document as fd

FILM = '''<!doctype html>
<html><head><meta charset="utf-8"><meta name="viewport" content="width=1920,height=1080">
<style>html,body{margin:0;width:100%;height:100%;overflow:hidden;background:#182030}</style></head>
<body>
<section id="video-main" data-label="主画面">
  <video id="clip-g1a" src="../assets/g1a.mp4#t=0,2" at="0" data-link="link-g1" speed="1.25"></video>
  <video id="clip-g1b" src="../assets/g1b.mp4#t=0,2" at="3" data-link="link-g1" title="Group One B"></video>
  <video id="clip-g2a" src="../assets/g2a.mp4#t=0,2" at="6" data-link="link-g2" title="Group Two A"></video>
  <video id="clip-solo" src="../assets/solo.mp4#t=0,2" at="9" title="Solo"></video>
</section>
<section id="video-secondary" data-label="备用画面">
  <video id="clip-g2b" src="../assets/g2b.mp4#t=0,2" at="6" data-link="link-g2"></video>
</section>
<section id="locked-track" data-label="锁定轨道" locked>
  <video id="clip-locked" src="../assets/locked.mp4#t=0,2" at="20"></video>
</section>
</body></html>'''

SECOND_FILM = '''<!doctype html>
<html><head><meta charset="utf-8"><meta name="viewport" content="width=1920,height=1080">
<style>html,body{margin:0;width:100%;height:100%;overflow:hidden;background:#182030}</style></head>
<body>
<section id="video-main" data-label="主画面">
  <video id="clip-other" src="../assets/other.mp4#t=0,2" at="0" title="Other Project"></video>
</section>
</body></html>'''


def _clips(project_id: str) -> dict[str, dict]:
    state = fd.read_project_film(project_id)
    return {
        str(clip["id"]): {"track": track["id"], "tag": clip["tag"], "attrs": clip["attrs"]}
        for track in state["doc"]["tracks"]
        for clip in track["clips"]
    }


def _clip(project_id: str, clip_id: str) -> dict:
    return _clips(project_id)[clip_id]


def _clip_locator(page, clip_id: str):
    return page.locator(
        f'#fs-timeline .fs-clip[data-clip="{clip_id}"] .fs-clip-title'
    )


def _select_clips(page, clip_ids: list[str]) -> None:
    for index, clip_id in enumerate(clip_ids):
        modifiers = ["Control"] if index else []
        _clip_locator(page, clip_id).click(modifiers=modifiers)
    page.wait_for_function(
        """ids => {
          const state=window.filmStudioStore?.getSnapshot();
          if(!state)return false;
          const current=[...(state.selectedIds||[])].sort();
          return JSON.stringify(current)===JSON.stringify([...ids].sort());
        }""",
        arg=clip_ids,
        timeout=5000,
    )


def _wait_idle(page, revision: str | None = None) -> None:
    page.wait_for_function(
        """revision => {
          const state=window.filmStudioStore?.getSnapshot();
          return !!state && !state.busy && state.pendingTransaction===null &&
            (revision===null || state.revision===revision);
        }""",
        arg=revision,
        timeout=15000,
    )


def _copy_selected(page) -> None:
    page.keyboard.press("Control+C")
    page.wait_for_function(
        "() => (document.querySelector('#fs-toast-stack')?.textContent||'').includes('已复制 ')",
        timeout=5000,
    )


def _paste_selected(page, session) -> dict:
    before_requests = len(session["edit_requests"])
    with page.expect_response(
        lambda item: item.request.method == "POST"
        and item.url.endswith("/api/editor/film/edit"),
        timeout=15000,
    ) as response_info:
        page.keyboard.press("Control+V")
    response = response_info.value
    body = response.json()
    assert response.status == 200, body
    assert body.get("ok") is True, body
    assert body.get("rev") == fd.read_project_film(session["project_id"])["rev"], body
    _wait_idle(page, body["rev"])
    assert len(session["edit_requests"]) == before_requests + 1
    return session["edit_requests"][-1]


@contextmanager
def _studio(tmp_path, monkeypatch, projects: dict[str, str], initial_project: str):
    storage_root = tmp_path / "storage"
    monkeypatch.setenv("VIDEO_DIRECTOR_STORAGE_ROOT", str(storage_root))
    import webui.server as web_server

    web_server = importlib.reload(web_server)
    web_server.COMPOSER_ROOT = storage_root
    for project_id, film in projects.items():
        project_root = storage_root / project_id
        project_root.mkdir(parents=True)
        (project_root / fd.FILM_NAME).write_bytes(film.encode("utf-8"))

    server = ThreadingHTTPServer(("127.0.0.1", 0), web_server.Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        with sync_playwright() as playwright:
            browser = playwright.chromium.launch(headless=True)
            page = browser.new_page(viewport={"width": 1440, "height": 1000})
            session = {
                "storage_root": storage_root,
                "project_id": initial_project,
                "film_path": storage_root / initial_project / fd.FILM_NAME,
                "page": page,
                "edit_requests": [],
                "edit_responses": [],
                "history_requests": [],
                "history_responses": [],
                "page_errors": [],
            }

            def capture_edit(request):
                if request.method == "POST" and request.url.endswith(
                    "/api/editor/film/edit"
                ):
                    try:
                        session["edit_requests"].append(
                            json.loads(request.post_data or "{}")
                        )
                    except json.JSONDecodeError:
                        session["edit_requests"].append({"_invalid_json": True})

            def capture_response(response):
                if response.request.method != "POST":
                    return
                if response.url.endswith("/api/editor/film/edit"):
                    try:
                        body = response.json()
                    except (PlaywrightError, ValueError):
                        body = {"_unparseable": True}
                    session["edit_responses"].append(
                        {"status": response.status, "body": body}
                    )
                elif response.url.endswith(
                    ("/api/editor/film/undo", "/api/editor/film/redo")
                ):
                    try:
                        body = response.json()
                    except (PlaywrightError, ValueError):
                        body = {"_unparseable": True}
                    session["history_responses"].append(
                        {
                            "action": response.url.rsplit("/", 1)[-1],
                            "status": response.status,
                            "body": body,
                        }
                    )

            def capture_history(request):
                if request.method == "POST" and request.url.endswith(
                    ("/api/editor/film/undo", "/api/editor/film/redo")
                ):
                    session["history_requests"].append(
                        {
                            "action": request.url.rsplit("/", 1)[-1],
                            "payload": request.post_data_json,
                        }
                    )

            page.on("pageerror", lambda error: session["page_errors"].append(str(error)))
            page.on("request", capture_edit)
            page.on("request", capture_history)
            page.on("response", capture_response)
            try:
                response = page.goto(
                    f"http://127.0.0.1:{server.server_port}/",
                    wait_until="domcontentloaded",
                )
                assert response and response.status == 200
                page.wait_for_function("typeof window.filmStudioToggle === 'function'")
                page.locator("#tab-editor").click()
                page.locator("#pane-editor").wait_for(state="visible")
                page.wait_for_function(
                    "() => { const select=document.querySelector('#editor-project'); "
                    "return !!select && select.options.length > 0; }"
                )
                page.evaluate(
                    """pids => {
                      const select=document.querySelector('#editor-project');
                      for(const pid of pids){
                        if(![...select.options].some(item=>item.value===pid)){
                          select.add(new Option(pid,pid));
                        }
                      }
                    }""",
                    list(projects),
                )
                page.locator("#editor-project").select_option(value=initial_project)
                page.locator("#film-studio-panel.fs-studio-expanded").wait_for(
                    state="visible", timeout=10000
                )
                page.wait_for_function(
                    "() => typeof window.filmStudioReactTimeline?.renderSurface === 'function' "
                    "&& !!document.querySelector('.fs-react-timeline-surface')",
                    timeout=10000,
                )
                state = fd.read_project_film(initial_project)
                _wait_idle(page, state["rev"])
                for track in state["doc"]["tracks"]:
                    for clip in track["clips"]:
                        _clip_locator(page, clip["id"]).wait_for(
                            state="visible", timeout=10000
                        )
                yield session
            finally:
                page.close()
                browser.close()
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


def test_copy_single_linked_member_pastes_unlinked_copy(tmp_path, monkeypatch):
    """A: copying one linked member creates an independent copy with no data-link."""
    project_id = "clipboard-single-linked-member"
    with _studio(tmp_path, monkeypatch, {project_id: FILM}, project_id) as session:
        page = session["page"]
        before = _clips(project_id)
        before_revision = fd.read_project_film(project_id)["rev"]

        _select_clips(page, ["clip-g1a"])
        _copy_selected(page)
        assert fd.read_project_film(project_id)["rev"] == before_revision
        request = _paste_selected(page, session)
        assert fd.read_project_film(project_id)["rev"] != before_revision

        ops = request.get("ops") or []
        assert len(ops) == 1, ops
        assert ops[0].get("op") == "insert", ops
        inserted = ops[0]["clip"]
        assert "data-link" not in inserted["attrs"], inserted
        assert "data-link" not in (ops[0].get("clip") or {}), ops

        after = _clips(project_id)
        new_ids = set(after) - set(before)
        assert len(new_ids) == 1, after
        new_id = new_ids.pop()
        assert new_id == inserted["id"]
        assert after[new_id]["attrs"].get("data-link") is None, after[new_id]
        # Original group is untouched and still linked to its partner.
        assert after["clip-g1a"]["attrs"].get("data-link") == "link-g1"
        assert after["clip-g1b"]["attrs"].get("data-link") == "link-g1"
        assert after["clip-g2a"]["attrs"].get("data-link") == "link-g2"
        assert after["clip-g2b"]["attrs"].get("data-link") == "link-g2"
        assert not session["page_errors"], session["page_errors"]


def test_copy_two_members_of_linked_group_clones_independent_group(
    tmp_path, monkeypatch
):
    """B: copying two members of one group yields a fresh linked group only among copies."""
    project_id = "clipboard-two-members-one-group"
    with _studio(tmp_path, monkeypatch, {project_id: FILM}, project_id) as session:
        page = session["page"]
        before = _clips(project_id)
        before_revision = fd.read_project_film(project_id)["rev"]

        _select_clips(page, ["clip-g1a", "clip-g1b"])
        _copy_selected(page)
        request = _paste_selected(page, session)
        assert fd.read_project_film(project_id)["rev"] != before_revision

        ops = request.get("ops") or []
        inserts = [op for op in ops if op.get("op") == "insert"]
        links = [op for op in ops if op.get("op") == "link"]
        assert len(inserts) == 2 and len(links) == 1, ops
        assert all(op.get("op") in {"insert", "link"} for op in ops), ops
        new_ids = [op["clip"]["id"] for op in inserts]
        assert len(set(new_ids)) == 2
        assert all("data-link" not in op["clip"]["attrs"] for op in inserts), ops
        assert all(not op["clip"]["attrs"].get("data-link") for op in inserts), ops
        assert set(links[0]["clips"]) == set(new_ids), links
        assert all(clip_id in new_ids for clip_id in links[0]["clips"]), links
        assert "link-g1" not in json.dumps(ops), ops

        after = _clips(project_id)
        copied_ids = set(after) - set(before)
        assert copied_ids == set(new_ids), after
        copied_links = {after[clip_id]["attrs"].get("data-link") for clip_id in copied_ids}
        assert len(copied_links) == 1, copied_links
        new_link = copied_links.pop()
        assert new_link and new_link != "link-g1", new_link
        assert all(after[clip_id]["attrs"].get("data-link") == new_link for clip_id in copied_ids)

        # Originals retain their original relationship; the groups are independent.
        assert after["clip-g1a"]["attrs"].get("data-link") == "link-g1"
        assert after["clip-g1b"]["attrs"].get("data-link") == "link-g1"
        assert all(after[clip_id]["attrs"].get("data-link") == "link-g1" for clip_id in ("clip-g1a", "clip-g1b"))
        assert all(
            after[clip_id]["attrs"].get("data-link") == "link-g2"
            for clip_id in ("clip-g2a", "clip-g2b")
        )
        assert not session["page_errors"], session["page_errors"]


def test_copy_subsets_from_two_linked_groups_stay_separate(tmp_path, monkeypatch):
    """C: subsets from two groups each get their own new link group, no cross-linking."""
    project_id = "clipboard-two-groups"
    with _studio(tmp_path, monkeypatch, {project_id: FILM}, project_id) as session:
        page = session["page"]
        before = _clips(project_id)

        _select_clips(page, ["clip-g1a", "clip-g1b", "clip-g2a", "clip-g2b"])
        _copy_selected(page)
        request = _paste_selected(page, session)

        ops = request.get("ops") or []
        inserts = [op for op in ops if op.get("op") == "insert"]
        links = [op for op in ops if op.get("op") == "link"]
        assert len(inserts) == 4 and len(links) == 2, ops
        assert all("data-link" not in op["clip"]["attrs"] for op in inserts), ops
        new_ids = {op["clip"]["id"] for op in inserts}
        assert len(new_ids) == 4
        link_sets = [set(link["clips"]) for link in links]
        assert all(subset <= new_ids for subset in link_sets), link_sets
        assert all(len(subset) == 2 for subset in link_sets), link_sets
        assert link_sets[0].isdisjoint(link_sets[1]), link_sets
        assert "link-g1" not in json.dumps(ops) and "link-g2" not in json.dumps(ops), ops

        after = _clips(project_id)
        copied_ids = set(after) - set(before)
        assert copied_ids == new_ids
        link_of = {clip_id: after[clip_id]["attrs"].get("data-link") for clip_id in copied_ids}
        assert all(link_of.values()), link_of
        new_links = set(link_of.values())
        assert len(new_links) == 2, new_links
        assert new_links.isdisjoint({"link-g1", "link-g2"}), new_links
        for subset in link_sets:
            values = {link_of[clip_id] for clip_id in subset}
            assert len(values) == 1, link_of
        assert link_of[next(iter(link_sets[0]))] != link_of[next(iter(link_sets[1]))]

        # Originals keep their own links unchanged.
        for clip_id in ("clip-g1a", "clip-g1b"):
            assert after[clip_id]["attrs"].get("data-link") == "link-g1"
        for clip_id in ("clip-g2a", "clip-g2b"):
            assert after[clip_id]["attrs"].get("data-link") == "link-g2"
        assert after["clip-solo"]["attrs"].get("data-link") is None
        assert not session["page_errors"], session["page_errors"]


def test_duplicate_linked_clips_clone_without_contamination(tmp_path, monkeypatch):
    """D: context-menu duplicate uses the same clone semantics as copy/paste."""
    project_id = "clipboard-duplicate-linked"
    with _studio(tmp_path, monkeypatch, {project_id: FILM}, project_id) as session:
        page = session["page"]
        before = _clips(project_id)

        # Duplicate a multi-selection of two members from one group.
        _select_clips(page, ["clip-g1a", "clip-g1b"])
        with page.expect_response(
            lambda item: item.request.method == "POST"
            and item.url.endswith("/api/editor/film/edit"),
            timeout=15000,
        ) as duplicate_response:
            page.locator('#fs-timeline .fs-clip[data-clip="clip-g1a"]').click(
                button="right"
            )
            page.locator(
                '.fs-context-menu [data-context-action="duplicate"]'
            ).wait_for(state="visible", timeout=5000)
            page.locator(
                '.fs-context-menu [data-context-action="duplicate"]'
            ).click()
        response = duplicate_response.value
        body = response.json()
        assert response.status == 200 and body.get("ok") is True, body
        _wait_idle(page, body["rev"])
        request = session["edit_requests"][-1]
        ops = request.get("ops") or []
        inserts = [op for op in ops if op.get("op") == "insert"]
        links = [op for op in ops if op.get("op") == "link"]
        assert len(inserts) == 2 and len(links) == 1, ops
        new_ids = [op["clip"]["id"] for op in inserts]
        assert set(links[0]["clips"]) == set(new_ids), links
        assert all("data-link" not in op["clip"]["attrs"] for op in inserts), ops
        assert "link-g1" not in json.dumps(ops), ops

        after_duplicate = _clips(project_id)
        copied_ids = set(after_duplicate) - set(before)
        assert copied_ids == set(new_ids), after_duplicate
        new_link = after_duplicate[new_ids[0]]["attrs"].get("data-link")
        assert new_link and new_link != "link-g1", new_link
        assert after_duplicate[new_ids[1]]["attrs"].get("data-link") == new_link
        assert after_duplicate["clip-g1a"]["attrs"].get("data-link") == "link-g1"
        assert after_duplicate["clip-g1b"]["attrs"].get("data-link") == "link-g1"

        # Duplicate a single linked member: no link is created for the lone copy.
        _select_clips(page, ["clip-g1a"])
        before_single = _clips(project_id)
        with page.expect_response(
            lambda item: item.request.method == "POST"
            and item.url.endswith("/api/editor/film/edit"),
            timeout=15000,
        ) as single_response:
            page.locator('#fs-timeline .fs-clip[data-clip="clip-g1a"]').click(
                button="right"
            )
            page.locator(
                '.fs-context-menu [data-context-action="duplicate"]'
            ).wait_for(state="visible", timeout=5000)
            page.locator(
                '.fs-context-menu [data-context-action="duplicate"]'
            ).click()
        single = single_response.value
        single_body = single.json()
        assert single.status == 200 and single_body.get("ok") is True, single_body
        _wait_idle(page, single_body["rev"])
        single_ops = session["edit_requests"][-1].get("ops") or []
        assert len(single_ops) == 1 and single_ops[0].get("op") == "insert", single_ops
        assert "data-link" not in single_ops[0]["clip"]["attrs"], single_ops

        after_single = _clips(project_id)
        single_new = set(after_single) - set(before_single)
        assert len(single_new) == 1
        lone_copy_id = single_new.pop()
        assert after_single[lone_copy_id]["attrs"].get("data-link") is None
        assert after_single["clip-g1a"]["attrs"].get("data-link") == "link-g1"
        assert after_single["clip-g1b"]["attrs"].get("data-link") == "link-g1"
        assert not session["page_errors"], session["page_errors"]


def test_paste_is_one_atomic_transaction_with_exact_undo_redo(
    tmp_path, monkeypatch
):
    """E: one revision/transaction; single Undo/Redo restores exact bytes."""
    project_id = "clipboard-atomic-transaction"
    with _studio(tmp_path, monkeypatch, {project_id: FILM}, project_id) as session:
        page = session["page"]
        original_bytes = session["film_path"].read_bytes()
        before_revision = fd.read_project_film(project_id)["rev"]
        history_before = len(fd._history_read(project_id)["past"])

        _select_clips(page, ["clip-g1a", "clip-g1b"])
        _copy_selected(page)
        request = _paste_selected(page, session)
        after = fd.read_project_film(project_id)
        after_revision = after["rev"]
        after_bytes = session["film_path"].read_bytes()
        assert after_revision != before_revision
        assert len(session["edit_requests"]) == 1
        assert len(session["edit_responses"]) == 1
        assert session["edit_responses"][0]["status"] == 200
        assert request.get("base") == before_revision
        assert request.get("require_base") is True
        ops = request.get("ops") or []
        assert [op.get("op") for op in ops] == ["insert", "insert", "link"], ops
        assert len(fd._history_read(project_id)["past"]) == history_before + 1

        with page.expect_response(
            lambda item: item.request.method == "POST"
            and item.url.endswith("/api/editor/film/undo"),
            timeout=10000,
        ) as undo_response:
            page.evaluate("() => window.filmStudioUndo()")
        assert undo_response.value.status == 200
        _wait_idle(page, before_revision)
        assert session["film_path"].read_bytes() == original_bytes
        assert fd.read_project_film(project_id)["rev"] == before_revision

        with page.expect_response(
            lambda item: item.request.method == "POST"
            and item.url.endswith("/api/editor/film/redo"),
            timeout=10000,
        ) as redo_response:
            page.evaluate("() => window.filmStudioRedo()")
        assert redo_response.value.status == 200
        _wait_idle(page, after_revision)
        assert session["film_path"].read_bytes() == after_bytes
        assert fd.read_project_film(project_id)["rev"] == after_revision
        assert not session["page_errors"], session["page_errors"]


def test_stale_revision_rejects_entire_paste_without_partial_writes(
    tmp_path, monkeypatch
):
    """F: a stale base revision rejects the whole paste with no partial mutation."""
    project_id = "clipboard-stale-revision"
    with _studio(tmp_path, monkeypatch, {project_id: FILM}, project_id) as session:
        page = session["page"]
        before = _clips(project_id)
        before_revision = fd.read_project_film(project_id)["rev"]

        _select_clips(page, ["clip-g1a", "clip-g1b"])
        _copy_selected(page)
        # Freeze the Studio's film polling GETs so the stale revision is not
        # auto-reloaded before the user presses paste.
        page.evaluate(
            """() => {
              window.__clipboardTestNativeFetch=window.fetch;
              window.fetch=function(input){
                const url=typeof input==='string'?input:(input&&input.url)||'';
                if(url.includes('/api/editor/film?project_id=')){
                  return new Promise(()=>{});
                }
                return window.__clipboardTestNativeFetch.apply(this, arguments);
              };
            }"""
        )
        external = fd.edit_project_film(
            project_id, before_revision,
            [{"op": "set", "clip": "clip-solo", "field": "title", "value": "External"}],
            require_base=True, source="test_external",
        )
        assert external["ok"] is True and not external.get("unchanged")
        external_revision = external["rev"]
        assert external_revision != before_revision
        stale_bytes = session["film_path"].read_bytes()
        stale_doc = _clips(project_id)

        edits_before = len(session["edit_requests"])
        with page.expect_response(
            lambda item: item.request.method == "POST"
            and item.url.endswith("/api/editor/film/edit"),
            timeout=10000,
        ) as rejected_response:
            page.keyboard.press("Control+V")
        response = rejected_response.value
        body = response.json()
        assert response.status == 409, body
        assert body.get("ok") is False and body.get("code") == "REVISION_CONFLICT", body
        assert len(session["edit_requests"]) == edits_before + 1
        request = session["edit_requests"][-1]
        assert request.get("base") == before_revision
        assert request.get("require_base") is True
        ops = request.get("ops") or []
        assert [op.get("op") for op in ops] == ["insert", "insert", "link"], ops

        # Wait for the Studio's busy state to settle; no retry is sent.
        page.wait_for_function(
            """() => {
              const state=window.filmStudioStore?.getSnapshot();
              return !!state && !state.busy && state.pendingTransaction===null;
            }""",
            timeout=10000,
        )
        page.evaluate("() => { if(window.__clipboardTestNativeFetch){ window.fetch=window.__clipboardTestNativeFetch; } }")
        page.wait_for_timeout(100)
        assert len(session["edit_requests"]) == edits_before + 1, session["edit_requests"]
        assert session["film_path"].read_bytes() == stale_bytes
        after_reject = _clips(project_id)
        assert after_reject == stale_doc
        assert set(after_reject) == set(before), after_reject
        assert after_reject["clip-g1a"]["attrs"].get("data-link") == "link-g1"
        assert after_reject["clip-g1b"]["attrs"].get("data-link") == "link-g1"
        assert after_reject["clip-solo"]["attrs"].get("title") == "External"
        assert fd.read_project_film(project_id)["rev"] == external_revision
        assert not session["page_errors"], session["page_errors"]


def test_unlinked_copy_paste_locked_track_and_project_isolation(
    tmp_path, monkeypatch
):
    """G: unlinked copy/paste, locked-track protection, project clipboard isolation."""
    project_id = "clipboard-regression-source"
    other_project = "clipboard-regression-other"
    projects = {project_id: FILM, other_project: SECOND_FILM}
    with _studio(tmp_path, monkeypatch, projects, project_id) as session:
        page = session["page"]

        # Ordinary unlinked clip copy/paste remains functional.
        before = _clips(project_id)
        _select_clips(page, ["clip-solo"])
        _copy_selected(page)
        request = _paste_selected(page, session)
        ops = request.get("ops") or []
        assert len(ops) == 1 and ops[0].get("op") == "insert", ops
        assert "data-link" not in ops[0]["clip"]["attrs"], ops
        assert ops[0]["clip"]["attrs"]["title"] == "Solo"
        assert ops[0]["clip"]["attrs"]["src"] == "../assets/solo.mp4#t=0,2"
        after = _clips(project_id)
        new_ids = set(after) - set(before)
        assert len(new_ids) == 1
        new_id = new_ids.pop()
        assert after[new_id]["attrs"].get("data-link") is None
        assert after[new_id]["track"] == "video-main"
        assert after[new_id]["attrs"]["title"] == "Solo"

        # A locked track rejects paste before any request or mutation.
        _select_clips(page, ["clip-locked"])
        _copy_selected(page)
        locked_bytes = session["film_path"].read_bytes()
        locked_revision = fd.read_project_film(project_id)["rev"]
        edits_before_locked = len(session["edit_requests"])
        page.keyboard.press("Control+V")
        page.wait_for_function(
            "() => (document.querySelector('#film-studio-alert')?.textContent||'').includes('已锁定')",
            timeout=5000,
        )
        assert len(session["edit_requests"]) == edits_before_locked
        assert session["film_path"].read_bytes() == locked_bytes
        assert fd.read_project_film(project_id)["rev"] == locked_revision
        assert set(_clips(project_id)) == set(after)

        # Copy stays bound to its source project: pasting in another project rejects.
        _select_clips(page, ["clip-solo"])
        _copy_selected(page)
        other_film_path = session["storage_root"] / other_project / fd.FILM_NAME
        other_bytes = other_film_path.read_bytes()
        edits_before_switch = len(session["edit_requests"])
        page.locator("#editor-project").select_option(value=other_project)
        _clip_locator(page, "clip-other").wait_for(state="visible", timeout=10000)
        page.wait_for_function(
            """pid => {
              const state=window.filmStudioStore?.getSnapshot();
              return !!state && state.projectId===pid && !state.busy &&
                state.pendingTransaction===null && !state.pendingExternalRevision;
            }""",
            arg=other_project,
            timeout=10000,
        )
        _clip_locator(page, "clip-other").click()
        page.keyboard.press("Control+V")
        page.wait_for_function(
            "() => (document.querySelector('#film-studio-alert')?.textContent||'').includes('剪辑板来自另一个项目')",
            timeout=5000,
        )
        assert len(session["edit_requests"]) == edits_before_switch
        assert other_film_path.read_bytes() == other_bytes
        assert not session["page_errors"], session["page_errors"]

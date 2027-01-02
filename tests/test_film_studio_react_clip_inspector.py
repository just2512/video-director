"""React 19 clip inspector ownership contract."""
from pathlib import Path

import base64
import hashlib
import json
import shutil
import struct
import subprocess
import zlib

import pytest


def test_react_clip_inspector_is_wired_through_film_studio_bridge():
    root = Path(__file__).resolve().parents[1]
    studio = (root / "webui" / "static" / "js" / "film-studio.js").read_text(encoding="utf-8")
    component = (root / "remotion_runtime" / "src" / "StudioCanvasInspector.tsx").read_text(encoding="utf-8")
    contract = (root / "remotion_runtime" / "src" / "film-timeline-contract.ts").read_text(encoding="utf-8")
    assert "window.filmStudioReactInspector.renderClip();" in studio
    assert "window.filmStudioReactInspector.renderClip(Object.assign({},clip" not in studio
    assert "const ClipInspector: React.FC" in component
    assert 'data-react-clip-inspector="true"' in component
    assert 'const clipInspectorSelectedId = useFilmStoreField("selectedId");' in component
    assert "const FilmKeyframePlayheadLine: React.FC" in component
    assert 'const playhead=useFilmStoreField("playhead");' in component
    assert "buildClipInspectorModel(timelineFilm,clipInspectorSelectedId)" in component
    assert 'filmStore.getField("playhead")' in component
    assert "clip.playhead" not in component
    assert "const clip = state.clipInspector;" not in component
    assert "clipInspector: FilmClipInspectorModel | null;" not in component
    assert "renderClip(emptyMessage?: string): void;" in component
    assert 'id="fs-field-at"' in component
    assert 'id="fs-field-speed"' in component
    assert 'id="fs-field-volume"' in component
    assert 'id="fs-field-fade-in"' in component
    assert 'id="fs-field-title"' in component

    source = (root / "remotion_runtime" / "src" / "StudioCanvasInspector.tsx").read_text(encoding="utf-8")
    render_end = source[source.index('  render(element) {'):source.index('  sync(element) {')]
    assert "if (element) this.sync(element);" in render_end
    assert "activeCanvasSelection" not in component
    save_start = component.index("  saveSelected() {")
    save_end = component.index("  renderClip(emptyMessage) {", save_start)
    store = (root / "remotion_runtime" / "src" / "film-store.ts").read_text(encoding="utf-8")
    assert "canvasElementSelection: FilmStudioCanvasElementSelection | null;" in store
    assert '["selectedElement", "canvasElementSelection"]' in store
    assert "canvasElementInspectMode: boolean;" in store
    assert '["elementInspect", "canvasElementInspectMode"]' in store
    assert 'key === "canvasElementInspectMode"' in store
    assert 'data-canvas-element-inspect={filmSnapshot.canvasElementInspectMode ? "true" : "false"}' in component
    assert 'useFilmStoreField("canvasElementSelection")' in component
    assert "const element=filmStore.getField(\"canvasElementSelection\");" in component[save_start:save_end]
    assert "canvasElement: CanvasElementSelection | null;" not in component
    assert "S.selectedElement.rect=" not in studio and "S.selectedElement.styles=" not in studio
    assert "hoveredElement" not in studio
    assert "export const buildCanvasElementOperation =" in component
    assert "changed:Object.keys(style).length>0||textChanged" in component
    assert "const style:Record<string,string>={};" in component
    assert "if(!result.changed)return;" in component
    assert "editableCssLength(styles.lineHeight)" in component
    assert "editableCssLength(styles.letterSpacing)" in component
    assert "validEditableElementCssLength(lineHeightInput.value,'lineHeight')" in studio
    assert "if(!Object.keys(elementStyle).length&&!elementTextChanged)return;" in studio
    for field_id in (
        "fs-element-background-enabled", "fs-element-background-color",
        "fs-element-opacity", "fs-element-font-weight", "fs-element-text-align",
        "fs-element-line-height", "fs-element-letter-spacing",
    ):
        assert f'id="{field_id}"' in component
    assert "backgroundColor" in component and "normalizedFontWeight" in component
    assert "window.filmStudioReactInspector.saveSelected()" in studio
    assert "window.filmStudioCommitCanvasElement=async function(operation,options)" in studio
    assert 'id="fs-toggle-clip-lock"' in component
    assert 'window.filmStudioSetClipLock?.(clip.id, !clipLocked)' in component
    assert 'window.filmStudioSetClipLock=async function(clipId,locked)' in studio
    assert 'kind == "clip_lock"' in (root / "video_director" / "film_document.py").read_text(encoding="utf-8")
    assert "filmStudioCommitInspectorOperations?: (ops: FilmOperation[]) => Promise<void> | void" in component
    assert "const [form, setForm] = useState<FilmClipInspectorValues>" in component
    assert "const update = <K extends keyof FilmClipInspectorValues>" in component
    assert 'data-clip-form-id={formClipId}' in component
    assert 'setFormClipId(clip?.id || "")' in component
    assert "var formClipId=reactInspector?String(reactInspector.getAttribute('data-clip-form-id')||''):S.selectedId;" in studio
    assert "var clipId=formClipId||S.selectedId;" in studio
    assert 'value={form.at}' in component
    assert 'onChange={(event) => update("at", event.currentTarget.value)}' in component
    assert 'id="fs-apply-clip-inspector"' in component
    assert "const clipFormSignature=JSON.stringify(clipFormDefaults)" in component
    assert "setForm({...clipFormDefaults})" in component
    assert "[clip?.id,clipFormSignature,keyframesAttribute]" in component
    assert "export const buildClipInspectorOperations" in component
    assert "buildClipInspectorOperations(clip, {...form})" in component
    assert "filmStudioCommitInspectorOperations=async function(ops)" in studio
    assert "await filmStudioCommit(ops,{allowInspectorDraft:'clip'})" in studio
    assert "var committed=await filmStudioCommit(ops,{allowInspectorDraft:'clip'})" in studio
    assert "if(!committed)" in studio
    assert "片段属性没有保存，请检查影片状态后重试。" in studio
    assert "return false;" in studio[studio.index("async function filmStudioCommit(ops, options)"):studio.index("async function filmStudioHistory(action)")]
    runtime = (root / "webui" / "static" / "js" / "film-runtime.js").read_text(encoding="utf-8")
    assert "localRect:message.localRect||rect" in runtime
    assert '| "src" | "title" | "fade" |' in contract
    assert '{ op: "set"; clip: string; field: FilmStringField; value: string | null }' in contract
    assert 'field: "muted"; value: boolean' in contract
    assert "c.trackLocked = Object.prototype.hasOwnProperty.call(t.attrs || {}, 'locked')" in studio
    assert "trackLocked?: boolean" in component
    assert "if (clip.trackLocked)" in component
    assert "const trackLocked = Boolean(clip.trackLocked)" in component
    assert "disabled={readOnly}" in component
    assert "所在轨道已锁定；解锁轨道后才能编辑该片段。" in component
    assert 'id="fs-toggle-clip-lock" className="fs-btn" disabled={trackLocked}' in component
    for field_id in ("fs-keyframe-property", "fs-keyframe-add", "fs-keyframe-clear"):
        assert f'id="{field_id}"' in component
    assert "keyframePath" in component
    assert "type FilmKeyframeBezier" in component
    assert "parseBezierEasing" in component
    assert "const bezierValue=" in component
    assert 'option value="bezier">自定义贝塞尔</option>' in component
    assert 'data-bezier-handle="p1"' in component and 'data-bezier-handle="p2"' in component
    assert "updateBezierControl" in component
    assert "fs-keyframe-bezier-graph" in component
    assert '"data-film-keyframes"' in contract
    assert 'field: FilmStringField; value: string | null' in contract
    assert "keyframes" in component


def test_react_clip_attribute_copy_contract_is_checkbox_driven_and_fail_closed():
    root = Path(__file__).resolve().parents[1]
    component = (root / "remotion_runtime" / "src" / "StudioCanvasInspector.tsx").read_text(encoding="utf-8")

    assert "export const FILM_CLIP_COPY_FIELDS" in component
    assert "export const buildClipAttributeCopy" in component
    assert "export const buildClipAttributeApply" in component
    assert "let filmClipAttributeClipboard" in component
    assert "filmClipAttributeClipboard = result.clipboard;" in component
    assert "buildClipAttributeCopy(" in component
    assert "buildClipAttributeApply(targets, filmClipAttributeClipboard)" in component
    assert 'filmStore.getField("selectedIds")' in component
    assert "id === clip.id" in component

    copy_start = component.index("export const FILM_CLIP_COPY_FIELDS = [")
    copy_end = component.index("] as const;", copy_start)
    copy_block = component[copy_start:copy_end]
    for field in (
        "speed", "volume", "muted", "fade", "title",
        "data-film-grade", "data-film-keyframes",
    ):
        assert f'"{field}"' in copy_block, f"copyable field missing: {field}"
    for forbidden in (
        "id", "src", "at", "duration", "class", "alt", "lang", "dir", "size",
        "style", "overrides", "volume_envelope", "data-clip-locked", "data-asset-id",
    ):
        assert f'"{forbidden}"' not in copy_block, f"identity field must not be copied: {forbidden}"

    assert 'data-clip-attribute-copy="true"' in component
    for field in (
        "speed", "volume", "muted", "fade", "title",
        "data-film-grade", "data-film-keyframes",
    ):
        assert 'id={"fs-copy-field-" + field}' in component or f'id="fs-copy-field-{field}"' in component
    assert 'id="fs-copy-attributes"' in component
    assert 'id="fs-apply-attributes-selected"' in component
    assert 'id="fs-copy-attributes-feedback"' in component
    assert "已复制 " in component
    assert "属性没有变化" in component
    assert "整批已拒绝，未提交" in component
    assert "所在轨道已锁定；整批已拒绝，未提交。" in component
    assert "已锁定；整批已拒绝，未提交。" in component
    assert "commit(result.ops)" in component
    assert "export const summarizeClipAttributeTargets" in component
    assert 'data-clip-copy-field={field}' in component
    assert 'data-clip-copy-action="copy"' in component
    assert 'data-clip-apply-action="apply"' in component
    assert 'data-clip-copy-feedback="true"' in component
    assert 'data-clip-attribute-indicator="true"' in component
    assert 'data-clip-attribute-source={clipboardForProject.sourceId}' in component
    assert 'data-clip-attribute-fields={clipboardForProject.fields.join(",")}' in component
    assert 'data-clip-attribute-clear="true"' in component
    assert 'data-clip-attribute-targets={selectedTargetIds.length}' in component
    assert 'data-clip-attribute-compatible=' in component
    assert 'data-clip-attribute-incompatible=' in component
    assert "清除复制状态" in component
    # Batch copy/apply must reuse the exact-revision prepared commit path and never
    # the ID-rebasing inspector commit bridge.
    copy_start = component.index('className="fs-inspector-section fs-clip-attribute-copy"')
    copy_end = component.index('id="fs-apply-clip-inspector"', copy_start)
    copy_section = component[copy_start:copy_end]
    assert "const commit = window.filmStudioCommitPreparedClipOperations;" in copy_section
    assert "filmStudioCommitInspectorOperations" not in copy_section
    for token in (
        'tag === "video" || tag === "audio"',
        'tag === "video" || tag === "img"',
        'tag !== "audio" && tag !== "unmatched" && tag !== "gap"',
    ):
        assert token in component, f"missing compatibility guard: {token}"


def test_react_film_operation_contract_covers_the_supported_editor_operations():
    from pathlib import Path

    contract_path = Path("remotion_runtime/src/film-timeline-contract.ts")
    contract = contract_path.read_text(encoding="utf-8")
    for operation in (
        "set", "move", "trim", "split", "slip", "roll", "slide", "join",
        "remove", "ripple_delete", "insert", "insert_ripple", "track_add",
        "track_remove", "track", "element_set", "clip_lock",
    ):
        assert f'op: "{operation}"' in contract, f"TypeScript FilmOperation is missing {operation}"
    for field in ("src", "volume_envelope", "overrides", "sync-lock"):
        assert f'"{field}"' in contract, f"TypeScript FilmOperation is missing field {field}"

def test_clearing_canvas_selection_also_hides_the_legacy_outline():
    """The selection rectangle is outside React and must follow the store-owned selection."""
    root = Path(__file__).resolve().parents[1]
    studio = (root / "webui" / "static" / "js" / "film-studio.js").read_text(encoding="utf-8")

    render_start = studio.index("function render() {")
    broken_start = studio.index("function renderBrokenFilmState", render_start)
    render_body = studio[render_start:broken_start]
    assert "if(!S.selectedElement&&elementBox)elementBox.hidden=true;" in render_body

    broken_end = studio.index("async function filmStudioLoad", broken_start)
    broken_body = studio[broken_start:broken_end]
    assert "S.selectedElement=null;" in broken_body
    assert "var elementBox=$('fs-element-selection');if(elementBox)elementBox.hidden=true;" in broken_body

    stale_start = studio.index("window.filmStudioCommitCanvasElement=async function(operation,options)")
    stale_end = studio.index("window.filmStudioSaveSelectedElement=async function()", stale_start)
    stale_guard = studio[stale_start:stale_end]
    assert "var selectionBox=$('fs-element-selection');if(selectionBox)selectionBox.hidden=true;" in stale_guard


_HAB_HARNESS_TSX = """import {useEffect, useState} from "react";
import {createRoot} from "react-dom/client";
import HistoryAbCompareView from __COMPONENT_SPECIFIER__;

type HarnessProps = {
  projectId: string;
  apiBase?: string;
  initialVersionA?: string | null;
  initialVersionB?: string | null;
  initialTime?: number;
};

const harnessFetch: typeof fetch = (input, init) => {
  const impl = (window as any).__fetchImpl;
  if (typeof impl !== "function") {
    return Promise.reject(new Error("window.__fetchImpl is not installed"));
  }
  return impl(input, init);
};

function Harness() {
  const [props, setProps] = useState<HarnessProps>({projectId: "proj-alpha", apiBase: "/studio"});
  useEffect(() => {
    (window as any).__setHarnessProps = (next: Partial<HarnessProps>) => {
      setProps((prev) => ({...prev, ...next}));
    };
  }, []);
  return (
    <HistoryAbCompareView
      projectId={props.projectId}
      apiBase={props.apiBase}
      initialVersionA={props.initialVersionA}
      initialVersionB={props.initialVersionB}
      initialTime={props.initialTime}
      fetchImpl={harnessFetch}
    />
  );
}

createRoot(document.getElementById("root") as HTMLElement).render(<Harness />);
"""

_HAB_FETCH_STUB_JS = """() => {
  window.__pending = [];
  window.__fetchImpl = (input, init) => {
    init = init || {};
    const entry = {
      url: String(input),
      method: init.method || "GET",
      body: init.body ? JSON.parse(init.body) : null,
      aborted: false,
      settled: false,
      ignoreAbort: false,
    };
    const promise = new Promise((resolve, reject) => {
      entry.resolveJson = (status, payload) => {
        if (entry.settled) return false;
        entry.settled = true;
        resolve(new Response(JSON.stringify(payload), {
          status: status,
          headers: {"Content-Type": "application/json"},
        }));
        return true;
      };
      const signal = init.signal;
      if (signal) {
        const onAbort = () => {
          entry.aborted = true;
          if (entry.ignoreAbort || entry.settled) return;
          entry.settled = true;
          reject(new DOMException("The operation was aborted.", "AbortError"));
        };
        if (signal.aborted) onAbort();
        else signal.addEventListener("abort", onAbort, {once: true});
      }
    });
    window.__pending.push(entry);
    return promise;
  };
}"""

_HAB_VIEW_STATE_JS = """() => {
  const view = document.querySelector('[data-testid="history-ab-compare-view"]');
  const node = (testid) => document.querySelector(`[data-testid="${testid}"]`);
  const text = (testid) => {
    const el = node(testid);
    return el ? (el.textContent || "").trim() : null;
  };
  const attr = (testid, name) => {
    const el = node(testid);
    return el ? el.getAttribute(name) : null;
  };
  const value = (testid) => {
    const el = node(testid);
    return el ? el.value : null;
  };
  return {
    status: view ? view.getAttribute("data-history-ab-status") : null,
    statusText: text("history-ab-status"),
    errorText: text("history-ab-error"),
    baseImageSrc: attr("history-ab-base-image", "src"),
    targetImageSrc: attr("history-ab-target-image", "src"),
    baseProvenance: text("history-ab-base-provenance"),
    targetProvenance: text("history-ab-target-provenance"),
    basePanel: text("history-ab-base-panel"),
    targetPanel: text("history-ab-target-panel"),
    versionA: value("history-ab-version-a"),
    versionB: value("history-ab-version-b"),
    timeValue: value("history-ab-time"),
  };
}"""


def _hab_tiny_png_data_url(rgb):
    def chunk(tag, payload):
        return (
            struct.pack(">I", len(payload))
            + tag
            + payload
            + struct.pack(">I", zlib.crc32(tag + payload) & 0xFFFFFFFF)
        )

    header = struct.pack(">IIBBBBB", 1, 1, 8, 2, 0, 0, 0)
    pixels = zlib.compress(b"\x00" + bytes(rgb))
    png = (
        b"\x89PNG\r\n\x1a\n"
        + chunk(b"IHDR", header)
        + chunk(b"IDAT", pixels)
        + chunk(b"IEND", b"")
    )
    return "data:image/png;base64," + base64.b64encode(png).decode("ascii")


def _hab_versions_payload():
    return {
        "ok": True,
        "versions": [
            {"version_id": "ver-a", "label": "original", "is_head": False},
            {"version_id": "ver-b", "label": "edited", "is_head": False},
            {"version_id": "ver-c", "label": "latest", "is_head": True},
        ],
    }


def _hab_compare_payload(version_a, version_b, time_seconds, image_a, image_b):
    sha_a = hashlib.sha256(f"base:{version_a}:{time_seconds}:{image_a}".encode("utf-8")).hexdigest()
    sha_b = hashlib.sha256(f"target:{version_b}:{time_seconds}:{image_b}".encode("utf-8")).hexdigest()

    def side(version_id, image, digest, clip_id):
        return {
            "version_id": version_id,
            "status": "READY",
            "revision": f"rev-{version_id}",
            "source": "history_snapshot",
            "provenance": "history_snapshot",
            "time": time_seconds,
            "active_clips": [{"clip_id": clip_id, "kind": "video", "title": clip_id}],
            "resource_snapshot": {
                "project_id": "proj-alpha",
                "version_id": version_id,
                "resources": [{"src": f"media/{clip_id}.mp4"}],
            },
            "image": {
                "mime_type": "image/png",
                "sha256": digest,
                "byte_length": len(base64.b64decode(image.split(",", 1)[1])),
                "data_url": image,
            },
        }

    payload = {
        "ok": True,
        "project_id": "proj-alpha",
        "status": "COMPARABLE",
        "comparable": True,
        "time_seconds": time_seconds,
        "reasons": [],
        "mapping": [],
        "images": {
            "schema": "history-ab-images/v1",
            "status": "READY",
            "time_seconds": time_seconds,
            "base": side(version_a, image_a, sha_a, "clip-base"),
            "target": side(version_b, image_b, sha_b, "clip-target"),
        },
    }
    return payload, sha_a, sha_b


def _hab_build_bundle(tmp_path, root):
    studio_ui = root / "studio_ui"
    esbuild_main = studio_ui / "node_modules" / "esbuild" / "lib" / "main.js"
    node = shutil.which("node")
    if not node or not esbuild_main.is_file():
        pytest.skip(
            "HistoryAbCompareView real-browser regression needs Node and studio_ui/node_modules "
            "(run npm ci in studio_ui); skipped where the JS toolchain is not installed"
        )
    # Bundle a byte-identical copy next to the harness so every bare import
    # ("react", "react-dom/client") resolves from studio_ui/node_modules. Importing
    # the component from remotion_runtime/src would resolve remotion_runtime's own
    # node_modules/react when present (e.g. after the Studio gate's remotion npm
    # install), yielding two React copies and an "Invalid Hook Call" render failure.
    component = tmp_path / "HistoryAbCompareView.tsx"
    shutil.copyfile(root / "remotion_runtime" / "src" / "HistoryAbCompareView.tsx", component)
    harness = tmp_path / "history-ab-harness.tsx"
    harness.write_text(
        _HAB_HARNESS_TSX.replace("__COMPONENT_SPECIFIER__", json.dumps("./HistoryAbCompareView.tsx")),
        encoding="utf-8",
    )
    outfile = tmp_path / "history-ab-harness.js"
    build_script = tmp_path / "history-ab-build.mjs"
    build_script.write_text(
        "import {build} from " + json.dumps(esbuild_main.as_uri()) + ";\n"
        "await build({\n"
        "  entryPoints: [" + json.dumps(harness.as_posix()) + "],\n"
        "  bundle: true,\n"
        "  format: 'iife',\n"
        "  platform: 'browser',\n"
        "  target: 'es2022',\n"
        "  jsx: 'automatic',\n"
        "  nodePaths: [" + json.dumps((studio_ui / "node_modules").as_posix()) + "],\n"
        "  outfile: " + json.dumps(outfile.as_posix()) + ",\n"
        "});\n",
        encoding="utf-8",
    )
    result = subprocess.run(
        [node, str(build_script)],
        cwd=str(tmp_path),
        capture_output=True,
        text=True,
        timeout=120,
    )
    assert result.returncode == 0, {"stdout": result.stdout, "stderr": result.stderr}
    return outfile.read_text(encoding="utf-8")


def _hab_pending_requests(page):
    return page.evaluate(
        """() => (window.__pending || []).map((entry, index) => ({
          index: index,
          url: entry.url,
          method: entry.method,
          body: entry.body,
          aborted: entry.aborted,
          settled: entry.settled,
        }))"""
    )


def _hab_wait_for_count(page, method, count, timeout=5000):
    page.wait_for_function(
        """({method, count}) => (window.__pending || []).filter((entry) => entry.method === method).length >= count""",
        arg={"method": method, "count": count},
        timeout=timeout,
    )
    matches = [entry for entry in _hab_pending_requests(page) if entry["method"] == method]
    assert matches, {"method": method, "count": count}
    return matches[-1]


def _hab_resolve_request(page, index, payload, status=200):
    resolved = page.evaluate(
        """({index, status, payload}) => window.__pending[index].resolveJson(status, payload)""",
        {"index": index, "status": status, "payload": payload},
    )
    assert resolved is True, {"index": index, "status": status}


def _hab_view_state(page):
    return page.evaluate(_HAB_VIEW_STATE_JS)


def _hab_assert_idle(page, label):
    state = _hab_view_state(page)
    assert state["status"] == "idle", {"label": label, "state": state}
    assert state["baseImageSrc"] is None and state["targetImageSrc"] is None, {"label": label, "state": state}
    assert state["baseProvenance"] is None and state["targetProvenance"] is None, {"label": label, "state": state}
    assert state["basePanel"] is None and state["targetPanel"] is None, {"label": label, "state": state}
    assert state["errorText"] is None, {"label": label, "state": state}
    assert "尚未比较" in (state["statusText"] or ""), {"label": label, "state": state}
    assert "映射" not in (state["statusText"] or ""), {"label": label, "state": state}
    return state


def _hab_wait_versions_loaded(page, timeout=5000):
    page.wait_for_function(
        """() => {
          const values = Array.from(document.querySelectorAll('[data-testid="history-ab-version-a"] option'))
            .map((option) => option.value);
          return values.includes("ver-a") && values.includes("ver-b") && values.includes("ver-c");
        }""",
        timeout=timeout,
    )


def _hab_submit_compare(page, version_a, version_b, time_text, project_id="proj-alpha"):
    page.select_option('[data-testid="history-ab-version-a"]', value=version_a)
    page.select_option('[data-testid="history-ab-version-b"]', value=version_b)
    page.fill('[data-testid="history-ab-time"]', time_text)
    posts_before = len([entry for entry in _hab_pending_requests(page) if entry["method"] == "POST"])
    page.click('[data-testid="history-ab-submit"]')
    post = _hab_wait_for_count(page, "POST", posts_before + 1)
    assert post["url"].endswith("/api/editor/film/history/compare"), post
    assert post["body"] == {
        "project_id": project_id,
        "version_a": version_a,
        "version_b": version_b,
        "time": float(time_text),
    }, post
    return post


def _hab_wait_result(page, timeout=5000):
    page.wait_for_function(
        """() => document.querySelector('[data-testid="history-ab-compare-view"]')
          ?.getAttribute("data-history-ab-status") === "result" """,
        timeout=timeout,
    )
    return _hab_view_state(page)


def _hab_assert_ready_result(state, version_a, version_b, image_a, image_b, sha_a, sha_b,
                             time_seconds, label):
    assert state["status"] == "result", {"label": label, "state": state}
    assert state["errorText"] is None, {"label": label, "state": state}
    assert state["baseImageSrc"] == image_a, {"label": label, "state": state}
    assert state["targetImageSrc"] == image_b, {"label": label, "state": state}
    base_provenance = state["baseProvenance"] or ""
    target_provenance = state["targetProvenance"] or ""
    assert f"version: {version_a}" in base_provenance, {"label": label, "state": state}
    assert f"revision: rev-{version_a}" in base_provenance, {"label": label, "state": state}
    assert "source: history_snapshot" in base_provenance, {"label": label, "state": state}
    assert f"sha256: {sha_a[:12]}" in base_provenance, {"label": label, "state": state}
    assert "status: READY" in base_provenance, {"label": label, "state": state}
    assert f"version: {version_b}" in target_provenance, {"label": label, "state": state}
    assert f"revision: rev-{version_b}" in target_provenance, {"label": label, "state": state}
    assert "source: history_snapshot" in target_provenance, {"label": label, "state": state}
    assert f"sha256: {sha_b[:12]}" in target_provenance, {"label": label, "state": state}
    assert "status: READY" in target_provenance, {"label": label, "state": state}
    assert "clip-base" in (state["basePanel"] or ""), {"label": label, "state": state}
    assert "clip-target" in (state["targetPanel"] or ""), {"label": label, "state": state}
    assert "映射：COMPARABLE" in (state["statusText"] or ""), {"label": label, "state": state}
    assert "images：READY" in (state["statusText"] or ""), {"label": label, "state": state}
    assert f"time={time_seconds}s" in (state["statusText"] or ""), {"label": label, "state": state}


def _hab_show_and_assert_result(page, version_a, version_b, time_text, image_a, image_b, label,
                                project_id="proj-alpha"):
    time_seconds = float(time_text) if "." in time_text else int(time_text)
    payload, sha_a, sha_b = _hab_compare_payload(version_a, version_b, time_seconds, image_a, image_b)
    post = _hab_submit_compare(page, version_a, version_b, time_text, project_id=project_id)
    assert _hab_view_state(page)["status"] == "loading", label
    _hab_resolve_request(page, post["index"], payload)
    state = _hab_wait_result(page)
    _hab_assert_ready_result(
        state, version_a, version_b, image_a, image_b, sha_a, sha_b, time_seconds, label
    )
    return post


def test_history_ab_compare_view_invalidates_stale_state_in_real_browser(tmp_path):
    """Real Chromium regression: A/B compare state is invalidated by any selection/prop/context change."""
    from playwright.sync_api import sync_playwright

    root = Path(__file__).resolve().parents[1]
    bundle = _hab_build_bundle(tmp_path, root)
    versions_payload = _hab_versions_payload()
    png_red = _hab_tiny_png_data_url((255, 0, 0))
    png_blue = _hab_tiny_png_data_url((0, 0, 255))
    png_green = _hab_tiny_png_data_url((0, 255, 0))
    png_yellow = _hab_tiny_png_data_url((255, 255, 0))
    png_cyan = _hab_tiny_png_data_url((0, 255, 255))
    png_magenta = _hab_tiny_png_data_url((255, 0, 255))
    png_white = _hab_tiny_png_data_url((255, 255, 255))
    png_gray = _hab_tiny_png_data_url((128, 128, 128))
    png_orange = _hab_tiny_png_data_url((255, 128, 0))
    png_purple = _hab_tiny_png_data_url((128, 0, 128))
    png_teal = _hab_tiny_png_data_url((0, 128, 128))

    page_errors = []
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(headless=True)
        try:
            page = browser.new_page()
            page.on("pageerror", lambda error: page_errors.append(str(error)))
            page.set_content("<!doctype html><html><body><div id='root'></div></body></html>")
            page.evaluate(_HAB_FETCH_STUB_JS)
            page.add_script_tag(content=bundle)
            page.wait_for_selector('[data-testid="history-ab-compare-view"]')
            page.wait_for_function("() => typeof window.__setHarnessProps === 'function'")

            # (1) load two versions through the versions API and show a compare result.
            versions_get = _hab_wait_for_count(page, "GET", 1)
            assert versions_get["url"] == "/studio/api/editor/film/history/versions?project_id=proj-alpha", versions_get
            _hab_resolve_request(page, versions_get["index"], versions_payload)
            _hab_wait_versions_loaded(page)
            _hab_assert_idle(page, "initial state")

            _hab_show_and_assert_result(
                page, "ver-a", "ver-b", "1.5", png_red, png_blue, "initial compare result"
            )

            # (2) changing version A clears old images/provenance/result immediately.
            page.select_option('[data-testid="history-ab-version-a"]', value="ver-c")
            state = _hab_assert_idle(page, "version A change after result")
            assert state["versionA"] == "ver-c", state

            # (3) changing version B after a fresh result clears it the same way.
            _hab_show_and_assert_result(
                page, "ver-a", "ver-c", "2", png_green, png_yellow, "fresh result before version B change"
            )
            page.select_option('[data-testid="history-ab-version-b"]', value="ver-b")
            state = _hab_assert_idle(page, "version B change after result")
            assert state["versionB"] == "ver-b", state

            # (4) changing compare time after a fresh result clears it the same way.
            _hab_show_and_assert_result(
                page, "ver-a", "ver-b", "3", png_cyan, png_magenta, "fresh result before time change"
            )
            page.fill('[data-testid="history-ab-time"]', "4")
            state = _hab_assert_idle(page, "compare time change after result")
            assert state["timeValue"] == "4", state

            # (5) in-flight compare requests are aborted and late responses cannot update state.
            stale_payload, _, _ = _hab_compare_payload("ver-a", "ver-b", 4, png_white, png_gray)
            page.select_option('[data-testid="history-ab-version-a"]', value="ver-a")
            page.select_option('[data-testid="history-ab-version-b"]', value="ver-b")
            page.fill('[data-testid="history-ab-time"]', "4")
            inflight_a = _hab_submit_compare(page, "ver-a", "ver-b", "4")
            assert _hab_view_state(page)["status"] == "loading"
            page.evaluate("(index) => { window.__pending[index].ignoreAbort = true; }", inflight_a["index"])
            page.select_option('[data-testid="history-ab-version-a"]', value="ver-c")
            state = _hab_assert_idle(page, "in-flight change A")
            assert state["versionA"] == "ver-c", state
            inflight_a_state = next(e for e in _hab_pending_requests(page) if e["index"] == inflight_a["index"])
            assert inflight_a_state["aborted"] is True, inflight_a_state
            _hab_resolve_request(page, inflight_a["index"], stale_payload)
            page.wait_for_timeout(100)
            _hab_assert_idle(page, "late stale response after in-flight change A")

            inflight_b = _hab_submit_compare(page, "ver-c", "ver-b", "4")
            assert _hab_view_state(page)["status"] == "loading"
            page.evaluate("(index) => { window.__pending[index].ignoreAbort = true; }", inflight_b["index"])
            page.select_option('[data-testid="history-ab-version-b"]', value="ver-a")
            state = _hab_assert_idle(page, "in-flight change B")
            assert state["versionB"] == "ver-a", state
            inflight_b_state = next(e for e in _hab_pending_requests(page) if e["index"] == inflight_b["index"])
            assert inflight_b_state["aborted"] is True, inflight_b_state
            _hab_resolve_request(page, inflight_b["index"], stale_payload)
            page.wait_for_timeout(100)
            _hab_assert_idle(page, "late stale response after in-flight change B")

            inflight_time = _hab_submit_compare(page, "ver-c", "ver-a", "4")
            assert _hab_view_state(page)["status"] == "loading"
            page.evaluate("(index) => { window.__pending[index].ignoreAbort = true; }", inflight_time["index"])
            page.fill('[data-testid="history-ab-time"]', "5")
            state = _hab_assert_idle(page, "in-flight change time")
            assert state["timeValue"] == "5", state
            inflight_time_state = next(e for e in _hab_pending_requests(page) if e["index"] == inflight_time["index"])
            assert inflight_time_state["aborted"] is True, inflight_time_state
            _hab_resolve_request(page, inflight_time["index"], stale_payload)
            page.wait_for_timeout(100)
            _hab_assert_idle(page, "late stale response after in-flight change time")

            # (6) only a new compare shows matching new images/provenance; an older in-flight
            # response resolving after the newer result must not overwrite it.
            old_payload, _, _ = _hab_compare_payload("ver-c", "ver-a", 5, png_purple, png_teal)
            old_post = _hab_submit_compare(page, "ver-c", "ver-a", "5")
            page.evaluate("(index) => { window.__pending[index].ignoreAbort = true; }", old_post["index"])
            page.select_option('[data-testid="history-ab-version-a"]', value="ver-b")
            _hab_assert_idle(page, "change A before newer compare")
            new_payload, new_sha_a, new_sha_b = _hab_compare_payload(
                "ver-b", "ver-a", 5, png_red, png_green
            )
            new_post = _hab_submit_compare(page, "ver-b", "ver-a", "5")
            assert _hab_view_state(page)["status"] == "loading"
            _hab_resolve_request(page, new_post["index"], new_payload)
            state = _hab_wait_result(page)
            _hab_assert_ready_result(
                state, "ver-b", "ver-a", png_red, png_green, new_sha_a, new_sha_b, 5,
                "newer compare result",
            )
            old_post_state = next(e for e in _hab_pending_requests(page) if e["index"] == old_post["index"])
            assert old_post_state["aborted"] is True, old_post_state
            _hab_resolve_request(page, old_post["index"], old_payload)
            page.wait_for_timeout(100)
            state = _hab_view_state(page)
            _hab_assert_ready_result(
                state, "ver-b", "ver-a", png_red, png_green, new_sha_a, new_sha_b, 5,
                "old in-flight response must not overwrite newer result",
            )

            # (7) parent initialVersionA / initialVersionB / initialTime prop changes clear old results.
            page.evaluate("() => window.__setHarnessProps({initialVersionA: 'ver-c'})")
            page.wait_for_function(
                """() => document.querySelector('[data-testid="history-ab-compare-view"]')
                    ?.getAttribute("data-history-ab-status") === "idle"
                  && document.querySelector('[data-testid="history-ab-version-a"]')?.value === "ver-c" """,
                timeout=5000,
            )
            _hab_assert_idle(page, "initialVersionA prop change")

            _hab_show_and_assert_result(
                page, "ver-c", "ver-a", "6", png_blue, png_yellow, "fresh result before initialVersionB prop change"
            )
            page.evaluate("() => window.__setHarnessProps({initialVersionB: 'ver-b'})")
            page.wait_for_function(
                """() => document.querySelector('[data-testid="history-ab-compare-view"]')
                    ?.getAttribute("data-history-ab-status") === "idle"
                  && document.querySelector('[data-testid="history-ab-version-b"]')?.value === "ver-b" """,
                timeout=5000,
            )
            _hab_assert_idle(page, "initialVersionB prop change")

            _hab_show_and_assert_result(
                page, "ver-c", "ver-b", "6", png_cyan, png_magenta, "fresh result before initialTime prop change"
            )
            page.evaluate("() => window.__setHarnessProps({initialTime: 7})")
            page.wait_for_function(
                """() => document.querySelector('[data-testid="history-ab-compare-view"]')
                    ?.getAttribute("data-history-ab-status") === "idle"
                  && document.querySelector('[data-testid="history-ab-time"]')?.value === "7" """,
                timeout=5000,
            )
            state = _hab_assert_idle(page, "initialTime prop change")
            assert state["timeValue"] == "7", state

            # parent projectId and apiBase changes also clear old results (and refetch versions).
            _hab_show_and_assert_result(
                page, "ver-c", "ver-b", "7", png_white, png_gray, "fresh result before projectId change"
            )
            gets_before = len([e for e in _hab_pending_requests(page) if e["method"] == "GET"])
            page.evaluate("() => window.__setHarnessProps({projectId: 'proj-beta'})")
            project_get = _hab_wait_for_count(page, "GET", gets_before + 1)
            assert project_get["url"] == "/studio/api/editor/film/history/versions?project_id=proj-beta", project_get
            _hab_assert_idle(page, "projectId change")
            _hab_resolve_request(page, project_get["index"], versions_payload)
            _hab_wait_versions_loaded(page)
            _hab_assert_idle(page, "projectId change after versions reload")

            _hab_show_and_assert_result(
                page, "ver-c", "ver-b", "7", png_orange, png_purple, "fresh result before apiBase change",
                project_id="proj-beta",
            )
            gets_before = len([e for e in _hab_pending_requests(page) if e["method"] == "GET"])
            page.evaluate("() => window.__setHarnessProps({apiBase: '/studio-v2'})")
            base_get = _hab_wait_for_count(page, "GET", gets_before + 1)
            assert base_get["url"] == "/studio-v2/api/editor/film/history/versions?project_id=proj-beta", base_get
            _hab_assert_idle(page, "apiBase change")
            _hab_resolve_request(page, base_get["index"], versions_payload)
            _hab_wait_versions_loaded(page)
            _hab_assert_idle(page, "apiBase change after versions reload")

            # (8) zero pageerror events for the whole flow.
            assert page_errors == [], page_errors
        finally:
            browser.close()

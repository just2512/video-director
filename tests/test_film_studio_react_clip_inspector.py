"""React 19 clip inspector ownership contract."""
from pathlib import Path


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

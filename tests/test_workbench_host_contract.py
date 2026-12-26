"""B6 phase 2 Workbench Host static contract.

The built-in Host must live inside the existing single React root/portals, map
only the fixed built-in entrypoints to existing Studio surfaces, never load
dynamic code, and never write film.html or create a second store.
"""
from __future__ import annotations

import json
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def _text(rel: str) -> str:
    return (ROOT / rel).read_text(encoding="utf-8")


def test_workbench_host_slot_lives_inside_existing_side_inspector():
    index = _text("webui/static/index.html")
    assert 'id="fs-side-inspector" role="region" aria-label="属性检查器"' in index
    inspector_start = index.index('id="fs-side-inspector" role="region"')
    slot = index.index('id="fs-react-workbench-host"')
    clip_inspector = index.index('id="fs-inspector"')
    assert inspector_start < slot < clip_inspector
    assert index.count('id="fs-react-root"') == 1


def test_studio_owner_keeps_single_root_and_mounts_workbench_via_portal():
    component = _text("remotion_runtime/src/StudioCanvasInspector.tsx")
    assert component.count("createRoot(") == 1
    assert "createRoot(mount)" in component
    assert "./WorkbenchHost" in component
    assert '"fs-react-workbench-host"' in component
    assert "<WorkbenchHost" in component
    assert "<WorkbenchGatesProvider value={workbenchGates}>" in component
    assert '<WorkbenchGate workbench="color"' in component
    assert '<WorkbenchGate workbench="history"' in component
    assert 'useWorkbenchPlugins(timelineProjectId)' in component
    # The existing static single-root contracts keep their exact markers.
    assert "<StudioClipInspectorPanel />" in component
    assert 'useFilmStoreField("playhead")' not in component.split(
        "const StudioReactOwner: React.FC = () => {", 1
    )[1].split("function renderStudioReactOwner", 1)[0]


def test_workbench_host_maps_only_fixed_builtin_entrypoints_and_never_executes_manifest_code():
    host = _text("remotion_runtime/src/WorkbenchHost.tsx")
    assert host.count('"studio/workbenches/') == 4
    assert "BUILTIN_WORKBENCH_ADAPTERS" in host
    assert "/api/editor/film/plugins" in host
    assert "encodeURIComponent" in host
    assert "AbortController" in host
    assert "generation" in host
    for forbidden in ("import(", "eval(", "new Function", "innerHTML", "document.write"):
        assert forbidden not in host, forbidden
    assert "createRoot" not in host
    assert "new FilmStore" not in host
    builtin_dir = ROOT / "video_director" / "plugin_host" / "builtin"
    manifests = [
        json.loads(path.read_text(encoding="utf-8"))
        for path in sorted(builtin_dir.glob("*.json"))
    ]
    assert len(manifests) == 4
    for manifest in manifests:
        assert manifest["entrypoint"] in host, manifest["entrypoint"]
        assert manifest["id"] in host, manifest["id"]


def test_film_store_remains_single_and_unaware_of_workbench_host():
    store = _text("remotion_runtime/src/film-store.ts")
    assert store.count("new FilmStore()") == 1
    assert "workbench" not in store.lower()
    assert "plugin" not in store.lower()


def test_screening_gate_hides_only_legacy_screening_entrypoints_via_css():
    css = _text("webui/static/css/film-studio.css")
    for selector in ("#fs-filmstrip", "#fs-review-toolbar", "#fs-review-overlay"):
        assert selector in css
    assert '[data-workbench-screening="disabled"]' in css

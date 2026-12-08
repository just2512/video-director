"""Regression tests for semantic material matching + all-uploaded-video utilization."""

from video_director.models import AssetRef, LayerType
from video_director.planner import ContentMatchPlanner


def _scenes():
    # start 从 0 起算（对齐 narration.py 生产链路的 cursor=0；原 fixture
    # range(1,6) 使首场景 start=4.0，违反 CompositionIR 校验器
    # 「IR 首场景起点必须为 0」→ CI 真实失败于 planner.py:201）。
    return [
        {"id": f"S{i:02d}", "start": float(i * 4), "duration": 4.0, "text": f"场景{i}"}
        for i in range(0, 5)
    ]


def _assets():
    return {
        f"v{i}": AssetRef(
            id=f"v{i}", type="video", file=f"/tmp/clip{i}.mp4", duration=4.0
        )
        for i in range(0, 8)
    }


def test_content_match_preferred_asset_stays_first_when_all_videos_are_used():
    assets = _assets()
    scenes = _scenes()
    preferred = {f"S{i:02d}": f"v{i}" for i in range(0, 5)}

    ir = ContentMatchPlanner(preferred).plan(
        scenes=scenes,
        assets=assets,
        asset_order=list(assets.keys()),
        width=1080,
        height=1920,
        fps=30,
    )

    assert len(ir.scenes) == 5
    for sc in ir.scenes:
        assert sc.layers, sc.id
        assert sc.layers[0].asset_id == preferred[sc.id]

    used = {layer.asset_id for sc in ir.scenes for layer in sc.layers}
    assert used == set(assets)


def test_ghost_assignment_becomes_unmatched_instead_of_sequence_fallback():
    """A stale assignment must not select the first unrelated asset by file order."""
    assets = _assets()
    scenes = _scenes()
    preferred = {f"S{i:02d}": f"v{i}" for i in range(0, 5)}
    preferred["S00"] = "v99"

    ir = ContentMatchPlanner(preferred).plan(
        scenes=scenes,
        assets=assets,
        asset_order=list(assets.keys()),
        width=1080,
        height=1920,
        fps=30,
    )

    assert len(ir.scenes) == 5
    unmatched = ir.scenes[0].layers
    assert len(unmatched) == 1
    assert unmatched[0].type == LayerType.unmatched
    assert unmatched[0].asset_id is None
    assert unmatched[0].text == scenes[0]["text"]
    assert unmatched[0].unmatched_reason == "NO_CANDIDATE"

    for sc in ir.scenes[1:]:
        assert sc.layers[0].asset_id == preferred[sc.id]
        assert all(layer.asset_id in assets for layer in sc.layers)



def test_empty_assignments_materialize_every_scene_as_unmatched():
    assets = _assets()
    scenes = _scenes()

    ir = ContentMatchPlanner({}).plan(
        scenes=scenes,
        assets=assets,
        asset_order=list(assets.keys()),
        width=1080,
        height=1920,
        fps=30,
    )

    assert len(ir.scenes) == len(scenes)
    for source, scene in zip(scenes, ir.scenes):
        assert len(scene.layers) == 1
        layer = scene.layers[0]
        assert layer.type == LayerType.unmatched
        assert layer.asset_id is None
        assert layer.text == source["text"]
        assert layer.duration == source["duration"]

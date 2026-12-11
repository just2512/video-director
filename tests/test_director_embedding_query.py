from video_director.director_agent import _embedding_query_from_scene_plan


def test_embedding_query_prefers_selected_candidate_visual_intent():
    assert _embedding_query_from_scene_plan({
        "visual_intent": "主分镜的画面意图",
        "selected_candidate_id": "broll",
        "candidates": [
            {"id": "direct", "visual_intent": "人物讲述"},
            {"id": "broll", "visual_intent": "咖啡液体缓慢流入杯中的微距特写"},
        ],
    }) == "咖啡液体缓慢流入杯中的微距特写"


def test_embedding_query_falls_back_to_scene_visual_intent_when_candidate_has_none():
    assert _embedding_query_from_scene_plan({
        "visual_intent": "人物在厨房中准备咖啡的中景画面",
        "selected_candidate_id": "broll",
        "candidates": [{"id": "broll", "visual_intent": ""}],
    }) == "人物在厨房中准备咖啡的中景画面"


def test_embedding_query_is_empty_when_scene_plan_has_no_visual_intent():
    assert _embedding_query_from_scene_plan({
        "selected_candidate_id": "missing",
        "candidates": [{"id": "other", "visual_intent": "不应被选中"}],
    }) == ""

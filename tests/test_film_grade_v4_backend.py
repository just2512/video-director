"""Grade v4 backend: document normalization, payload LUT chain and closure refs."""
from __future__ import annotations

import hashlib
import io
import json
from pathlib import Path

import pytest
from PIL import Image

from video_director import film_document as fd
from video_director import film_grade_chain as fg
from video_director.film_dependency_closure import compute_dependency_closure

FILM = '''<!doctype html>
<html><head><meta charset="utf-8"><meta name="viewport" content="width=160,height=90"></head>
<body>
<section id="image-track" data-label="image">
<img id="i1" src="img/p.png#t=0,2" at="0"{grade}></section>
</body></html>'''

V1_GOLDEN = (
    '{"basic":{"contrast":1.0,"exposure_ev":0.5,"saturation":1.2,'
    '"temperature_shift":0.0,"tint_shift":0.0},"lut":null,'
    '"space":"rec709","version":1}'
)
V1_GOLDEN_SHA256 = "5c858e5c569229afca9f8eb5512157a29139bffa924130ec40764f2bf73e595b"
V1_LUT_GOLDEN = (
    '{"basic":{"contrast":1.25,"exposure_ev":0.0,"saturation":1.0,'
    '"temperature_shift":0.0,"tint_shift":0.0},'
    '"lut":{"asset_id":"lut-look","strength":0.75},"space":"rec709","version":1}'
)
V1_LUT_GOLDEN_SHA256 = "97b4ef55ecb31dc8f6b94bbfdbc78e01ff86d85d2ebedf90914bf3c790bc62eb"
V2_GOLDEN = (
    '{"basic":{"blacks":0.0,"contrast":1.0,"exposure_ev":0.0,"highlights":0.0,'
    '"saturation":1.0,"shadows":0.0,"temperature_shift":0.0,"tint_shift":0.0,'
    '"vibrance":25.0,"whites":0.0},"exposure_domain":"display","lut":null,'
    '"space":"rec709","version":2}'
)
V2_GOLDEN_SHA256 = "8157aaf5dc6bcc5afd43fadda7d48957772d0df20195e16730c78878519c3da5"

LUT_A = "LUT_1D_SIZE 2\n1 1 1\n0 0 0\n"
LUT_B = "LUT_1D_SIZE 2\n0 0 0\n1 1 1\n"


def _v4_base(**overrides) -> dict:
    grade = {
        "version": 4,
        "space": "rec709",
        "exposure_domain": "display",
        "basic": dict(fg.BASIC_DEFAULTS),
        "wheels": {name: dict(values) for name, values in fg.WHEEL_DEFAULTS.items()},
        "curves": {name: [[0.0, 0.0], [1.0, 1.0]] for name in fg.CURVE_NAMES},
        "hsl": {
            band: {"hue": 0.0, "saturation": 0.0, "lightness": 0.0}
            for band in fg.HSL_BANDS
        },
        "luts": [],
    }
    grade.update(overrides)
    return grade


def _v4_chain(*entries) -> dict:
    return _v4_base(luts=[
        {"asset_id": asset_id, **({"strength": strength} if strength is not None else {})}
        for asset_id, strength in entries
    ])


def _sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _make_project(tmp_path, monkeypatch, project_id: str = "grade-v4-project"):
    storage = tmp_path / "composer"
    monkeypatch.setenv("VIDEO_DIRECTOR_STORAGE_ROOT", str(storage))
    project = storage / project_id
    (project / "img").mkdir(parents=True)
    (project / "assets" / "luts").mkdir(parents=True)
    buffer = io.BytesIO()
    Image.new("RGB", (8, 8), (128, 64, 32)).save(buffer, format="PNG")
    (project / "img" / "p.png").write_bytes(buffer.getvalue())
    return storage, project


def _manifest(project: Path, entries: list[dict]) -> None:
    (project / "assets" / "manifest.json").write_text(
        json.dumps(entries, ensure_ascii=False), encoding="utf-8")


def _write_luts(project: Path) -> dict[str, str]:
    (project / "assets" / "luts" / "a.cube").write_bytes(LUT_A.encode("utf-8"))
    (project / "assets" / "luts" / "b.cube").write_bytes(LUT_B.encode("utf-8"))
    return {"lut-a": _sha(LUT_A.encode("utf-8")), "lut-b": _sha(LUT_B.encode("utf-8"))}


# --- _normalize_grade v4 contract dispatch ---


def test_v4_normalize_dict_string_neutral_and_roundtrip():
    grade = _v4_chain(("lut-a", 0.5), ("lut-b", None))
    canonical = fd._normalize_grade(grade)
    parsed = json.loads(canonical)
    assert parsed["version"] == 4
    assert parsed["space"] == "rec709"
    assert parsed["exposure_domain"] == "display"
    assert parsed["luts"] == [
        {"asset_id": "lut-a", "strength": 0.5},
        {"asset_id": "lut-b", "strength": 1.0},
    ]
    assert fd._normalize_grade(canonical) == canonical
    assert fd._normalize_grade(json.dumps(grade)) == canonical

    # Zero-strength entries are validated then dropped; repeated ids keep order.
    dropped = fd._normalize_grade(_v4_chain(
        ("lut-a", 0.0), ("lut-b", 0.25), ("lut-a", 0.25)))
    assert json.loads(dropped)["luts"] == [
        {"asset_id": "lut-b", "strength": 0.25},
        {"asset_id": "lut-a", "strength": 0.25},
    ]

    # Neutral base + no effective LUT collapses to None; a non-neutral base
    # without LUTs stays explicit version 4.
    assert fd._normalize_grade(_v4_base()) is None
    assert fd._normalize_grade(_v4_chain(("lut-a", 0.0))) is None
    non_neutral = _v4_base(basic={**fg.BASIC_DEFAULTS, "exposure_ev": 0.25})
    kept = json.loads(fd._normalize_grade(non_neutral))
    assert kept["version"] == 4 and kept["luts"] == []
    assert kept["basic"]["exposure_ev"] == 0.25


def test_v4_normalize_error_mapping():
    def invalid(value, code="INVALID_FILM_GRADE"):
        with pytest.raises(fd.FilmError) as raised:
            fd._normalize_grade(value)
        assert raised.value.code == code
        assert raised.value.status == 422

    invalid(_v4_base(luts=None))
    invalid(_v4_base(luts={}))
    invalid(_v4_base(luts=[{"asset_id": "x"}] * 5))
    invalid(_v4_base(luts=[{"asset_id": "bad/id"}]))
    invalid(_v4_base(luts=[{"asset_id": "lut-a", "strength": True}]))
    invalid(_v4_base(luts=[{"asset_id": "lut-a", "strength": 1.5}]))
    invalid(_v4_base(luts=[{"asset_id": "lut-a", "extra": 1}]))
    invalid(_v4_base(luts=[{"asset_id": "lut-a"}], extra=1))
    missing = _v4_base()
    missing.pop("luts")
    invalid(missing)
    invalid(_v4_base(version=4.0))
    invalid(_v4_base(version=True))

    oversized = json.dumps(_v4_chain(("lut-a", 1.0)))
    oversized = oversized + " " * (fg.MAX_GRADE_CHAIN_LENGTH + 1 - len(oversized))
    invalid(oversized, code="FIELD_TOO_LARGE")
    at_limit = json.dumps(_v4_chain(("lut-a", 1.0)))
    at_limit = at_limit + " " * (fg.MAX_GRADE_CHAIN_LENGTH - len(at_limit))
    assert len(at_limit) == fg.MAX_GRADE_CHAIN_LENGTH
    assert json.loads(fd._normalize_grade(at_limit))["version"] == 4


def test_v1_v2_v3_golden_behavior_unchanged():
    canonical_v1 = fd._normalize_grade(
        {"version": 1, "basic": {"exposure_ev": 0.5, "saturation": 1.2}})
    assert canonical_v1 == V1_GOLDEN
    assert hashlib.sha256(canonical_v1.encode("utf-8")).hexdigest() == V1_GOLDEN_SHA256

    with_lut = fd._normalize_grade({
        "version": 1, "basic": {"contrast": 1.25},
        "lut": {"asset_id": "lut-look", "strength": 0.75},
    })
    assert with_lut == V1_LUT_GOLDEN
    assert hashlib.sha256(with_lut.encode("utf-8")).hexdigest() == V1_LUT_GOLDEN_SHA256

    basic = {**fg.BASIC_DEFAULTS, "vibrance": 25.0}
    canonical_v2 = fd._normalize_grade({
        "version": 2, "space": "rec709", "exposure_domain": "display",
        "basic": basic, "lut": None,
    })
    assert canonical_v2 == V2_GOLDEN
    assert hashlib.sha256(canonical_v2.encode("utf-8")).hexdigest() == V2_GOLDEN_SHA256

    # v3 neutral sections still collapse through the v2/v1 path.
    collapsed = json.loads(fd._normalize_grade({
        "version": 3,
        "basic": {**fg.BASIC_DEFAULTS, "exposure_ev": 0.25},
        "wheels": {name: dict(values) for name, values in fg.WHEEL_DEFAULTS.items()},
        "curves": {name: [[0.0, 0.0], [1.0, 1.0]] for name in fg.CURVE_NAMES},
        "hsl": {band: {"hue": 0.0, "saturation": 0.0, "lightness": 0.0}
                for band in fg.HSL_BANDS},
    }))
    assert collapsed["version"] == 1 and collapsed["basic"]["exposure_ev"] == 0.25

    # v3 with a LUT keeps the v3 wire shape and `lut` field when a v3-only
    # control is engaged.
    v3 = {
        "version": 3,
        "basic": {**fg.BASIC_DEFAULTS, "exposure_ev": 0.5},
        "wheels": {
            "lift": {"r": 0.05, "g": 0.0, "b": 0.0, "m": 0.0},
            "gamma": dict(fg.WHEEL_DEFAULTS["gamma"]),
            "gain": dict(fg.WHEEL_DEFAULTS["gain"]),
        },
        "curves": {name: [[0.0, 0.0], [1.0, 1.0]] for name in fg.CURVE_NAMES},
        "hsl": {band: {"hue": 0.0, "saturation": 0.0, "lightness": 0.0}
                for band in fg.HSL_BANDS},
        "lut": {"asset_id": "lut-look", "strength": 0.5},
    }
    parsed_v3 = json.loads(fd._normalize_grade(v3))
    assert parsed_v3["version"] == 3
    assert parsed_v3["lut"] == {"asset_id": "lut-look", "strength": 0.5}
    assert "luts" not in parsed_v3

    # A v3-shaped grade carrying version 4 is invalid (no `luts` chain).
    v3["version"] = 4
    with pytest.raises(fd.FilmError) as raised:
        fd._normalize_grade(v3)
    assert raised.value.code == "INVALID_FILM_GRADE"


def test_v4_parse_film_and_edit_roundtrip_revision_bound(tmp_path, monkeypatch):
    _storage, project = _make_project(tmp_path, monkeypatch)
    grade = _v4_chain(("lut-a", 0.5), ("lut-b", 1.0))
    canonical = fd._normalize_grade(grade)
    (project / "film.html").write_text(FILM.format(grade=""), encoding="utf-8")
    parsed = fd.parse_film(FILM.format(grade=f" data-film-grade='{json.dumps(grade)}'"))
    raw = parsed["tracks"][0]["clips"][0]["attrs"]["data-film-grade"]
    assert fd._normalize_grade(raw) == canonical

    initial = fd.read_project_film("grade-v4-project")["rev"]
    result = fd.edit_project_film(
        "grade-v4-project", initial,
        [{"op": "set", "clip": "i1", "field": "data-film-grade", "value": grade}],
        require_base=True, source="grade-v4-backend-test",
    )
    assert result.get("ok") is not False and result["rev"] != initial
    state = fd.read_project_film("grade-v4-project")
    stored = state["doc"]["tracks"][0]["clips"][0]["attrs"]["data-film-grade"]
    assert stored == canonical

    # String form round-trips identically.
    string_result = fd.edit_project_film(
        "grade-v4-project", state["rev"],
        [{"op": "set", "clip": "i1", "field": "data-film-grade",
          "value": json.dumps(_v4_chain(("lut-a", 0.5), ("lut-b", 1.0)))}],
        require_base=True, source="grade-v4-backend-test",
    )
    assert string_result.get("ok") is not False
    assert fd.read_project_film("grade-v4-project")["doc"]["tracks"][0]["clips"][0][
        "attrs"]["data-film-grade"] == canonical

    # Stale revision must be rejected.
    with pytest.raises(fd.FilmError) as stale:
        fd.edit_project_film(
            "grade-v4-project", initial,
            [{"op": "set", "clip": "i1", "field": "data-film-grade", "value": grade}],
            require_base=True, source="grade-v4-backend-stale",
        )
    assert stale.value.code == "REVISION_CONFLICT"

    # A neutral v4 grade removes the attribute.
    neutral_result = fd.edit_project_film(
        "grade-v4-project", string_result["rev"],
        [{"op": "set", "clip": "i1", "field": "data-film-grade", "value": _v4_base()}],
        require_base=True, source="grade-v4-backend-test",
    )
    assert neutral_result.get("ok") is not False
    assert "data-film-grade" not in fd.read_project_film(
        "grade-v4-project")["doc"]["tracks"][0]["clips"][0]["attrs"]


def test_v4_invalid_edit_and_bad_lut_payload_do_not_corrupt_film(tmp_path, monkeypatch):
    _storage, project = _make_project(tmp_path, monkeypatch)
    (project / "film.html").write_text(FILM.format(grade=""), encoding="utf-8")
    _manifest(project, [])
    film_path = project / "film.html"
    before = film_path.read_bytes()
    revision = fd.read_project_film("grade-v4-project")["rev"]

    bad = _v4_base(luts=[{"asset_id": f"lut-{index}"} for index in range(5)])
    with pytest.raises(fd.FilmError) as raised:
        fd.edit_project_film(
            "grade-v4-project", revision,
            [{"op": "set", "clip": "i1", "field": "data-film-grade", "value": bad}],
            require_base=True, source="grade-v4-backend-test",
        )
    assert raised.value.code == "INVALID_FILM_GRADE"
    assert film_path.read_bytes() == before
    assert fd.read_project_film("grade-v4-project")["rev"] == revision

    # A valid v4 grade referencing a missing LUT persists without touching the
    # unresolved LUT chain; payload resolution fails closed per entry.
    accepted = fd.edit_project_film(
        "grade-v4-project", revision,
        [{"op": "set", "clip": "i1", "field": "data-film-grade",
          "value": _v4_chain(("lut-missing", 0.5))}],
        require_base=True, source="grade-v4-backend-test",
    )
    assert accepted.get("ok") is not False
    after_edit = film_path.read_bytes()
    payload_revision = fd.read_project_film("grade-v4-project")["rev"]
    payload = fd.film_payload(
        "grade-v4-project", fd.read_project_film("grade-v4-project"))
    clip = payload["tracks"][0]["clips"][0]
    assert clip["grade_luts"] == [{
        "asset_id": "lut-missing", "strength": 0.5,
        "url": "", "sha256": None, "data": None,
    }]
    assert clip["grade_lut_url"] is None
    assert clip["grade_lut_sha256"] is None
    assert clip["grade_lut_data"] is None
    assert film_path.read_bytes() == after_edit
    assert fd.read_project_film("grade-v4-project")["rev"] == payload_revision


# --- film_payload LUT chain resolution ---


def test_payload_returns_ordered_grade_luts_with_url_sha_and_data(tmp_path, monkeypatch):
    _storage, project = _make_project(tmp_path, monkeypatch)
    digests = _write_luts(project)
    _manifest(project, [
        {"id": "lut-a", "type": "lut", "file": "assets/luts/a.cube",
         "sha256": digests["lut-a"]},
        {"id": "lut-b", "type": "lut", "file": "assets/luts/b.cube",
         "sha256": digests["lut-b"]},
    ])
    (project / "film.html").write_text(FILM.format(grade=""), encoding="utf-8")
    revision = fd.read_project_film("grade-v4-project")["rev"]
    result = fd.edit_project_film(
        "grade-v4-project", revision,
        [{"op": "set", "clip": "i1", "field": "data-film-grade",
          "value": _v4_chain(("lut-b", 0.25), ("lut-a", 1.0), ("lut-b", 0.75))}],
        require_base=True, source="grade-v4-backend-test",
    )
    assert result.get("ok") is not False

    payload = fd.film_payload(
        "grade-v4-project", fd.read_project_film("grade-v4-project"))
    clip = payload["tracks"][0]["clips"][0]
    luts = clip["grade_luts"]
    assert [entry["asset_id"] for entry in luts] == ["lut-b", "lut-a", "lut-b"]
    assert [entry["strength"] for entry in luts] == [0.25, 1.0, 0.75]
    assert luts[0]["data"] == LUT_B and luts[1]["data"] == LUT_A
    assert luts[2]["data"] == LUT_B
    assert luts[0]["url"] == luts[2]["url"]
    assert "assets%2Fluts%2Fb.cube" in luts[0]["url"]
    assert "assets%2Fluts%2Fa.cube" in luts[1]["url"]
    assert luts[0]["sha256"] == digests["lut-b"]
    assert luts[1]["sha256"] == digests["lut-a"]
    assert clip["grade_lut_url"] is None

    # Removing one LUT file only nulls that chain entry's data.
    (project / "assets" / "luts" / "a.cube").unlink()
    payload = fd.film_payload(
        "grade-v4-project", fd.read_project_film("grade-v4-project"))
    luts = payload["tracks"][0]["clips"][0]["grade_luts"]
    assert luts[0]["data"] == LUT_B
    assert luts[1]["data"] is None
    assert luts[1]["url"] and luts[1]["sha256"] == digests["lut-a"]
    assert luts[2]["data"] == LUT_B


def test_payload_rejects_mismatched_unsafe_and_oversized_lut_files(tmp_path, monkeypatch):
    _storage, project = _make_project(tmp_path, monkeypatch)
    digests = _write_luts(project)
    outside = project.parent / "outside.cube"
    outside.write_text(LUT_A, encoding="utf-8")
    oversized = b"LUT_1D_SIZE 2\n" + b"0 0 0\n" * (4 * 1024 * 1024 // 6 + 2)
    assert len(oversized) > 4 * 1024 * 1024
    (project / "assets" / "luts" / "big.cube").write_bytes(oversized)
    _manifest(project, [
        {"id": "lut-mismatch", "type": "lut", "file": "assets/luts/a.cube",
         "sha256": "0" * 64},
        {"id": "lut-escape", "type": "lut", "file": "../outside.cube",
         "sha256": digests["lut-a"]},
        {"id": "lut-big", "type": "lut", "file": "assets/luts/big.cube",
         "sha256": _sha(oversized)},
    ])
    (project / "film.html").write_text(FILM.format(grade=""), encoding="utf-8")
    revision = fd.read_project_film("grade-v4-project")["rev"]
    result = fd.edit_project_film(
        "grade-v4-project", revision,
        [{"op": "set", "clip": "i1", "field": "data-film-grade",
          "value": _v4_chain(("lut-mismatch", 1.0), ("lut-escape", 0.5), ("lut-big", 0.75))}],
        require_base=True, source="grade-v4-backend-test",
    )
    assert result.get("ok") is not False
    payload = fd.film_payload(
        "grade-v4-project", fd.read_project_film("grade-v4-project"))
    luts = payload["tracks"][0]["clips"][0]["grade_luts"]
    assert [entry["asset_id"] for entry in luts] == ["lut-mismatch", "lut-escape", "lut-big"]
    assert luts[0]["data"] is None and luts[0]["sha256"] == "0" * 64
    assert luts[1]["data"] is None
    assert luts[2]["data"] is None and luts[2]["sha256"] == _sha(oversized)
    assert all(entry["url"] for entry in luts)


def test_payload_v1_v2_v3_lut_fields_unchanged(tmp_path, monkeypatch):
    _storage, project = _make_project(tmp_path, monkeypatch)
    digests = _write_luts(project)
    _manifest(project, [
        {"id": "lut-a", "type": "lut", "file": "assets/luts/a.cube",
         "sha256": digests["lut-a"]},
    ])
    (project / "film.html").write_text(FILM.format(grade=""), encoding="utf-8")
    revision = fd.read_project_film("grade-v4-project")["rev"]
    result = fd.edit_project_film(
        "grade-v4-project", revision,
        [{"op": "set", "clip": "i1", "field": "data-film-grade",
          "value": {"version": 1, "basic": {"exposure_ev": 0.25},
                    "lut": {"asset_id": "lut-a", "strength": 0.75}}}],
        require_base=True, source="grade-v4-backend-test",
    )
    assert result.get("ok") is not False
    payload = fd.film_payload(
        "grade-v4-project", fd.read_project_film("grade-v4-project"))
    clip = payload["tracks"][0]["clips"][0]
    assert "grade_luts" not in clip
    assert "assets%2Fluts%2Fa.cube" in clip["grade_lut_url"]
    assert clip["grade_lut_sha256"] == digests["lut-a"]
    assert clip["grade_lut_data"] == LUT_A


# --- dependency closure and asset graph ---


def _closure_project(tmp_path, monkeypatch, grade: dict, extra_manifest=None):
    _storage, project = _make_project(tmp_path, monkeypatch, "grade-v4-closure")
    digests = _write_luts(project)
    entries = [
        {"id": "lut-a", "type": "lut", "file": "assets/luts/a.cube",
         "sha256": digests["lut-a"]},
        {"id": "lut-b", "type": "lut", "file": "assets/luts/b.cube",
         "sha256": digests["lut-b"]},
    ]
    if extra_manifest:
        entries.extend(extra_manifest)
    _manifest(project, entries)
    (project / "film.html").write_text(
        FILM.format(grade=f" data-film-grade='{json.dumps(grade)}'"),
        encoding="utf-8")
    return project, digests


def test_closure_registers_every_v4_chain_lut_asset_and_edges(tmp_path, monkeypatch):
    grade = _v4_chain(("lut-b", 0.5), ("lut-a", 1.0), ("lut-b", 0.25))
    _project, digests = _closure_project(tmp_path, monkeypatch, grade)
    report = compute_dependency_closure("grade-v4-closure")
    graph = report["asset_graph"]
    nodes = {node["id"]: node for node in graph["nodes"]}
    edges = [(edge["from"], edge["relation"], edge["to"]) for edge in graph["edges"]]
    edge_set = set(edges)

    grade_node = nodes["grade:i1"]
    assert grade_node["status"] == "PRESENT"
    assert grade_node["lut_asset_id"] is None
    assert grade_node["lut_asset_ids"] == ["lut-b", "lut-a", "lut-b"]
    assert ("clip:i1", "renders-with", "grade:i1") in edge_set
    assert ("grade:i1", "renders-with", "asset:lut-a") in edge_set
    assert ("grade:i1", "renders-with", "asset:lut-b") in edge_set
    # Repeated chain ids / clips must not duplicate renders-with edges.
    assert edges.count(("grade:i1", "renders-with", "asset:lut-a")) == 1
    assert edges.count(("grade:i1", "renders-with", "asset:lut-b")) == 1

    for asset_id, digest in (("lut-a", digests["lut-a"]), ("lut-b", digests["lut-b"])):
        asset_node = nodes[f"asset:{asset_id}"]
        assert asset_node["status"] == "PRESENT"
        assert asset_node["asset_type"] == "lut"
        assert asset_node["storage_scope"] == "project"
        assert asset_node["sha256"] == digest
        assert (f"asset:{asset_id}", "references",
                f"file:assets/luts/{asset_id[-1]}.cube") in edge_set
    closure_nodes = {node["ref"]: node for node in report["nodes"]}
    assert closure_nodes["assets/luts/a.cube"]["status"] == "PRESENT"
    assert closure_nodes["assets/luts/b.cube"]["status"] == "PRESENT"


def test_parse_clip_grade_flags_invalid_v4_and_missing_lut_asset(tmp_path, monkeypatch):
    from video_director import film_dependency_closure as closure

    invalid_grade = _v4_base(luts=[{"asset_id": f"lut-{index}"} for index in range(5)])
    invalid = closure._parse_clip_grade(
        {"data-film-grade": json.dumps(invalid_grade)})
    assert invalid == {"invalid": True, "lut_asset_id": None, "lut_asset_ids": []}
    malformed = closure._parse_clip_grade({"data-film-grade": "not-json"})
    assert malformed == {"invalid": True, "lut_asset_id": None}

    valid = closure._parse_clip_grade({
        "data-film-grade": json.dumps(_v4_chain(("lut-a", 0.5), ("lut-b", 1.0)))
    })
    assert valid == {
        "invalid": False, "lut_asset_id": None, "lut_asset_ids": ["lut-a", "lut-b"],
    }
    zero = closure._parse_clip_grade({
        "data-film-grade": json.dumps(_v4_chain(("lut-a", 0.0), ("lut-b", 0.25)))
    })
    assert zero["lut_asset_ids"] == ["lut-b"]

    # Missing manifest asset keeps the existing asset identity failure path.
    missing_grade = _v4_chain(("lut-a", 0.5), ("lut-missing", 1.0))
    _storage, project = _make_project(tmp_path / "missing", monkeypatch,
                                      "grade-v4-closure")
    digests = _write_luts(project)
    _manifest(project, [
        {"id": "lut-a", "type": "lut", "file": "assets/luts/a.cube",
         "sha256": digests["lut-a"]},
    ])
    (project / "film.html").write_text(
        FILM.format(grade=f" data-film-grade='{json.dumps(missing_grade)}'"),
        encoding="utf-8")
    report = compute_dependency_closure("grade-v4-closure")
    graph = report["asset_graph"]
    nodes = {node["id"]: node for node in graph["nodes"]}
    edges = {(edge["from"], edge["relation"], edge["to"]) for edge in graph["edges"]}
    assert nodes["grade:i1"]["lut_asset_ids"] == ["lut-a", "lut-missing"]
    assert ("grade:i1", "renders-with", "asset:lut-a") in edges
    assert ("grade:i1", "renders-with", "asset:lut-missing") in edges
    assert nodes["asset:lut-a"]["status"] == "PRESENT"
    assert nodes["asset:lut-missing"]["status"] != "PRESENT"
    assert any(
        issue.get("asset_id") == "lut-missing"
        for issue in graph["issues"]
    ), graph["issues"]


def test_closure_v1_single_lut_fields_unchanged(tmp_path, monkeypatch):
    grade = {
        "version": 1, "basic": {"exposure_ev": 0.25},
        "lut": {"asset_id": "lut-a", "strength": 0.5},
    }
    _project, _digests = _closure_project(tmp_path, monkeypatch, grade)
    report = compute_dependency_closure("grade-v4-closure")
    graph = report["asset_graph"]
    nodes = {node["id"]: node for node in graph["nodes"]}
    edges = {(edge["from"], edge["relation"], edge["to"]) for edge in graph["edges"]}
    grade_node = nodes["grade:i1"]
    assert grade_node["lut_asset_id"] == "lut-a"
    assert "lut_asset_ids" not in grade_node
    assert ("grade:i1", "renders-with", "asset:lut-a") in edges

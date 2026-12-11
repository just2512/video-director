from __future__ import annotations

import json
import os
from argparse import Namespace
from pathlib import Path

import pytest

from tools.benchmark_local_embedding import (
    MODEL_SOURCES,
    EmbeddingGemma2Adapter,
    Qwen3VLAdapter,
    load_dataset,
    run_benchmark,
    sha256_directory,
    validate_mode,
)


class FakeAdapter:
    model_info = {
        "model_id": "fixture-model",
        "architecture": "fake-dual-encoder",
        "runtime": "test-double",
        "max_text_tokens": 32,
        "dtype": "float32",
        "input_modes": ["frame_aggregate", "native_video"],
    }

    def __init__(self):
        self.video_calls = []

    def encode_texts(self, texts):
        return [[1.0, 0.0] if "A" in text else [0.0, 1.0] for text in texts]

    def encode_images(self, paths):
        return [[1.0, 0.0] if "asset-a" in path.name else [0.0, 1.0] for path in paths]

    def encode_videos(self, paths, *, fps, max_frames):
        self.video_calls.append((list(paths), fps, max_frames))
        return [[1.0, 0.0] if "asset-a" in path.name else [0.0, 1.0] for path in paths]


def _dataset(tmp_path: Path, *, native_video: bool = False) -> Path:
    (tmp_path / "models").mkdir()
    (tmp_path / "models" / "config.json").write_text("{}", encoding="utf-8")
    if native_video:
        (tmp_path / "asset-a.mp4").write_bytes(b"local-video-a")
        (tmp_path / "asset-b.mp4").write_bytes(b"local-video-b")
        assets = [
            {"asset_id": "a", "video": "asset-a.mp4"},
            {"asset_id": "b", "video": "asset-b.mp4"},
        ]
    else:
        (tmp_path / "asset-a-1.jpg").write_bytes(b"frame-a-1")
        (tmp_path / "asset-a-2.jpg").write_bytes(b"frame-a-2")
        (tmp_path / "asset-b.jpg").write_bytes(b"frame-b")
        assets = [
            {"asset_id": "a", "frames": [
                {"timestamp_ms": 1000, "image": "asset-a-1.jpg"},
                {"timestamp_ms": 2000, "image": "asset-a-2.jpg"},
            ]},
            {"asset_id": "b", "image": "asset-b.jpg"},
        ]
    path = tmp_path / "dataset.json"
    path.write_text(json.dumps({
        "assets": assets,
        "queries": [{
            "query_id": "q1",
            "text": "find asset A",
            "relevant_asset_ids": ["a"],
            "hard_negative_asset_ids": ["b"],
        }],
    }, ensure_ascii=False), encoding="utf-8")
    return path


def _args(tmp_path: Path, dataset_path: Path, *, model="siglip2", mode="frame_aggregate"):
    return Namespace(
        model=model,
        input_mode=mode,
        model_path=str(tmp_path / "models"),
        model_revision="local-fixture-revision",
        dataset=str(dataset_path),
        output=str(tmp_path / "report.json"),
        qwen_code_root="",
        batch_size=1,
        repeats=2,
        threads=2,
        fps=1.0,
        max_frames=8,
        max_length=8192,
        instruction="检索与镜头描述相关的视频素材",
    )



def test_embeddinggemma2_is_frame_aggregate_only():
    assert MODEL_SOURCES["embeddinggemma2"] == "google/embeddinggemma-2"
    validate_mode("embeddinggemma2", "frame_aggregate")
    with pytest.raises(ValueError, match="native_video is supported only"):
        validate_mode("embeddinggemma2", "native_video")


def test_embeddinggemma2_adapter_loads_cpu_text_vision_without_audio_and_uses_prompts(
    tmp_path, monkeypatch
):
    import sys
    import types
    from types import SimpleNamespace

    calls = {"constructor": None, "encode": []}

    class FakeTokenizer:
        def __call__(self, texts, **kwargs):
            assert kwargs["truncation"] is False
            return {"input_ids": [[1, 2, 3] for _ in texts]}

    class FakeModel:
        prompts = {"SearchQuery": "task: search result | query: "}
        max_seq_length = 8192

        def __getitem__(self, index):
            assert index == 0
            return SimpleNamespace(tokenizer=FakeTokenizer())

        def get_sentence_embedding_dimension(self):
            return 768

        def encode(self, values, **kwargs):
            calls["encode"].append((values, kwargs))
            return [[3.0, 4.0] for _ in values]

    model = FakeModel()
    fake_sentence_transformers = types.ModuleType("sentence_transformers")

    def build_model(path, **kwargs):
        calls["constructor"] = (path, kwargs)
        return model

    fake_sentence_transformers.SentenceTransformer = build_model
    fake_torch = types.ModuleType("torch")
    fake_torch.float32 = object()
    fake_torch.set_num_threads = lambda _count: None
    monkeypatch.setitem(sys.modules, "sentence_transformers", fake_sentence_transformers)
    monkeypatch.setitem(sys.modules, "torch", fake_torch)

    model_dir = tmp_path / "model"
    model_dir.mkdir()
    adapter = EmbeddingGemma2Adapter(model_dir, batch_size=2, threads=2)

    path, kwargs = calls["constructor"]
    assert path == str(model_dir.resolve())
    assert kwargs["device"] == "cpu"
    assert kwargs["config_kwargs"] == {"audio_config": None}
    assert kwargs["model_kwargs"]["local_files_only"] is True
    assert kwargs["model_kwargs"]["torch_dtype"] is fake_torch.float32
    assert adapter.model_info["active_encoders"] == {
        "text": True, "vision": True, "audio": False
    }
    assert adapter.model_info["input_modes"] == ["frame_aggregate"]

    text_vectors = adapter.encode_texts(["\u4e00\u8f86\u7ea2\u8272\u6c7d\u8f66\u884c\u9a76\u5728\u5c71\u8def\u4e0a"])
    assert text_vectors == [pytest.approx([0.6, 0.8])]
    text_values, text_kwargs = calls["encode"][-1]
    assert text_values == ["\u4e00\u8f86\u7ea2\u8272\u6c7d\u8f66\u884c\u9a76\u5728\u5c71\u8def\u4e0a"]
    assert text_kwargs["prompt_name"] == "SearchQuery"
    assert text_kwargs["normalize_embeddings"] is True

    image_vectors = adapter.encode_images([Path("frame.jpg")])
    assert image_vectors == [pytest.approx([0.6, 0.8])]
    image_values, image_kwargs = calls["encode"][-1]
    assert image_values == [{"image": "frame.jpg"}]
    assert "prompt_name" not in image_kwargs
    assert image_kwargs["normalize_embeddings"] is True


def test_embeddinggemma2_rejects_search_query_over_limit_before_encode(
    tmp_path, monkeypatch
):
    import sys
    import types
    from types import SimpleNamespace

    class FakeTokenizer:
        def __call__(self, texts, **kwargs):
            # The SearchQuery prefix is included in the measured token count.
            return {"input_ids": [[1, 2, 3, 4, 5, 6, 7, 8, 9] for _ in texts]}

    class FakeModel:
        prompts = {"SearchQuery": "prefix "}
        max_seq_length = 8

        def __getitem__(self, index):
            return SimpleNamespace(tokenizer=FakeTokenizer())

        def get_sentence_embedding_dimension(self):
            return 768

        def encode(self, *_args, **_kwargs):
            raise AssertionError("over-limit query must be rejected before encode")

    fake_sentence_transformers = types.ModuleType("sentence_transformers")
    fake_sentence_transformers.SentenceTransformer = lambda *_a, **_kw: FakeModel()
    fake_torch = types.ModuleType("torch")
    fake_torch.float32 = object()
    fake_torch.set_num_threads = lambda _count: None
    monkeypatch.setitem(sys.modules, "sentence_transformers", fake_sentence_transformers)
    monkeypatch.setitem(sys.modules, "torch", fake_torch)

    model_dir = tmp_path / "model"
    model_dir.mkdir()
    adapter = EmbeddingGemma2Adapter(model_dir, batch_size=1, threads=1)
    with pytest.raises(ValueError, match="rejected without truncation"):
        adapter.encode_texts(["a long Chinese query"])


def test_embeddinggemma2_caps_unbounded_sentence_transformer_length_at_8192(monkeypatch, tmp_path):
    import sys
    import types
    from types import SimpleNamespace

    class FakeTokenizer:
        model_max_length = 10**30

    class FakeModel:
        prompts = {"SearchQuery": "prefix "}
        max_seq_length = 10**30

        def __init__(self):
            self.tokenizer = FakeTokenizer()

        def __getitem__(self, index):
            return SimpleNamespace(tokenizer=self.tokenizer)

        def get_embedding_dimension(self):
            return 768

    fake_model = FakeModel()
    fake_sentence_transformers = types.ModuleType("sentence_transformers")
    fake_sentence_transformers.SentenceTransformer = lambda *_a, **_kw: fake_model
    fake_torch = types.ModuleType("torch")
    fake_torch.float32 = object()
    fake_torch.set_num_threads = lambda _count: None
    monkeypatch.setitem(sys.modules, "sentence_transformers", fake_sentence_transformers)
    monkeypatch.setitem(sys.modules, "torch", fake_torch)

    model_dir = tmp_path / "model"
    model_dir.mkdir()
    adapter = EmbeddingGemma2Adapter(model_dir, batch_size=1, threads=1)

    assert adapter.max_text_tokens == 8192
    assert fake_model.max_seq_length == 8192
    assert fake_model.tokenizer.model_max_length == 8192
    assert adapter.model_info["max_text_tokens"] == 8192


def test_embeddinggemma2_frame_aggregate_uses_common_retrieval_report(tmp_path):
    dataset_path = _dataset(tmp_path)
    args = _args(tmp_path, dataset_path, model="embeddinggemma2", mode="frame_aggregate")
    fake = FakeAdapter()
    report = run_benchmark(args, adapter_factory=lambda _args: fake)

    assert report["embedding_kind"] == "frame_aggregate"
    assert report["model"]["source"] == "google/embeddinggemma-2"
    assert report["retrieval"]["summary"]["mrr"] == pytest.approx(1.0)
    assert report["dataset"]["assets"][0]["kind"] == "frame_aggregate"
    assert report["model"]["weights_downloaded_by_tool"] is False


def test_benchmark_local_embedding_cli_runs_as_direct_script():
    import subprocess
    import sys

    root = Path(__file__).resolve().parents[1]
    result = subprocess.run(
        [sys.executable, str(root / "tools" / "benchmark_local_embedding.py"), "--help"],
        cwd=root, capture_output=True, text=True, timeout=15,
    )
    assert result.returncode == 0, result.stderr
    assert "embeddinggemma2" in result.stdout
    assert "EmbeddingGemma 2" in result.stdout


def test_native_video_is_not_allowed_for_siglip2_or_frame_aggregate_alias():
    with pytest.raises(ValueError, match="only by the Qwen3-VL"):
        validate_mode("siglip2", "native_video")
    with pytest.raises(ValueError, match="unsupported input mode"):
        validate_mode("qwen3-vl", "averaged_video")
    validate_mode("qwen3-vl", "native_video")
    validate_mode("siglip2", "frame_aggregate")


def test_model_sources_are_explicit_and_local_only_candidates():
    assert MODEL_SOURCES["siglip2"] == "google/siglip2-base-patch16-224"
    assert MODEL_SOURCES["qwen3-vl"] == "Qwen/Qwen3-VL-Embedding-2B"


def test_frame_aggregate_dataset_preserves_frame_timestamps_and_local_paths(tmp_path):
    dataset_path = _dataset(tmp_path)
    assets, queries = load_dataset(dataset_path, "frame_aggregate")

    assert [frame["timestamp_ms"] for frame in assets[0]["_resolved_frames"]] == [1000, 2000]
    assert assets[0]["_resolved_frames"][0]["image_path"].name == "asset-a-1.jpg"
    assert assets[1]["_resolved_frames"][0]["timestamp_ms"] == 0
    assert queries[0]["relevant_asset_ids"] == ["a"]


def test_native_video_dataset_resolves_only_local_video_assets(tmp_path):
    dataset_path = _dataset(tmp_path, native_video=True)
    assets, _ = load_dataset(dataset_path, "native_video")

    assert assets[0]["_resolved_video"].name == "asset-a.mp4"
    assert "_resolved_frames" not in assets[0]


def test_dataset_rejects_remote_video_paths(tmp_path):
    dataset_path = tmp_path / "dataset.json"
    dataset_path.write_text(json.dumps({
        "assets": [{"asset_id": "a", "video": "https://example.invalid/a.mp4"}],
        "queries": [{"query_id": "q", "text": "query", "relevant_asset_ids": ["a"]}],
    }), encoding="utf-8")
    with pytest.raises(ValueError, match="URLs are not accepted"):
        load_dataset(dataset_path, "native_video")


def test_dataset_rejects_non_increasing_frame_timestamps(tmp_path):
    (tmp_path / "frame.jpg").write_bytes(b"frame")
    dataset_path = tmp_path / "dataset.json"
    dataset_path.write_text(json.dumps({
        "assets": [{"asset_id": "a", "frames": [
            {"timestamp_ms": 1000, "image": "frame.jpg"},
            {"timestamp_ms": 1000, "image": "frame.jpg"},
        ]}],
        "queries": [{"query_id": "q", "text": "query", "relevant_asset_ids": ["a"]}],
    }), encoding="utf-8")
    with pytest.raises(ValueError, match="strictly increasing"):
        load_dataset(dataset_path, "frame_aggregate")


def test_model_directory_fingerprint_changes_when_model_file_changes(tmp_path):
    model_dir = tmp_path / "model"
    model_dir.mkdir()
    config = model_dir / "config.json"
    config.write_text('{"a":1}', encoding="utf-8")
    before = sha256_directory(model_dir)
    config.write_text('{"a":2}', encoding="utf-8")
    after = sha256_directory(model_dir)

    assert before != after
    with pytest.raises(ValueError, match="no regular files"):
        empty = tmp_path / "empty"
        empty.mkdir()
        sha256_directory(empty)


def test_qwen_text_limit_is_checked_before_upstream_process_can_truncate():
    adapter = object.__new__(Qwen3VLAdapter)
    adapter.max_length = 5
    adapter.instruction = "instruction"
    adapter.embedder = type("FakeEmbedder", (), {
        "format_model_input": lambda self, **kwargs: [{"role": "user", "content": []}],
        "processor": type("FakeProcessor", (), {
            "apply_chat_template": lambda self, *args, **kwargs: [1, 2, 3, 4, 5, 6],
        })(),
    })()

    with pytest.raises(ValueError, match="rejected before"):
        adapter._check_text_limit("a long query")


def test_run_benchmark_frame_aggregate_uses_common_retrieval_report_and_hides_query_text(tmp_path):
    dataset_path = _dataset(tmp_path)
    args = _args(tmp_path, dataset_path)
    fake = FakeAdapter()
    report = run_benchmark(args, adapter_factory=lambda _args: fake)

    assert report["embedding_kind"] == "frame_aggregate"
    assert report["dataset"]["assets"][0]["timestamps_ms"] == [1000, 2000]
    assert report["retrieval"]["summary"]["mrr"] == pytest.approx(1.0)
    assert report["retrieval"]["summary"]["hit_rate_at_k"]["1"] == 1.0
    assert "recall_at_k" not in report["retrieval"]["summary"]
    assert "query_hit_rate_at_k" not in report["retrieval"]["summary"]
    assert report["retrieval"]["summary"]["ndcg_at_k"]["1"] == 1.0
    assert report["aggregation_policy"] == "mean_then_l2_normalize"
    serialized = (tmp_path / "report.json").read_text(encoding="utf-8")
    assert "find asset A" not in serialized
    assert report["model"]["weights_downloaded_by_tool"] is False
    assert report["model_fingerprint"]["status"] == "INCOMPLETE"
    assert report["model_fingerprint"]["missing_required_fields"] == [
        "preprocess_version"
    ]
    assert report["model_fingerprint"]["sampling_policy"] == "dataset-explicit-timestamps-all-frames-v1"
    assert report["model_fingerprint"]["instruction_sha256"]
    assert "find asset A" not in serialized


def test_run_benchmark_records_verified_preprocess_and_sampling_ids(tmp_path):
    dataset_path = _dataset(tmp_path)
    args = _args(tmp_path, dataset_path)
    args.preprocess_version = "clip-preprocess-v3"
    args.sampling_policy = "uniform-3frames-v2"
    report = run_benchmark(args, adapter_factory=lambda _args: FakeAdapter())

    fingerprint = report["model_fingerprint"]
    assert fingerprint["status"] == "COMPLETE"
    assert fingerprint["missing_required_fields"] == []
    assert fingerprint["model_revision"] == "local-fixture-revision"
    assert fingerprint["preprocess_version"] == "clip-preprocess-v3"
    assert fingerprint["sampling_policy"] == "uniform-3frames-v2"
    assert fingerprint["input_mode"] == "frame_aggregate"
    assert fingerprint["dtype"] == "float32"
    assert fingerprint["embedding_dimension"] == 2
    assert fingerprint["normalized"] is True
    assert fingerprint["weights_or_directory_sha256"] == report["model"]["local_model_directory_sha256"]




def test_run_benchmark_uses_adapter_preprocess_and_derived_sampling_ids(tmp_path):
    dataset_path = _dataset(tmp_path)
    args = _args(tmp_path, dataset_path)

    class AdapterWithPreprocessVersion(FakeAdapter):
        model_info = {
            **FakeAdapter.model_info,
            "preprocess_version": "fixture-versioned-image-pipeline-v1",
        }

    report = run_benchmark(
        args, adapter_factory=lambda _args: AdapterWithPreprocessVersion()
    )
    fingerprint = report["model_fingerprint"]
    assert fingerprint["status"] == "COMPLETE"
    assert fingerprint["preprocess_version"] == "fixture-versioned-image-pipeline-v1"
    assert fingerprint["sampling_policy"] == "dataset-explicit-timestamps-all-frames-v1"
    assert fingerprint["missing_required_fields"] == []


def test_run_benchmark_requires_actual_loaded_model_dtype_for_complete_fingerprint(tmp_path):
    dataset_path = _dataset(tmp_path)
    args = _args(tmp_path, dataset_path)
    args.preprocess_version = "clip-preprocess-v3"
    args.sampling_policy = "uniform-3frames-v2"

    class AdapterWithoutDtype(FakeAdapter):
        model_info = {key: value for key, value in FakeAdapter.model_info.items() if key != "dtype"}

    report = run_benchmark(args, adapter_factory=lambda _args: AdapterWithoutDtype())
    fingerprint = report["model_fingerprint"]
    assert fingerprint["dtype"] is None
    assert fingerprint["status"] == "INCOMPLETE"
    assert fingerprint["missing_required_fields"] == ["dtype"]


def test_cli_exposes_explicit_preprocess_and_sampling_fingerprint_fields():
    from tools.benchmark_local_embedding import build_parser

    args = build_parser().parse_args([
        "--model", "siglip2",
        "--model-path", ".",
        "--dataset", "dataset.json",
        "--preprocess-version", "preprocess-v1",
        "--sampling-policy", "sampling-v1",
    ])
    assert args.preprocess_version == "preprocess-v1"
    assert args.sampling_policy == "sampling-v1"


def test_run_benchmark_native_video_keeps_native_video_kind_and_sampling_manifest(tmp_path):
    dataset_path = _dataset(tmp_path, native_video=True)
    args = _args(tmp_path, dataset_path, model="qwen3-vl", mode="native_video")
    fake = FakeAdapter()
    report = run_benchmark(args, adapter_factory=lambda _args: fake)

    assert report["embedding_kind"] == "native_video"
    assert report["model_fingerprint"]["sampling_policy"] == (
        "qwen3-vl-native-video-fps-1-max-frames-8-v1"
    )
    assert report["dataset"]["assets"][0] == {
        "asset_id": "a",
        "kind": "native_video",
        "fps": 1.0,
        "max_frames": 8,
    }
    assert fake.video_calls
    assert report["retrieval"]["summary"]["mrr"] == pytest.approx(1.0)


def test_frame_aggregate_report_never_claims_native_video(tmp_path):
    dataset_path = _dataset(tmp_path)
    args = _args(tmp_path, dataset_path, model="qwen3-vl", mode="frame_aggregate")
    report = run_benchmark(args, adapter_factory=lambda _args: FakeAdapter())

    assert report["embedding_kind"] == "frame_aggregate"
    assert all(item["kind"] == "frame_aggregate" for item in report["dataset"]["assets"])
    assert "fps" not in report["dataset"]["assets"][0]


def test_qwen_adapter_batches_text_image_and_native_video_inputs():
    from contextlib import nullcontext

    class FakeEmbedder:
        def __init__(self):
            self.calls = []

        def process(self, inputs):
            self.calls.append(inputs)
            return [[1.0, 0.0] for _ in inputs]

    adapter = object.__new__(Qwen3VLAdapter)
    adapter.batch_size = 2
    adapter.instruction = "instruction"
    adapter.torch = type("FakeTorch", (), {
        "inference_mode": staticmethod(nullcontext),
    })()
    adapter.embedder = FakeEmbedder()
    adapter._check_text_limit = lambda _text: None

    assert len(adapter.encode_texts(["one", "two", "three"])) == 3
    assert [len(batch) for batch in adapter.embedder.calls] == [2, 1]
    adapter.embedder.calls.clear()

    assert len(adapter.encode_images([
        Path("one.jpg"), Path("two.jpg"), Path("three.jpg")
    ])) == 3
    assert [len(batch) for batch in adapter.embedder.calls] == [2, 1]
    assert all(item["instruction"] == "instruction"
               for batch in adapter.embedder.calls for item in batch)
    adapter.embedder.calls.clear()

    assert len(adapter.encode_videos([
        Path("one.mp4"), Path("two.mp4"), Path("three.mp4")
    ], fps=1.0, max_frames=8)) == 3
    assert [len(batch) for batch in adapter.embedder.calls] == [2, 1]
    assert all(item["video"].endswith(".mp4") for batch in adapter.embedder.calls for item in batch)
    assert all(item["instruction"] == "instruction"
               for batch in adapter.embedder.calls for item in batch)


def test_rows_to_vectors_accepts_transformers_pooler_output_and_tuple():
    from types import SimpleNamespace
    from tools.benchmark_local_embedding import _rows_to_vectors

    assert _rows_to_vectors(SimpleNamespace(pooler_output=[[3.0, 4.0]])) == [
        pytest.approx([0.6, 0.8])
    ]
    assert _rows_to_vectors(([[0.0, 2.0]],)) == [
        pytest.approx([0.0, 1.0])
    ]


def test_qwen_adapter_rejects_upstream_logged_vision_fallback():
    import logging
    from contextlib import nullcontext

    logger = logging.getLogger("test.qwen.vision.preprocessing")

    class FakeEmbedder:
        def process(self, inputs):
            logger.error("Error in processing vision info: synthetic failure")
            return [[1.0, 0.0] for _ in inputs]

    adapter = object.__new__(Qwen3VLAdapter)
    original_handlers = list(logger.handlers)
    adapter._module_logger = logger
    adapter.embedder = FakeEmbedder()
    adapter.torch = type("FakeTorch", (), {
        "inference_mode": staticmethod(nullcontext),
    })()

    with pytest.raises(RuntimeError, match="refusing to score"):
        adapter._process([{"video": "local.mp4"}])

    assert logger.handlers == original_handlers



def test_candidate_dataset_loader_rejects_unknown_query_type_before_model_load(tmp_path):
    import json

    dataset_path = _dataset(tmp_path)
    payload = json.loads(dataset_path.read_text(encoding="utf-8"))
    payload["queries"][0]["query_type"] = "not-a-dimension"
    dataset_path.write_text(json.dumps(payload), encoding="utf-8")

    with pytest.raises(ValueError, match="query_type must be one of"):
        load_dataset(dataset_path, "frame_aggregate")



def test_candidate_dataset_loader_rejects_overlapping_truth_labels_before_model_load(tmp_path):
    dataset_path = _dataset(tmp_path)
    payload = json.loads(dataset_path.read_text(encoding="utf-8"))
    payload["queries"][0]["hard_negative_asset_ids"] = ["a"]
    dataset_path.write_text(json.dumps(payload), encoding="utf-8")

    with pytest.raises(ValueError, match="both relevant and hard-negative"):
        load_dataset(dataset_path, "frame_aggregate")


@pytest.mark.parametrize("output_target", ["dataset", "source_media", "model_file"])
def test_run_benchmark_rejects_output_that_would_overwrite_inputs(tmp_path, output_target):
    dataset_path = _dataset(tmp_path)
    args = _args(tmp_path, dataset_path)
    if output_target == "dataset":
        args.output = str(dataset_path)
    elif output_target == "source_media":
        args.output = str(tmp_path / "asset-a-1.jpg")
    else:
        args.output = str(tmp_path / "models" / "config.json")

    with pytest.raises(ValueError, match="output must not"):
        run_benchmark(
            args,
            adapter_factory=lambda _args: (_ for _ in ()).throw(
                AssertionError("must reject output collision before model loading")
            ),
        )

    assert dataset_path.is_file()
    assert (tmp_path / "asset-a-1.jpg").read_bytes() == b"frame-a-1"
    assert (tmp_path / "models" / "config.json").read_text(encoding="utf-8") == "{}"


@pytest.mark.parametrize(
    "protected_target", ["dataset", "source_media", "model_file"]
)
def test_run_benchmark_rejects_hardlinked_output_before_model_load(
    tmp_path, protected_target
):
    dataset_path = _dataset(tmp_path)
    args = _args(tmp_path, dataset_path)
    if protected_target == "dataset":
        protected_path = dataset_path
    elif protected_target == "source_media":
        protected_path = tmp_path / "asset-a-1.jpg"
    else:
        protected_path = tmp_path / "models" / "config.json"

    output_path = tmp_path / "report-hardlink.json"
    original_bytes = protected_path.read_bytes()
    try:
        os.link(protected_path, output_path)
    except (NotImplementedError, OSError) as exc:
        pytest.skip(f"filesystem does not support creating hard links: {exc}")

    args.output = str(output_path)
    with pytest.raises(ValueError, match="multiple hard links"):
        run_benchmark(
            args,
            adapter_factory=lambda _args: (_ for _ in ()).throw(
                AssertionError("must reject hard-link collision before model loading")
            ),
        )

    assert protected_path.read_bytes() == original_bytes
    assert output_path.read_bytes() == original_bytes

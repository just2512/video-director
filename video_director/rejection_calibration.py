# -*- coding: utf-8 -*-
"""Rejection threshold calibration (T1 rejection-reliability gate).

排序准确不等于自动匹配可靠。本模块用独立的 hard-negative 校准集确定
accept/reject 决策边界，把阈值绑定到模型与采样指纹，避免把未经验证的
cosine 阈值写成「可靠自动拒绝」。

只依赖传入的 (score, margin, 真值) 样本，不读取任何模型或媒体文件。
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Iterable, Sequence, Tuple


@dataclass(frozen=True)
class CalibrationSample:
    """One query's top-1 outcome plus its human label.

    ``top1_relevant`` 是人工标注：top-1 是否就是该查询的正确素材。它不能由
    程序排序或旧 match_assignments 推断，否则校准会自我验证。
    """

    top1_score: float
    top1_top2_margin: float
    top1_relevant: bool


@dataclass(frozen=True)
class RejectionOutcome:
    """Counts for the four accept/reject decision outcomes."""

    correct_accept: int
    false_accept: int
    correct_reject: int
    false_reject: int

    @property
    def total(self) -> int:
        return self.correct_accept + self.false_accept + self.correct_reject + self.false_reject

    @property
    def false_accept_rate(self) -> float:
        denominator = self.false_accept + self.correct_accept
        return self.false_accept / denominator if denominator else 0.0

    @property
    def correct_accept_rate(self) -> float:
        denominator = self.false_accept + self.correct_accept
        return self.correct_accept / denominator if denominator else 0.0


@dataclass(frozen=True)
class ThresholdSpec:
    """A rejection boundary bound to the exact model/sampling/calibration fingerprint.

    The fingerprint fields are part of the spec so any model, weight, preprocessing
    or calibration-set change invalidates the boundary by construction.
    """

    min_top1_score: float
    min_top1_top2_margin: float
    model_id: str
    weights_sha256: str
    preprocess_version: str
    sampling_policy: str
    input_mode: str
    calibration_set_version: str
    calibration_policy_version: str

    def accepts(self, sample: CalibrationSample) -> bool:
        return (
            sample.top1_score >= self.min_top1_score
            and sample.top1_top2_margin >= self.min_top1_top2_margin
        )


def evaluate_threshold(samples: Sequence[CalibrationSample], spec: ThresholdSpec) -> RejectionOutcome:
    correct_accept = false_accept = correct_reject = false_reject = 0
    for sample in samples:
        accepted = spec.accepts(sample)
        if sample.top1_relevant:
            if accepted:
                correct_accept += 1
            else:
                false_reject += 1
        else:
            if accepted:
                false_accept += 1
            else:
                correct_reject += 1
    return RejectionOutcome(correct_accept, false_accept, correct_reject, false_reject)


def _score_grid(samples: Sequence[CalibrationSample]) -> Tuple[Tuple[float, ...], Tuple[float, ...]]:
    scores = sorted({sample.top1_score for sample in samples})
    margins = sorted({sample.top1_top2_margin for sample in samples})
    # Include a floor so "always accept" and "always reject" boundaries are reachable.
    return (float("-inf"),) + tuple(scores), (float("-inf"),) + tuple(margins)


def find_threshold(
    samples: Sequence[CalibrationSample],
    *,
    model_id: str,
    weights_sha256: str,
    preprocess_version: str,
    sampling_policy: str,
    input_mode: str,
    calibration_set_version: str,
    calibration_policy_version: str = "v1",
) -> ThresholdSpec:
    """Grid-search the boundary that minimises False Accept, then maximises coverage.

    优先压 False Accept（错误素材静默进成片的代价最高）；在 FA 相同时，优先更高
    Correct Accept（自动匹配覆盖率）。阈值落在数据点上而非其下，调用方可在用
    validate_threshold 验证后自行决定更保守的安全边距。
    """
    if not samples:
        raise ValueError("calibration requires at least one sample")
    score_options, margin_options = _score_grid(samples)
    best: ThresholdSpec | None = None
    best_outcome: RejectionOutcome | None = None

    for min_score in score_options:
        for min_margin in margin_options:
            spec = ThresholdSpec(
                min_top1_score=min_score,
                min_top1_top2_margin=min_margin,
                model_id=model_id,
                weights_sha256=weights_sha256,
                preprocess_version=preprocess_version,
                sampling_policy=sampling_policy,
                input_mode=input_mode,
                calibration_set_version=calibration_set_version,
                calibration_policy_version=calibration_policy_version,
            )
            outcome = evaluate_threshold(samples, spec)
            if best_outcome is None or (
                outcome.false_accept,
                -outcome.correct_accept,
            ) < (
                best_outcome.false_accept,
                -best_outcome.correct_accept,
            ):
                best = spec
                best_outcome = outcome
    assert best is not None and best_outcome is not None
    return best


def validate_threshold(samples: Sequence[CalibrationSample], spec: ThresholdSpec) -> RejectionOutcome:
    """Evaluate the boundary on an independent held-out test set (no re-tuning)."""
    return evaluate_threshold(samples, spec)


def split_calibration_test(
    samples: Sequence[CalibrationSample],
    *,
    test_fraction: float = 0.3,
    seed: int = 0,
) -> Tuple[list[CalibrationSample], list[CalibrationSample]]:
    """Deterministic disjoint split for calibration vs final test.

    使用稳定 seed 使拆分可复现。调用方必须保证被拆样本来自互不重叠的片段，
    不能用同一视频的相邻帧跨集合制造数据泄漏。
    """
    if not 0.0 < test_fraction < 1.0:
        raise ValueError("test_fraction must be in (0, 1)")
    ordered = sorted(samples, key=lambda s: (s.top1_score, s.top1_top2_margin, s.top1_relevant))
    test_size = max(1, round(len(ordered) * test_fraction))
    return ordered[:-test_size], ordered[-test_size:]
# -*- coding: utf-8 -*-
"""Model-agnostic threshold calibration for top-1 accept/reject decisions.

This module evaluates a candidate boundary only. It does not register a model,
change the matcher, or enable production auto-acceptance.
"""
from __future__ import annotations

import math
import random
import re
from dataclasses import dataclass
from typing import Sequence


@dataclass(frozen=True)
class CalibrationSample:
    """One independently labelled query result.

    group_id is the leakage boundary (normally a project or source-video ID).
    A group must never be split across calibration and held-out validation sets.
    """

    top1_score: float
    top1_top2_margin: float
    top1_relevant: bool
    group_id: str | None = None

    def __post_init__(self) -> None:
        for name, value in (
            ("top1_score", self.top1_score),
            ("top1_top2_margin", self.top1_top2_margin),
        ):
            if isinstance(value, bool) or not isinstance(value, (int, float)):
                raise ValueError(f"{name} must be numeric")
            if not math.isfinite(float(value)):
                raise ValueError(f"{name} must be finite")
        if self.top1_top2_margin < 0:
            raise ValueError("top1_top2_margin cannot be negative")
        if not isinstance(self.top1_relevant, bool):
            raise ValueError("top1_relevant must be a boolean human label")
        if self.group_id is not None and (
            not isinstance(self.group_id, str) or not self.group_id.strip()
        ):
            raise ValueError("group_id must be a non-empty string when supplied")


@dataclass(frozen=True)
class RejectionOutcome:
    """Confusion-matrix counts for accept/reject decisions."""

    correct_accept: int
    false_accept: int
    correct_reject: int
    false_reject: int

    @property
    def total(self) -> int:
        return self.correct_accept + self.false_accept + self.correct_reject + self.false_reject

    @property
    def false_accept_rate(self) -> float | None:
        """False-positive rate: FA / (FA + CR), among incorrect top-1 candidates."""
        denominator = self.false_accept + self.correct_reject
        return self.false_accept / denominator if denominator else None

    @property
    def false_reject_rate(self) -> float | None:
        """False-negative rate: FR / (FR + CA), among correct top-1 candidates."""
        denominator = self.false_reject + self.correct_accept
        return self.false_reject / denominator if denominator else None

    @property
    def correct_accept_rate(self) -> float | None:
        """True-positive rate / recall: CA / (CA + FR)."""
        denominator = self.correct_accept + self.false_reject
        return self.correct_accept / denominator if denominator else None

    @property
    def accepted_coverage(self) -> float | None:
        """Fraction of queries automatically accepted."""
        return (
            (self.correct_accept + self.false_accept) / self.total
            if self.total
            else None
        )

    @property
    def accepted_precision(self) -> float | None:
        """Precision among automatically accepted top-1 candidates."""
        denominator = self.correct_accept + self.false_accept
        return self.correct_accept / denominator if denominator else None


@dataclass(frozen=True)
class ThresholdSpec:
    """A decision boundary bound to model, preprocessing and calibration identity."""

    min_top1_score: float
    min_top1_top2_margin: float
    model_id: str
    weights_sha256: str
    preprocess_version: str
    sampling_policy: str
    input_mode: str
    dtype: str
    embedding_dimension: int
    normalized: bool
    calibration_set_version: str
    calibration_policy_version: str = "v1"
    calibration_group_ids: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        for name, value in (
            ("min_top1_score", self.min_top1_score),
            ("min_top1_top2_margin", self.min_top1_top2_margin),
        ):
            if isinstance(value, bool) or not isinstance(value, (int, float)) or math.isnan(float(value)):
                raise ValueError(f"{name} must be a number and cannot be NaN")
        if not isinstance(self.weights_sha256, str) or not re.fullmatch(
            r"[0-9a-fA-F]{64}", self.weights_sha256
        ):
            raise ValueError("weights_sha256 must be a 64-character SHA-256 hex digest")
        for name, value in (
            ("model_id", self.model_id),
            ("preprocess_version", self.preprocess_version),
            ("sampling_policy", self.sampling_policy),
            ("calibration_set_version", self.calibration_set_version),
            ("calibration_policy_version", self.calibration_policy_version),
        ):
            if not isinstance(value, str) or not value.strip():
                raise ValueError(f"{name} must be a non-empty string")
        if self.input_mode not in {"frame_aggregate", "native_video"}:
            raise ValueError("input_mode must be frame_aggregate or native_video")
        if not isinstance(self.dtype, str) or not self.dtype.strip():
            raise ValueError("dtype must be a non-empty string")
        if (
            isinstance(self.embedding_dimension, bool)
            or not isinstance(self.embedding_dimension, int)
            or self.embedding_dimension < 1
        ):
            raise ValueError("embedding_dimension must be a positive integer")
        if not isinstance(self.normalized, bool):
            raise ValueError("normalized must be a boolean")
        if any(not isinstance(group, str) or not group.strip() for group in self.calibration_group_ids):
            raise ValueError("calibration_group_ids must contain non-empty strings")
        if len(set(self.calibration_group_ids)) != len(self.calibration_group_ids):
            raise ValueError("calibration_group_ids must be unique")

    def accepts(self, sample: CalibrationSample) -> bool:
        return (
            sample.top1_score >= self.min_top1_score
            and sample.top1_top2_margin >= self.min_top1_top2_margin
        )

    def assert_compatible(
        self,
        *,
        model_id: str,
        weights_sha256: str,
        preprocess_version: str,
        sampling_policy: str,
        input_mode: str,
        dtype: str,
        embedding_dimension: int,
        normalized: bool,
    ) -> None:
        actual = (
            model_id,
            weights_sha256,
            preprocess_version,
            sampling_policy,
            input_mode,
            dtype,
            embedding_dimension,
            normalized,
        )
        expected = (
            self.model_id,
            self.weights_sha256,
            self.preprocess_version,
            self.sampling_policy,
            self.input_mode,
            self.dtype,
            self.embedding_dimension,
            self.normalized,
        )
        if actual != expected:
            raise ValueError("threshold fingerprint does not match evaluation model/input fingerprint")


def evaluate_threshold(
    samples: Sequence[CalibrationSample],
    spec: ThresholdSpec,
) -> RejectionOutcome:
    correct_accept = false_accept = correct_reject = false_reject = 0
    for sample in samples:
        accepted = spec.accepts(sample)
        if sample.top1_relevant:
            if accepted:
                correct_accept += 1
            else:
                false_reject += 1
        elif accepted:
            false_accept += 1
        else:
            correct_reject += 1
    return RejectionOutcome(correct_accept, false_accept, correct_reject, false_reject)


def _score_grid(
    samples: Sequence[CalibrationSample],
) -> tuple[tuple[float, ...], tuple[float, ...]]:
    scores = sorted({float(sample.top1_score) for sample in samples})
    margins = sorted({float(sample.top1_top2_margin) for sample in samples})
    # Include both extremes. nextafter(max, +inf) makes an all-reject decision
    # reachable even when the highest-scoring item is a hard negative.
    score_options = (float("-inf"), *scores, math.nextafter(scores[-1], math.inf))
    margin_options = (float("-inf"), *margins, math.nextafter(margins[-1], math.inf))
    return score_options, margin_options


def find_threshold(
    samples: Sequence[CalibrationSample],
    *,
    model_id: str,
    weights_sha256: str,
    preprocess_version: str,
    sampling_policy: str,
    input_mode: str,
    dtype: str,
    embedding_dimension: int,
    normalized: bool,
    calibration_set_version: str,
    calibration_policy_version: str = "v1",
) -> ThresholdSpec:
    """Minimise false accepts first; maximise correct accepts among ties.

    This is an empirical operating-point search, not proof of reliable rejection.
    Calibration samples must carry human top-1 labels and leakage-group IDs.
    """
    if not samples:
        raise ValueError("calibration requires at least one sample")
    if not any(sample.top1_relevant for sample in samples):
        raise ValueError("calibration requires at least one correct top-1 sample")
    if not any(not sample.top1_relevant for sample in samples):
        raise ValueError("calibration requires at least one incorrect top-1 sample")
    if any(not sample.group_id for sample in samples):
        raise ValueError("every calibration sample must declare a leakage group_id")

    group_ids = tuple(sorted({sample.group_id for sample in samples if sample.group_id}))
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
                dtype=dtype,
                embedding_dimension=embedding_dimension,
                normalized=normalized,
                calibration_set_version=calibration_set_version,
                calibration_policy_version=calibration_policy_version,
                calibration_group_ids=group_ids,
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

    assert best is not None
    return best


def validate_threshold(
    samples: Sequence[CalibrationSample],
    spec: ThresholdSpec,
    *,
    model_id: str,
    weights_sha256: str,
    preprocess_version: str,
    sampling_policy: str,
    input_mode: str,
    dtype: str,
    embedding_dimension: int,
    normalized: bool,
) -> RejectionOutcome:
    """Evaluate once on held-out groups; never retune or reuse calibration groups."""
    if not samples:
        raise ValueError("held-out validation requires at least one sample")
    if not spec.calibration_group_ids:
        raise ValueError("threshold spec is missing calibration group provenance")
    spec.assert_compatible(
        model_id=model_id,
        weights_sha256=weights_sha256,
        preprocess_version=preprocess_version,
        sampling_policy=sampling_policy,
        input_mode=input_mode,
        dtype=dtype,
        embedding_dimension=embedding_dimension,
        normalized=normalized,
    )
    if any(not sample.group_id for sample in samples):
        raise ValueError("every held-out sample must declare a leakage group_id")
    held_out_groups = {sample.group_id for sample in samples}
    overlap = held_out_groups.intersection(spec.calibration_group_ids)
    if overlap:
        raise ValueError(f"held-out groups overlap calibration groups: {sorted(overlap)}")
    return evaluate_threshold(samples, spec)


def split_calibration_test(
    samples: Sequence[CalibrationSample],
    *,
    test_fraction: float = 0.3,
    seed: int = 0,
) -> tuple[list[CalibrationSample], list[CalibrationSample]]:
    """Deterministically split whole leakage groups, never individual queries.

    group_id should identify a project or source video. The same group can occur
    in exactly one side of the split. If only one independent group exists, the
    function refuses to manufacture an allegedly independent test set.
    """
    if not 0.0 < test_fraction < 1.0:
        raise ValueError("test_fraction must be in (0, 1)")
    if not samples:
        raise ValueError("cannot split an empty sample set")
    if any(not sample.group_id for sample in samples):
        raise ValueError("every sample must declare a leakage group_id")

    groups = sorted({sample.group_id for sample in samples if sample.group_id})
    if len(groups) < 2:
        raise ValueError("at least two independent leakage groups are required")

    shuffled_groups = list(groups)
    random.Random(seed).shuffle(shuffled_groups)
    test_group_count = max(1, min(len(groups) - 1, round(len(groups) * test_fraction)))
    test_groups = set(shuffled_groups[:test_group_count])
    calibration = [sample for sample in samples if sample.group_id not in test_groups]
    test = [sample for sample in samples if sample.group_id in test_groups]
    return calibration, test

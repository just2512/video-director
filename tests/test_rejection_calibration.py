# -*- coding: utf-8 -*-
"""Contracts for rejection threshold calibration; no production routing is enabled."""
from __future__ import annotations

import pytest

from video_director.rejection_calibration import (
    CalibrationSample,
    RejectionOutcome,
    ThresholdSpec,
    evaluate_threshold,
    find_threshold,
    split_calibration_test,
    validate_threshold,
)


def _sample(score: float, margin: float, relevant: bool, group: str = "calib-project") -> CalibrationSample:
    return CalibrationSample(score, margin, relevant, group_id=group)


def _spec(
    min_score: float,
    min_margin: float,
    *,
    groups: tuple[str, ...] = ("calib-project",),
) -> ThresholdSpec:
    return ThresholdSpec(
        min_top1_score=min_score,
        min_top1_top2_margin=min_margin,
        model_id="fake-model",
        weights_sha256="a" * 64,
        preprocess_version="pre1",
        sampling_policy="midpoint",
        input_mode="frame_aggregate",
        dtype="float32",
        embedding_dimension=1024,
        normalized=True,
        calibration_set_version="calib1",
        calibration_policy_version="v1",
        calibration_group_ids=groups,
    )


def _find(samples: list[CalibrationSample]) -> ThresholdSpec:
    return find_threshold(
        samples,
        model_id="fake-model",
        weights_sha256="a" * 64,
        preprocess_version="pre1",
        sampling_policy="midpoint",
        input_mode="frame_aggregate",
        dtype="float32",
        embedding_dimension=1024,
        normalized=True,
        calibration_set_version="calib1",
    )


def test_evaluate_threshold_counts_four_outcomes_and_uses_standard_rate_denominators():
    samples = [
        _sample(0.9, 0.4, True),
        _sample(0.8, 0.3, True),
        _sample(0.7, 0.05, False),
        _sample(0.3, 0.01, False),
    ]
    outcome = evaluate_threshold(samples, _spec(0.75, 0.1))
    assert outcome == RejectionOutcome(
        correct_accept=2, false_accept=0, correct_reject=2, false_reject=0
    )
    assert outcome.false_accept_rate == 0.0
    assert outcome.false_reject_rate == 0.0
    assert outcome.correct_accept_rate == 1.0
    assert outcome.accepted_coverage == 0.5
    assert outcome.accepted_precision == 1.0


def test_rejection_rates_use_actual_negative_and_positive_class_denominators():
    outcome = RejectionOutcome(
        correct_accept=2,
        false_accept=1,
        correct_reject=3,
        false_reject=2,
    )
    assert outcome.false_accept_rate == 0.25  # FA / (FA + CR)
    assert outcome.false_reject_rate == 0.5  # FR / (FR + CA)
    assert outcome.correct_accept_rate == 0.5  # CA / (CA + FR)
    assert outcome.accepted_coverage == 3 / 8
    assert outcome.accepted_precision == 2 / 3


def test_find_threshold_separable_achiever_zero_false_accept():
    samples = [
        _sample(0.9, 0.4, True),
        _sample(0.8, 0.3, True),
        _sample(0.6, 0.1, False),
        _sample(0.4, 0.02, False),
    ]
    outcome = evaluate_threshold(samples, _find(samples))
    assert outcome.false_accept == 0
    assert outcome.correct_accept == 2


def test_find_threshold_uses_margin_to_reject_confusable_high_score_negative():
    samples = [
        _sample(0.9, 0.4, True),
        _sample(0.55, 0.35, True),
        _sample(0.8, 0.05, False),
    ]
    outcome = evaluate_threshold(samples, _find(samples))
    assert outcome.false_accept == 0
    assert outcome.correct_accept == 2


def test_find_threshold_can_reject_highest_scoring_hard_negative():
    # The incorrect sample is maximal on both axes. The search must still include
    # a threshold strictly above each observed maximum (not merely >= max).
    samples = [
        _sample(0.90, 0.30, True),
        _sample(0.95, 0.45, False),
        _sample(0.85, 0.25, False),
    ]
    spec = _find(samples)
    outcome = evaluate_threshold(samples, spec)
    assert outcome.false_accept == 0
    assert outcome.correct_accept == 0
    assert spec.min_top1_score > 0.95 or spec.min_top1_top2_margin > 0.45


def test_split_calibration_test_is_group_disjoint_and_reproducible():
    samples = [
        _sample(0.1, 0.01, False, "project-a"),
        _sample(0.2, 0.02, True, "project-a"),
        _sample(0.3, 0.03, False, "project-b"),
        _sample(0.4, 0.04, True, "project-b"),
        _sample(0.5, 0.05, False, "project-c"),
        _sample(0.6, 0.06, True, "project-c"),
        _sample(0.7, 0.07, False, "project-d"),
        _sample(0.8, 0.08, True, "project-d"),
    ]
    calibration, test = split_calibration_test(samples, test_fraction=0.25, seed=9)
    calibration_groups = {sample.group_id for sample in calibration}
    test_groups = {sample.group_id for sample in test}
    assert len(calibration) + len(test) == len(samples)
    assert calibration_groups.isdisjoint(test_groups)
    assert split_calibration_test(samples, test_fraction=0.25, seed=9) == (calibration, test)
    # This is a group split, not a score-sorted tail split.
    assert len(test_groups) == 1
    assert len(test) == 2


def test_split_refuses_missing_or_single_leakage_group():
    with pytest.raises(ValueError, match="group_id"):
        split_calibration_test([CalibrationSample(0.5, 0.1, True)])
    with pytest.raises(ValueError, match="two independent"):
        split_calibration_test([_sample(0.5, 0.1, True), _sample(0.6, 0.2, False)])


def test_validate_threshold_requires_held_out_group_and_matching_fingerprint():
    calibration = [
        _sample(0.9, 0.4, True, "calibration-project"),
        _sample(0.5, 0.1, False, "calibration-project"),
    ]
    spec = _find(calibration)
    held_out = [_sample(0.95, 0.45, True, "held-out-project"), _sample(0.45, 0.05, False, "held-out-project")]
    outcome = validate_threshold(
        held_out,
        spec,
        model_id="fake-model",
        weights_sha256="a" * 64,
        preprocess_version="pre1",
        sampling_policy="midpoint",
        input_mode="frame_aggregate",
        dtype="float32",
        embedding_dimension=1024,
        normalized=True,
    )
    assert outcome.correct_accept == 1 and outcome.correct_reject == 1

    with pytest.raises(ValueError, match="overlap"):
        validate_threshold(
            calibration,
            spec,
            model_id="fake-model",
            weights_sha256="a" * 64,
            preprocess_version="pre1",
            sampling_policy="midpoint",
            input_mode="frame_aggregate",
            dtype="float32",
            embedding_dimension=1024,
            normalized=True,
        )
    with pytest.raises(ValueError, match="fingerprint"):
        validate_threshold(
            held_out,
            spec,
            model_id="other-model",
            weights_sha256="a" * 64,
            preprocess_version="pre1",
            sampling_policy="midpoint",
            input_mode="frame_aggregate",
            dtype="float32",
            embedding_dimension=1024,
            normalized=True,
        )


def test_find_threshold_requires_both_classes_and_groups():
    with pytest.raises(ValueError, match="incorrect top-1"):
        _find([_sample(0.9, 0.4, True), _sample(0.8, 0.3, True)])
    with pytest.raises(ValueError, match="group_id"):
        find_threshold(
            [CalibrationSample(0.9, 0.4, True), CalibrationSample(0.2, 0.1, False)],
            model_id="fake-model",
            weights_sha256="a" * 64,
            preprocess_version="pre1",
            sampling_policy="midpoint",
            input_mode="frame_aggregate",
            dtype="float32",
            embedding_dimension=1024,
            normalized=True,
            calibration_set_version="calib1",
        )


@pytest.mark.parametrize(
    ("field", "value", "message"),
    [
        ("dtype", "", "dtype"),
        ("embedding_dimension", 0, "embedding_dimension"),
        ("embedding_dimension", True, "embedding_dimension"),
        ("normalized", 1, "normalized"),
    ],
)
def test_threshold_requires_valid_vector_representation_identity(field, value, message):
    values = {
        "min_top1_score": 0.5,
        "min_top1_top2_margin": 0.1,
        "model_id": "fake-model",
        "weights_sha256": "a" * 64,
        "preprocess_version": "pre1",
        "sampling_policy": "midpoint",
        "input_mode": "frame_aggregate",
        "dtype": "float32",
        "embedding_dimension": 1024,
        "normalized": True,
        "calibration_set_version": "calib1",
    }
    values[field] = value
    with pytest.raises(ValueError, match=message):
        ThresholdSpec(**values)


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("dtype", "float16"),
        ("embedding_dimension", 768),
        ("normalized", False),
    ],
)
def test_validate_threshold_rejects_changed_vector_representation(field, value):
    calibration = [
        _sample(0.9, 0.4, True, "calibration-project"),
        _sample(0.5, 0.1, False, "calibration-project"),
    ]
    spec = _find(calibration)
    actual = {
        "model_id": "fake-model",
        "weights_sha256": "a" * 64,
        "preprocess_version": "pre1",
        "sampling_policy": "midpoint",
        "input_mode": "frame_aggregate",
        "dtype": "float32",
        "embedding_dimension": 1024,
        "normalized": True,
    }
    actual[field] = value
    with pytest.raises(ValueError, match="fingerprint"):
        validate_threshold(
            [
                _sample(0.95, 0.45, True, "held-out-project"),
                _sample(0.45, 0.05, False, "held-out-project"),
            ],
            spec,
            **actual,
        )


def test_sample_rejects_nonfinite_and_invalid_labels():
    with pytest.raises(ValueError, match="finite"):
        CalibrationSample(float("nan"), 0.1, True)
    with pytest.raises(ValueError, match="boolean"):
        CalibrationSample(0.5, 0.1, 1)


def test_threshold_fingerprint_requires_sha256_and_supported_input_mode():
    with pytest.raises(ValueError, match="SHA-256"):
        ThresholdSpec(
            0.5, 0.1, "m", "not-a-sha", "p", "s",
            "frame_aggregate", "float32", 1024, True, "c",
        )
    with pytest.raises(ValueError, match="input_mode"):
        ThresholdSpec(
            0.5, 0.1, "m", "a" * 64, "p", "s",
            "unknown", "float32", 1024, True, "c",
        )

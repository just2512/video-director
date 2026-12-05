# -*- coding: utf-8 -*-
"""Tests for rejection threshold calibration (synthetic labels only)."""
from __future__ import annotations

from video_director.rejection_calibration import (
    CalibrationSample,
    RejectionOutcome,
    ThresholdSpec,
    evaluate_threshold,
    find_threshold,
    split_calibration_test,
    validate_threshold,
)


def _spec(min_score: float, min_margin: float) -> ThresholdSpec:
    return ThresholdSpec(
        min_top1_score=min_score,
        min_top1_top2_margin=min_margin,
        model_id="fake-model",
        weights_sha256="a" * 64,
        preprocess_version="pre1",
        sampling_policy="midpoint",
        input_mode="frame_aggregate",
        calibration_set_version="calib1",
        calibration_policy_version="v1",
    )


def test_evaluate_threshold_counts_four_outcomes():
    samples = [
        CalibrationSample(0.9, 0.4, True),
        CalibrationSample(0.8, 0.3, True),
        CalibrationSample(0.7, 0.05, False),
        CalibrationSample(0.3, 0.01, False),
    ]
    spec = _spec(min_score=0.75, min_margin=0.1)
    outcome = evaluate_threshold(samples, spec)
    assert outcome == RejectionOutcome(
        correct_accept=2, false_accept=0, correct_reject=2, false_reject=0
    )


def test_find_threshold_separable_achiever_zero_false_accept():
    samples = [
        CalibrationSample(0.9, 0.4, True),
        CalibrationSample(0.8, 0.3, True),
        CalibrationSample(0.6, 0.1, False),
        CalibrationSample(0.4, 0.02, False),
    ]
    spec = find_threshold(
        samples,
        model_id="fake-model",
        weights_sha256="a" * 64,
        preprocess_version="pre1",
        sampling_policy="midpoint",
        input_mode="frame_aggregate",
        calibration_set_version="calib1",
    )
    outcome = evaluate_threshold(samples, spec)
    assert outcome.false_accept == 0
    assert outcome.correct_accept == 2


def test_find_threshold_prefers_rejecting_confusable_hard_negative():
    # The hard-negative has a high score but a low margin: ranking "wins" it, but
    # the decision boundary should still reject it rather than auto-accept it.
    samples = [
        CalibrationSample(0.9, 0.4, True),
        CalibrationSample(0.55, 0.35, True),
        CalibrationSample(0.8, 0.05, False),
    ]
    spec = find_threshold(
        samples,
        model_id="fake-model",
        weights_sha256="a" * 64,
        preprocess_version="pre1",
        sampling_policy="midpoint",
        input_mode="frame_aggregate",
        calibration_set_version="calib1",
    )
    outcome = evaluate_threshold(samples, spec)
    assert outcome.false_accept == 0
    assert outcome.correct_accept == 2


def test_split_calibration_test_disjoint_and_reproducible():
    samples = [
        CalibrationSample(score, margin, flag)
        for score, margin, flag in [
            (0.1, 0.0, False),
            (0.2, 0.0, False),
            (0.3, 0.0, True),
            (0.4, 0.0, True),
            (0.5, 0.0, True),
            (0.6, 0.0, True),
        ]
    ]
    calib, test = split_calibration_test(samples, test_fraction=0.3, seed=0)
    assert len(calib) + len(test) == len(samples)
    assert set((s.top1_score, s.top1_top2_margin) for s in calib).isdisjoint(
        (s.top1_score, s.top1_top2_margin) for s in test
    )
    # reproducibility
    calib2, test2 = split_calibration_test(samples, test_fraction=0.3, seed=0)
    assert calib == calib2 and test == test2


def test_validate_threshold_is_held_out_evaluation():
    spec = _spec(min_score=0.75, min_margin=0.1)
    test = [CalibrationSample(0.9, 0.4, True), CalibrationSample(0.5, 0.0, False)]
    outcome = validate_threshold(test, spec)
    assert outcome.correct_accept == 1 and outcome.correct_reject == 1


def test_threshold_spec_binds_model_fingerprint():
    samples = [CalibrationSample(0.9, 0.4, True)]
    base = dict(
        model_id="fake-model",
        weights_sha256="a" * 64,
        preprocess_version="pre1",
        sampling_policy="midpoint",
        input_mode="frame_aggregate",
        calibration_set_version="calib1",
    )
    spec_a = find_threshold(samples, **base)
    spec_b = find_threshold(samples, **{**base, "model_id": "other-model"})
    assert spec_a.model_id == "fake-model"
    assert spec_b.model_id == "other-model"
    assert spec_a.weights_sha256 == "a" * 64
    assert spec_a.input_mode == "frame_aggregate"
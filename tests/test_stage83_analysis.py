"""Regression tests for Stage 8.3 pattern analysis semantics."""

from __future__ import annotations

import hashlib
import math
from datetime import datetime, timedelta, timezone

from sqlalchemy import func, select

from discovery.database.models import (
    Channel,
    ChannelSnapshot,
    PatternCounterexample,
    PatternHypothesis,
    PatternRun,
    Video,
    VideoFeatureRecord,
    VideoMetadataSnapshot,
    VideoSnapshot,
)
from discovery.patterns import analysis as A
from discovery.patterns.dataset import PatternAnalysisConfig
from tests.stage81_helpers import stage8_config

UTC = timezone.utc
T0 = datetime(2026, 1, 1, 12, 0, tzinfo=UTC)
TOPIC = "https://en.wikipedia.org/wiki/Technology"


def _config(**overrides: object) -> PatternAnalysisConfig:
    values: dict[str, object] = {
        "min_group_videos": 2,
        "min_group_channels": 2,
        "min_support_channels": 2,
        "bootstrap_iterations": 20,
        "max_analysis_seconds": 30.0,
        "holdout_fraction": 0.0,
        "min_data_confidence": 0.0,
        "random_seed": 42,
    }
    values.update(overrides)
    return PatternAnalysisConfig(**values)


def _seed(
    database,
    specs: list[tuple[str, str, str, bool]],
    *,
    as_of: datetime = T0,
    hash_by_video: dict[str, str] | None = None,
) -> None:
    channels = sorted({channel_id for _vid, channel_id, _title, _fast in specs})
    published_at = as_of - timedelta(days=2)
    with database.session() as session:
        for channel_id in channels:
            session.add(
                Channel(
                    channel_id=channel_id,
                    title=channel_id,
                    tracked=True,
                    created_at=as_of,
                    updated_at=as_of,
                )
            )
            session.flush()
            session.add(
                ChannelSnapshot(
                    channel_id=channel_id,
                    run_id=None,
                    captured_at=as_of,
                    subscriber_count=5000,
                    video_count=50,
                    total_views=100000,
                )
            )
        for video_id, channel_id, title, fast in specs:
            session.add(
                Video(
                    video_id=video_id,
                    channel_id=channel_id,
                    channel_title=channel_id,
                    title=title,
                    description="desc",
                    published_at=published_at,
                    duration="PT1M",
                    duration_seconds=60,
                    video_url="https://www.youtube.com/watch?v=" + video_id,
                    format="long_form",
                    format_is_estimate=False,
                    created_at=as_of,
                    updated_at=as_of,
                )
            )
            session.flush()
            session.add(
                VideoMetadataSnapshot(
                    video_id=video_id,
                    run_id=None,
                    captured_at=as_of - timedelta(hours=1),
                    title=title,
                    description="desc",
                    format="long_form",
                    format_is_estimate=False,
                    channel_id=channel_id,
                    tags=["a"],
                    topic_categories=[TOPIC],
                )
            )
            session.add(
                VideoSnapshot(
                    video_id=video_id,
                    captured_at=as_of - timedelta(hours=2),
                    view_count=100,
                    like_count=None,
                    comment_count=None,
                )
            )
            session.add(
                VideoSnapshot(
                    video_id=video_id,
                    captured_at=as_of,
                    view_count=1100 if fast else 110,
                    like_count=None,
                    comment_count=None,
                )
            )
            if hash_by_video is not None and video_id in hash_by_video:
                hash_hex = hash_by_video[video_id]
                session.add(
                    VideoFeatureRecord(
                        video_id=video_id,
                        feature_type="image_perceptual_hash",
                        feature_version="1",
                        algorithm_version="test-hash-v1",
                        source_kind="manual",
                        source_ref=None,
                        source_hash=hashlib.sha256(video_id.encode("utf-8")).hexdigest(),
                        thumbnail_asset_sha256=None,
                        thumbnail_observation_id=None,
                        extracted_at=as_of - timedelta(hours=1),
                        input_as_of=as_of - timedelta(hours=2),
                        strict_as_of_eligible=True,
                        confidence=1.0,
                        result={"hash_hex": hash_hex},
                        result_hash=hashlib.sha256(hash_hex.encode("utf-8")).hexdigest(),
                        provenance={"test": True},
                    )
                )


def _balanced_specs(
    *,
    fast_title: str = "plain title",
    control_title: str = "Why? Top 10 NOW!!!!",
    channels: int = 4,
    per_channel: int = 2,
) -> list[tuple[str, str, str, bool]]:
    specs: list[tuple[str, str, str, bool]] = []
    for index in range(channels):
        for offset in range(per_channel):
            channel = f"f{index}"
            specs.append(
                (f"fast_{index:02d}_{offset:02d}", channel, fast_title, True)
            )
            control_channel = f"c{index}"
            specs.append(
                (
                    f"ctrl_{index:02d}_{offset:02d}",
                    control_channel,
                    control_title,
                    False,
                )
            )
    return specs


def _hypothesis_by_feature(
    hypotheses: list[dict[str, object]],
    feature_name: str,
    **definition_filters: object,
) -> dict[str, object]:
    matches = []
    for hypothesis in hypotheses:
        definition = hypothesis.get("definition") or {}
        if not isinstance(definition, dict):
            continue
        if definition.get("feature_name") != feature_name:
            continue
        if all(
            definition.get(key) == value
            for key, value in definition_filters.items()
        ):
            matches.append(hypothesis)
    assert matches, f"hypothesis for {feature_name} not found"
    return matches[0]


def _title_for(database, video_id: str) -> str:
    with database.session() as session:
        title = session.scalars(
            select(VideoMetadataSnapshot.title)
            .where(VideoMetadataSnapshot.video_id == video_id)
            .order_by(VideoMetadataSnapshot.id.desc())
            .limit(1)
        ).first()
    assert title is not None
    return str(title)


def test_negative_boolean_and_categorical_associations_keep_literal_counterexamples(
    database,
):
    hash_fast = "f" * 16
    hash_control = "c" * 16
    specs = _balanced_specs()
    hash_by_video = {
        video_id: hash_fast if fast else hash_control
        for video_id, _channel, _title, fast in specs
    }
    _seed(database, specs, hash_by_video=hash_by_video)
    cfg = _config(max_counterexamples=12)
    engine = A.PatternAnalysisEngine(database, cfg, clock=lambda: T0)
    result = engine.analyze(T0, cfg)
    assert result.status == "completed"

    boolean_hypothesis = _hypothesis_by_feature(
        result.hypotheses, "title_has_question", direction="negative"
    )
    assert boolean_hypothesis["association"]["prevalence_difference"] < 0
    boolean_counterexamples = engine.list_counterexamples(
        hypothesis_id=int(boolean_hypothesis["id"])
    )
    by_category: dict[str, list[dict[str, object]]] = {}
    for row in boolean_counterexamples:
        by_category.setdefault(str(row["category"]), []).append(row)
    assert by_category.get("control_with_feature")
    assert by_category.get("success_without_feature")
    for row in by_category["control_with_feature"]:
        video_id = str(row["video_id"])
        assert video_id.startswith("ctrl_")
        assert "?" in _title_for(database, video_id)
    for row in by_category["success_without_feature"]:
        video_id = str(row["video_id"])
        assert video_id.startswith("fast_")
        assert "?" not in _title_for(database, video_id)

    categorical_hypothesis = _hypothesis_by_feature(
        result.hypotheses,
        "thumbnail_phash",
        phash_value=hash_control,
        direction="negative",
    )
    categorical_counterexamples = engine.list_counterexamples(
        hypothesis_id=int(categorical_hypothesis["id"])
    )
    categorical_by_category: dict[str, list[dict[str, object]]] = {}
    for row in categorical_counterexamples:
        categorical_by_category.setdefault(str(row["category"]), []).append(row)
    assert categorical_by_category.get("control_with_feature")
    assert categorical_by_category.get("success_without_feature")
    for row in categorical_by_category["control_with_feature"]:
        video_id = str(row["video_id"])
        assert video_id.startswith("ctrl_")
        assert hash_by_video[video_id] == hash_control
    for row in categorical_by_category["success_without_feature"]:
        video_id = str(row["video_id"])
        assert video_id.startswith("fast_")
        assert hash_by_video[video_id] != hash_control


def test_numeric_supporting_metrics_share_one_threshold_rule(database):
    specs: list[tuple[str, str, str, bool]] = []
    for index in range(4):
        for offset in range(4):
            if index < 2:
                title = "A"  # length 1
            else:
                title = "A" * 30
            specs.append(
                (f"fast_{index:02d}_{offset:02d}", f"f{index}", title, True)
            )
            specs.append(
                (
                    f"ctrl_{index:02d}_{offset:02d}",
                    f"c{index}",
                    "B" * 10,
                    False,
                )
            )
    _seed(database, specs)
    cfg = _config(min_numeric_effect=0.3)
    engine = A.PatternAnalysisEngine(database, cfg, clock=lambda: T0)
    result = engine.analyze(T0, cfg)
    assert result.status == "completed"

    hypothesis = _hypothesis_by_feature(
        result.hypotheses, "title_char_count", direction="positive"
    )
    observed = hypothesis["observed_facts"]
    # Discovery median is 10: the 8 long-title fast videos on f2/f3 are the
    # direction-supporting side, not all 16 fast videos or all 4 channels.
    assert hypothesis["supporting_videos"] == 8
    assert hypothesis["supporting_channels"] == 2
    assert observed["supporting_videos"] == 8
    assert observed["supporting_channels"] == 2

    snapshots = engine.list_snapshots(hypothesis_id=int(hypothesis["id"]))
    assert snapshots
    assert snapshots[0]["summary"]["supporting_videos"] == 8
    assert snapshots[0]["summary"]["supporting_channels"] == 2

    validations = engine.list_validations(
        hypothesis_id=int(hypothesis["id"])
    )
    channel_validation = next(
        row for row in validations if row["method"] == "channel_independence"
    )
    assert channel_validation["statistic_value"] == 2.0
    assert channel_validation["passed"] is True
    details = channel_validation["details"]
    assert details["top_channel"] in {"f2", "f3"}
    assert details["top_channel_share"] == 0.5
    assert details["dominant_channel"] is False
    assert "limited_independent_channels" not in hypothesis["limitations"]


def _holdout_channel(
    channels: list[str],
    group: str,
    *,
    seed: int = 42,
    fraction: float = 0.3,
) -> str:
    ordered = sorted(
        channels,
        key=lambda channel: hashlib.sha256(
            f"{seed}:{group}:{channel}".encode("utf-8")
        ).hexdigest(),
    )
    count = max(1, int(math.ceil(len(ordered) * fraction)))
    count = min(count, len(ordered) - 1)
    return ordered[:count][0]


def test_insufficient_holdout_sample_never_marks_hypothesis_supported(database):
    fast_channels = ["f0", "f1", "f2"]
    control_channels = ["c0", "c1", "c2"]
    holdout_fast = _holdout_channel(fast_channels, "fast_growing")
    holdout_control = _holdout_channel(control_channels, "control")
    specs: list[tuple[str, str, str, bool]] = []
    for channel in fast_channels:
        count = 1 if channel == holdout_fast else 8
        for index in range(count):
            specs.append(
                (f"fast_{channel}_{index:02d}", channel, "plain title", True)
            )
    for channel in control_channels:
        count = 1 if channel == holdout_control else 8
        for index in range(count):
            specs.append(
                (
                    f"ctrl_{channel}_{index:02d}",
                    channel,
                    "Why? Top 10",
                    False,
                )
            )
    _seed(database, specs)
    cfg = _config(holdout_fraction=0.3)
    engine = A.PatternAnalysisEngine(database, cfg, clock=lambda: T0)
    result = engine.analyze(T0, cfg)
    assert result.status == "completed"

    hypothesis = _hypothesis_by_feature(
        result.hypotheses, "title_has_question", direction="negative"
    )
    assert hypothesis["association"]["adjusted_p_value"] <= cfg.alpha
    assert hypothesis["observed_facts"]["holdout_success_n"] == 1
    assert hypothesis["observed_facts"]["holdout_control_n"] == 1
    assert hypothesis["observed_facts"]["holdout_available"] is False
    assert hypothesis["observed_facts"]["holdout_confirmed"] is None
    assert hypothesis["status"] == "emerging"
    assert hypothesis["validation_status"] == "discovery_only"
    assert hypothesis["status"] != "supported"

    validations = engine.list_validations(
        hypothesis_id=int(hypothesis["id"])
    )
    holdout = next(row for row in validations if row["method"] == "holdout")
    assert holdout["passed"] is None
    assert holdout["details"]["reason"] == "insufficient_holdout_sample"
    assert holdout["details"]["success_n"] == 1
    assert holdout["details"]["control_n"] == 1
    assert holdout["details"]["min_group_videos"] == 2


def test_stale_hypotheses_receive_new_versions_linked_to_parent(database):
    specs: list[tuple[str, str, str, bool]] = []
    for index in range(4):
        for offset in range(2):
            specs.append(
                (
                    f"fast_{index:02d}_{offset:02d}",
                    f"f{index}",
                    "Why? Top 10?",
                    True,
                )
            )
            control_title = (
                "Why? Top 10?" if offset == 0 else "plain title"
            )
            specs.append(
                (
                    f"ctrl_{index:02d}_{offset:02d}",
                    f"c{index}",
                    control_title,
                    False,
                )
            )
    _seed(database, specs)
    engine = A.PatternAnalysisEngine(database, _config(), clock=lambda: T0)
    first = engine.analyze(T0, _config())
    assert first.hypotheses
    first_keys = {str(item["hypothesis_key"]) for item in first.hypotheses}
    first_by_key = {
        str(item["hypothesis_key"]): item for item in first.hypotheses
    }

    strict = _config(min_prevalence_difference=1.0, min_numeric_effect=99.0)
    second = engine.analyze(T0, strict)
    assert second.run_id != first.run_id
    assert {str(item["hypothesis_key"]) for item in second.hypotheses} == first_keys
    for hypothesis in second.hypotheses:
        key = str(hypothesis["hypothesis_key"])
        parent = first_by_key[key]
        assert hypothesis["version"] == 2
        assert hypothesis["parent_hypothesis_id"] == parent["id"]
        assert hypothesis["status"] in {"weakened", "rejected", "insufficient_data"}
        assert hypothesis["validation_status"] == "weakened_below_threshold"
        assert hypothesis["validation_status"] != "holdout_supported"
    changed_keys = {
        str(item["hypothesis_key"])
        for item in second.hypotheses
        if item["status"] in {"weakened", "rejected"}
    }
    assert changed_keys
    key = sorted(changed_keys)[0]
    history = engine.hypothesis_history(key)
    assert [row["version"] for row in history] == [1, 2]
    assert history[0]["status"] == first_by_key[key]["status"]
    assert history[1]["parent_hypothesis_id"] == history[0]["id"]


def test_max_counterexamples_is_a_total_cap(database):
    _seed(database, _balanced_specs())
    cfg = _config(max_counterexamples=1)
    engine = A.PatternAnalysisEngine(database, cfg, clock=lambda: T0)
    result = engine.analyze(T0, cfg)
    assert result.hypotheses
    with database.session() as session:
        for hypothesis in result.hypotheses:
            rows = session.scalars(
                select(PatternCounterexample).where(
                    PatternCounterexample.hypothesis_id == int(hypothesis["id"])
                )
            ).all()
            assert len(rows) == 1
            assert rows[0].category == "alternative_explanation"


def test_positional_config_and_aliases_are_compatible(database, tmp_path):
    _seed(database, _balanced_specs())
    cfg = _config(bootstrap_iterations=10, max_counterexamples=2)
    engine = A.PatternAnalysisEngine(database, cfg, clock=lambda: T0)
    assert engine.analysis_config is cfg
    result = engine.analyze(T0, cfg)
    assert result.hypotheses

    stage8 = stage8_config(
        tmp_path,
        pattern_bootstrap_iterations=20,
        pattern_min_group_videos=2,
        pattern_min_group_channels=2,
    )
    stage8_engine = A.PatternAnalysisEngine(database, stage8, clock=lambda: T0)
    assert stage8_engine.analysis_config.bootstrap_iterations == 20
    assert stage8_engine.stage8_config is stage8

    method_aliases = [
        engine.run(T0, cfg),
        engine.calculate(T0, cfg),
        engine.detect_patterns(T0, cfg),
    ]
    for alias_result in method_aliases:
        assert alias_result.run_id == result.run_id
        assert alias_result.run_key == result.run_key
        assert alias_result.reused_existing is True

    function_aliases = [
        A.analyze_patterns(database, T0, cfg, clock=lambda: T0),
        A.run_pattern_analysis(database, T0, cfg, clock=lambda: T0),
        A.detect_patterns(database, T0, cfg, clock=lambda: T0),
        A.analyze(database, T0, cfg, clock=lambda: T0),
    ]
    for alias_result in function_aliases:
        assert alias_result.run_id == result.run_id
        assert alias_result.run_key == result.run_key
        assert alias_result.reused_existing is True


def test_run_key_is_idempotent_and_reuses_persisted_rows(database):
    _seed(database, _balanced_specs())
    cfg = _config()
    engine = A.PatternAnalysisEngine(database, cfg, clock=lambda: T0)
    first = engine.analyze(T0, cfg)
    assert first.reused_existing is False
    assert first.hypotheses
    second = engine.analyze(T0, cfg)
    assert second.reused_existing is True
    assert second.run_id == first.run_id
    assert second.run_key == first.run_key
    assert second.hypothesis_ids == first.hypothesis_ids
    assert second.observation_ids == first.observation_ids
    assert second.evidence_ids == first.evidence_ids
    assert second.counterexample_ids == first.counterexample_ids
    assert second.validation_ids == first.validation_ids
    assert second.snapshot_ids == first.snapshot_ids
    with database.session() as session:
        assert session.scalar(select(func.count()).select_from(PatternRun)) == 1
        assert (
            session.scalar(select(func.count()).select_from(PatternHypothesis))
            == len(first.hypotheses)
        )
        rows = session.scalars(select(PatternHypothesis)).all()
        assert all(row.pattern_run_id == first.run_id for row in rows)

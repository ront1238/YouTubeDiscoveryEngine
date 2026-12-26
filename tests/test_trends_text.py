from __future__ import annotations

from datetime import datetime, timedelta, timezone

from discovery.trends import (
    TrendConfig,
    build_groups,
    extract_title_features,
    normalize_tag,
    normalize_tags,
    score_pair,
)
from discovery.trends.types import TrendVideo

UTC = timezone.utc
AS_OF = datetime(2026, 1, 1, 12, 0, 0, tzinfo=UTC)


def tv(
    video_id: str,
    title: str,
    *,
    channel_id: str = "c1",
    tags=(),
    category_id: str | None = "27",
    video_format: str = "short_candidate",
    language: str | None = "en",
    duration_seconds: int | None = 60,
    config: TrendConfig | None = None,
) -> TrendVideo:
    config = config or TrendConfig()
    features = extract_title_features(title, config)
    return TrendVideo(
        video_id=video_id,
        title=title,
        channel_id=channel_id,
        published_at=AS_OF - timedelta(days=1),
        format=video_format,
        default_language=language,
        default_audio_language=None,
        language=language,
        category_id=category_id,
        duration_seconds=duration_seconds,
        tags=normalize_tags(list(tags), config),
        title_features=features,
        metadata_snapshot_id=abs(hash(video_id)) % 100000 + 1,
        video_snapshot_ids=(abs(hash(video_id)) % 100000 + 1,),
        latest_views=100,
        age_days=1.0,
        views_per_day=100.0,
        velocity_per_hour=None,
        acceleration_per_hour2=None,
        acceleration_direction="unknown",
        rapid_growth=None,
        accelerating=None,
        outlier=None,
        outlier_score=None,
        data_confidence=0.5,
    )


def test_title_normalization_removes_stopwords_technical_noise_and_numbers():
    config = TrendConfig()
    features = extract_title_features(
        "OFFICIAL VIDEO: The Best AI Tools for Teachers!! (2026) #Shorts", config
    )
    assert features.tokens == ("ai", "tools", "teachers")
    assert features.unigrams == frozenset({"ai", "tools", "teachers"})
    assert "ai tools" in features.phrases
    assert features.normalized_title.startswith("official video:")

    noise_only = extract_title_features("Official Shorts Video 4K 60fps #shorts", config)
    assert noise_only.tokens == ()
    assert noise_only.unigrams == frozenset()
    assert noise_only.phrases == frozenset()

    russian = extract_title_features("Лучшие ИИ инструменты для учителей", config)
    assert "для" not in russian.unigrams
    assert {"ии", "инструменты", "учителей"} <= russian.unigrams

    short_tokens = extract_title_features("A I x", config)
    # Single-character tokens and stopwords are removed.
    assert short_tokens.tokens == ()

    cjk = extract_title_features("猫の動画", config)
    assert cjk.tokens  # CJK runs are represented by character bigrams


def test_extra_stopwords_are_configurable():
    config = TrendConfig(extra_stopwords=("teachers", "инструменты"))
    features = extract_title_features("AI Tools for Teachers", config)
    assert "teachers" not in features.unigrams
    assert "ai" in features.unigrams
    ru = extract_title_features("ИИ инструменты", config)
    assert "инструменты" not in ru.unigrams


def test_tag_normalization_drops_noise_only_tags_and_canonicalizes_words():
    config = TrendConfig()
    assert normalize_tag("AI Tools", config) == "ai tools"
    assert normalize_tag("#Tools", config) == "tools"
    assert normalize_tag("Official Video", config) is None
    assert normalize_tag("   ", config) is None
    assert normalize_tag(123, config) is None
    assert normalize_tags(["AI Tools", "official video", "#Tools", "", None], config) == frozenset(
        {"ai tools", "tools"}
    )
    assert normalize_tags("not-a-list", config) == frozenset()


def test_similar_videos_are_compared_by_title_keywords_phrases_and_tags():
    config = TrendConfig()
    first = tv("v1", "AI Tools for Teachers", tags=["ai", "education"], channel_id="c1")
    second = tv("v2", "AI Tools for Students", tags=["ai", "education"], channel_id="c2")

    evidence = score_pair(first, second, config)
    assert evidence.accepted is True
    assert evidence.shared_unigrams == ("ai", "tools")
    assert evidence.shared_phrases == ("ai tools",)
    assert evidence.shared_tags == ("ai", "education")
    assert evidence.title_signal_units == 4.0  # two unigrams + phrase * 2
    assert evidence.semantic_signal == "title+tags"
    assert evidence.category_match is True
    assert evidence.format_match is True
    assert evidence.language_match is True
    assert evidence.duration_match is True
    assert evidence.score >= config.min_edge_score


def test_single_common_word_plus_generic_attributes_does_not_create_an_edge():
    config = TrendConfig()
    first = tv("v1", "Funny cat story", channel_id="c1", category_id="27")
    second = tv("v2", "Funny dog adventure", channel_id="c2", category_id="27")

    evidence = score_pair(first, second, config)
    assert evidence.shared_unigrams == ("funny",)
    assert evidence.title_signal_units == 1.0
    assert evidence.semantic_signal is None
    assert evidence.accepted is False
    # Generic category/format/language bonuses are not even applied without semantics.
    assert evidence.score == config.keyword_weight


def test_category_format_language_duration_alone_never_create_an_edge():
    config = TrendConfig()
    first = tv("v1", "Cooking pasta recipe", channel_id="c1")
    second = tv("v2", "Space telescope news", channel_id="c2")
    evidence = score_pair(first, second, config)
    assert evidence.semantic_signal is None
    assert evidence.accepted is False
    assert evidence.score == 0.0


def test_shared_bigram_or_two_shared_tags_are_sufficient_semantic_signals():
    config = TrendConfig()
    first = tv("v1", "Personal Finance Basics", channel_id="c1", tags=[])
    second = tv("v2", "Personal Finance Tips", channel_id="c2", tags=[])
    evidence = score_pair(first, second, config)
    assert evidence.shared_phrases == ("personal finance",)
    assert evidence.semantic_signal == "title"
    assert evidence.accepted is True

    tag_first = tv("t1", "Completely different alpha", channel_id="c1", tags=["ai", "tools"])
    tag_second = tv("t2", "Unrelated beta words", channel_id="c2", tags=["ai", "tools"])
    tag_evidence = score_pair(tag_first, tag_second, config)
    assert tag_evidence.shared_tags == ("ai", "tools")
    assert tag_evidence.semantic_signal == "tags"
    assert tag_evidence.accepted is True

    one_tag_first = tv("o1", "Alpha unique planet", channel_id="c1", tags=["ai"])
    one_tag_second = tv("o2", "Beta other galaxy", channel_id="c2", tags=["ai"])
    one_tag_evidence = score_pair(one_tag_first, one_tag_second, config)
    assert one_tag_evidence.semantic_signal is None
    assert one_tag_evidence.accepted is False


def test_build_groups_merges_multiple_signals_and_respects_min_channels():
    config = TrendConfig(min_videos_per_trend=3, min_channels_per_trend=2)
    videos = [
        tv("v1", "AI Tools for Teachers", channel_id="c1", tags=["ai", "education"]),
        tv("v2", "AI Tools for Students", channel_id="c2", tags=["ai", "education"], language="de"),
        tv(
            "v3",
            "AI Tools for Schools",
            channel_id="c3",
            tags=["ai", "education"],
            video_format="long_form",
            duration_seconds=900,
        ),
        tv("v4", "Cooking Pasta Recipe", channel_id="c1", tags=["cooking"], category_id="26"),
    ]
    groups = build_groups(videos, config)
    assert len(groups) == 1
    group = groups[0]
    assert {member.video_id for member in group.members} == {"v1", "v2", "v3"}
    assert len({member.channel_id for member in group.members}) == 3
    assert "ai" in group.label and ("tools" in group.label or "teachers" in group.label)
    assert group.trend_key
    assert all(evidence.matched_signals for evidence in group.evidence.values())
    assert group.evidence["v1"].similarity_score > 0

    # Single-channel group is rejected even when titles are very similar.
    single_channel = [
        tv("s1", "AI Tools for Teachers", channel_id="same", tags=["ai"]),
        tv("s2", "AI Tools for Students", channel_id="same", tags=["ai"]),
        tv("s3", "AI Tools for Schools", channel_id="same", tags=["ai"]),
    ]
    assert build_groups(single_channel, config) == []


def test_build_groups_rejects_one_common_word_and_requires_minimum_size():
    config = TrendConfig(min_videos_per_trend=3, min_channels_per_trend=2)
    one_word = [
        tv("v1", "Funny cat story", channel_id="c1"),
        tv("v2", "Funny dog adventure", channel_id="c2"),
        tv("v3", "Funny bird moment", channel_id="c3"),
    ]
    assert build_groups(one_word, config) == []

    two_videos = [
        tv("v1", "AI Tools for Teachers", channel_id="c1"),
        tv("v2", "AI Tools for Students", channel_id="c2"),
    ]
    assert build_groups(two_videos, config) == []
    relaxed = TrendConfig(min_videos_per_trend=2, min_channels_per_trend=2)
    groups = build_groups(two_videos, relaxed)
    assert len(groups) == 1
    assert {member.video_id for member in groups[0].members} == {"v1", "v2"}


def test_group_keys_and_labels_are_deterministic_for_same_input():
    config = TrendConfig(min_videos_per_trend=3, min_channels_per_trend=2)
    videos = [
        tv("v1", "AI Tools for Teachers", channel_id="c1", tags=["ai", "education"]),
        tv("v2", "AI Tools for Students", channel_id="c2", tags=["ai", "education"]),
        tv("v3", "AI Tools for Schools", channel_id="c3", tags=["ai", "education"]),
    ]
    first = build_groups(videos, config)
    second = build_groups(list(reversed(videos)), config)
    assert len(first) == len(second) == 1
    assert first[0].trend_key == second[0].trend_key
    assert first[0].label == second[0].label
    assert first[0].signature_terms == second[0].signature_terms

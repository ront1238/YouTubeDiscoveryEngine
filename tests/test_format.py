from __future__ import annotations

import pytest

from discovery.collector import classify_format, parse_duration_seconds, parse_video


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        ("PT1M", 60),
        ("PT1H2M3S", 3723),
        ("PT45S", 45),
        ("PT10M", 600),
        ("P1DT2H3M4S", 93784),
        ("PT0S", 0),
        ("P0D", 0),
        ("P2W", 1209600),
        (" PT5M ", 300),
        ("", None),
        ("   ", None),
        ("P", None),
        ("PT", None),
        ("P1DT", None),
        ("1M", None),
        ("PT1.5S", None),
        ("PT-5S", None),
        ("garbage", None),
        (None, None),
        (300, None),
    ],
)
def test_parse_duration_seconds_supports_iso8601_variants(value, expected):
    assert parse_duration_seconds(value) == expected


def test_classify_format_is_a_heuristic_and_never_claims_shorts_as_fact():
    assert classify_format(None, 180) == ("unknown", True)
    assert classify_format(0, 180) == ("short_candidate", True)
    assert classify_format(30, 180) == ("short_candidate", True)
    assert classify_format(180, 180) == ("short_candidate", True)
    assert classify_format(181, 180) == ("long_form", True)
    assert classify_format(300, 180) == ("long_form", True)
    # Configurable threshold.
    assert classify_format(300, 300) == ("short_candidate", True)
    assert classify_format(301, 300) == ("long_form", True)
    with pytest.raises(ValueError):
        classify_format(10, 0)
    with pytest.raises(ValueError):
        classify_format(-1, 180)
    with pytest.raises(TypeError):
        classify_format(True, 180)  # type: ignore[arg-type]


def _rich_video_item(duration="PT45S") -> dict:
    return {
        "id": "v1",
        "snippet": {
            "channelId": "c1",
            "channelTitle": "Channel",
            "title": "Rich video",
            "description": "Description",
            "publishedAt": "2026-01-01T10:00:00Z",
            "categoryId": "28",
            "defaultLanguage": "en",
            "defaultAudioLanguage": "en-US",
            "liveBroadcastContent": "none",
            "tags": ["ai", "tools"],
        },
        "contentDetails": {
            "duration": duration,
            "caption": "true",
            "definition": "hd",
            "licensedContent": True,
            "embeddable": False,
        },
        "topicDetails": {
            "topicCategories": [
                "https://en.wikipedia.org/wiki/Technology",
                "https://en.wikipedia.org/wiki/Artificial_intelligence",
            ]
        },
        "statistics": {"viewCount": "123", "likeCount": "4"},
    }


def test_parse_video_preserves_rich_available_metadata():
    parsed = parse_video(_rich_video_item("PT45S"), short_max_seconds=180)
    assert parsed is not None
    assert parsed.duration == "PT45S"
    assert parsed.duration_seconds == 45
    assert parsed.format == "short_candidate"
    assert parsed.format_is_estimate is True
    assert parsed.default_language == "en"
    assert parsed.default_audio_language == "en-US"
    assert parsed.category_id == "28"
    assert parsed.live_broadcast_content == "none"
    assert parsed.definition == "hd"
    assert parsed.has_captions is True
    assert parsed.licensed_content is True
    assert parsed.embeddable is False
    assert parsed.tags == ("ai", "tools")
    assert parsed.topic_categories == (
        "https://en.wikipedia.org/wiki/Technology",
        "https://en.wikipedia.org/wiki/Artificial_intelligence",
    )
    assert parsed.stats is not None
    assert (parsed.stats.view_count, parsed.stats.like_count, parsed.stats.comment_count) == (123, 4, None)


def test_parse_video_threshold_is_configurable_and_unknown_is_not_long_form():
    parsed_300 = parse_video(_rich_video_item("PT5M"), short_max_seconds=300)
    parsed_180 = parse_video(_rich_video_item("PT5M"), short_max_seconds=180)
    assert parsed_300 is not None and parsed_300.format == "short_candidate"
    assert parsed_180 is not None and parsed_180.format == "long_form"
    assert parsed_180.duration_seconds == 300
    assert parsed_180.format_is_estimate is True

    no_duration = parse_video({"id": "v2", "snippet": {"title": "No duration"}})
    assert no_duration is not None
    assert no_duration.duration is None
    assert no_duration.duration_seconds is None
    assert no_duration.format == "unknown"
    assert no_duration.format_is_estimate is True

    invalid_duration = parse_video(_rich_video_item("not-a-duration"))
    assert invalid_duration is not None
    assert invalid_duration.duration == "not-a-duration"
    assert invalid_duration.duration_seconds is None
    assert invalid_duration.format == "unknown"


def test_parse_video_missing_language_and_optional_metadata_stay_none():
    parsed = parse_video(
        {
            "id": "v2",
            "snippet": {"channelId": "c1", "title": "Minimal"},
            "statistics": {"viewCount": "0"},
        }
    )
    assert parsed is not None
    assert parsed.default_language is None
    assert parsed.default_audio_language is None
    assert parsed.category_id is None
    assert parsed.live_broadcast_content is None
    assert parsed.definition is None
    assert parsed.has_captions is None
    assert parsed.licensed_content is None
    assert parsed.embeddable is None
    assert parsed.tags is None
    assert parsed.topic_categories is None
    assert parsed.duration is None
    assert parsed.format == "unknown"
    assert parsed.format_is_estimate is True
    assert parsed.stats is not None and parsed.stats.view_count == 0


def test_parse_video_handles_empty_tags_and_invalid_optional_types():
    parsed = parse_video(
        {
            "id": "v3",
            "snippet": {"title": "T", "tags": [], "defaultLanguage": "  ", "defaultAudioLanguage": 123},
            "contentDetails": {"duration": "PT10S", "caption": "maybe", "licensedContent": "true", "embeddable": 1},
            "topicDetails": {"topicCategories": "not-a-list"},
        }
    )
    assert parsed is not None
    assert parsed.tags == ()
    assert parsed.default_language is None
    assert parsed.default_audio_language is None
    assert parsed.has_captions is None
    assert parsed.licensed_content is None
    assert parsed.embeddable is None
    assert parsed.topic_categories is None
    assert parsed.format == "short_candidate"

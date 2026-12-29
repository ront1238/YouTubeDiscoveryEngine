from __future__ import annotations

from datetime import datetime, timezone

from discovery.collector import parse_channel, parse_video
from discovery.database import ChannelStats, VideoStats

UTC = timezone.utc


def test_parse_channel_hidden_and_missing_statistics_are_none():
    parsed = parse_channel(
        {
            "id": "c1",
            "snippet": {
                "title": "Channel",
                "publishedAt": "2020-01-01T03:00:00+03:00",
                "country": " us ",
            },
            "statistics": {
                "hiddenSubscriberCount": True,
                "subscriberCount": "999",
                "viewCount": "123456",
                "videoCount": "42",
            },
        }
    )
    assert parsed is not None
    assert parsed.channel_id == "c1"
    assert parsed.country == "US"
    assert parsed.published_at == datetime(2020, 1, 1, 0, 0, tzinfo=UTC)
    assert parsed.stats == ChannelStats(subscriber_count=None, total_views=123456, video_count=42)


def test_parse_channel_without_statistics_keeps_stats_none():
    parsed = parse_channel(
        {
            "id": "c1",
            "snippet": {
                "title": "Channel",
                "thumbnails": {
                    "high": {"url": "https://yt3.googleusercontent.com/avatar=s800", "width": 800, "height": 800}
                },
            },
            "brandingSettings": {
                "image": {"bannerExternalUrl": "https://yt3.googleusercontent.com/banner=w2120-fcrop"}
            },
        }
    )
    assert parsed is not None
    assert parsed.stats is None
    assert parsed.country is None
    assert parsed.published_at is None
    assert parsed.thumbnail_urls is not None
    assert parsed.thumbnail_urls["high"]["url"] == "https://yt3.googleusercontent.com/avatar=s800"
    assert parsed.banner_url == "https://yt3.googleusercontent.com/banner=w2120-fcrop"


def test_parse_video_missing_likes_and_comments_are_none_not_zero():
    parsed = parse_video(
        {
            "id": "v1",
            "snippet": {
                "channelId": "c1",
                "channelTitle": "Channel",
                "title": "Title",
                "description": "",
                "publishedAt": "2025-12-31T23:30:00-02:00",
            },
            "contentDetails": {"duration": "PT1M"},
            "statistics": {"viewCount": "1000", "likeCount": "not-a-number"},
        }
    )
    assert parsed is not None
    assert parsed.video_id == "v1"
    assert parsed.video_url == "https://www.youtube.com/watch?v=v1"
    assert parsed.description == ""
    assert parsed.published_at is not None
    assert parsed.published_at.hour == 1
    assert parsed.published_at.minute == 30
    assert parsed.published_at.tzinfo is UTC
    assert parsed.stats == VideoStats(view_count=1000, like_count=None, comment_count=None)


def test_parse_video_without_statistics_or_empty_statistics():
    without_stats = parse_video({"id": "v1", "snippet": {"title": "T"}})
    empty_stats = parse_video({"id": "v2", "snippet": {"title": "T"}, "statistics": {}})
    assert without_stats is not None and without_stats.stats is None
    assert empty_stats is not None and empty_stats.stats == VideoStats()
    assert empty_stats.stats.has_measurements is False


def test_parse_rejects_items_without_ids():
    assert parse_channel({}) is None
    assert parse_channel(None) is None
    assert parse_video({"snippet": {}}) is None
    assert parse_video(None) is None

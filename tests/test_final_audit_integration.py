from __future__ import annotations

import json
import os
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
from sqlalchemy import select, text

from discovery.ai import (
    AIAnalystService,
    AIConfig,
    EvidenceBuilder,
    FakeProvider,
    MetadataIntelligence,
    MultiSourcePatternDiscovery,
    discover_multi_source,
)
from discovery.analytics import AnalyticsConfig, AnalyticsEngine
from discovery.collector import Collector, SearchPage
from discovery.config import Settings
from discovery.database import Database, Repository
from discovery.database.migrations import upgrade_database
from discovery.opportunities import OpportunityConfig, OpportunityEngine
from discovery.trends import TrendConfig, TrendEngine
from main import main
from tests.conftest import MutableClock, sqlite_url
from tests.fakes import FakeClient

UTC = timezone.utc
T0 = datetime(2026, 1, 10, 12, 0, 0, tzinfo=UTC)
T2 = datetime(2026, 1, 15, 12, 0, 0, tzinfo=UTC)


def _video_item(
    *,
    video_id: str,
    channel_id: str,
    title: str,
    published_at: datetime,
    views: int,
    duration: str | None = "PT10M",
    language: str | None = "en",
    category_id: str | None = "27",
    tags: tuple[str, ...] = ("ai", "education"),
) -> dict:
    snippet = {
        "title": title,
        "channelId": channel_id,
        "channelTitle": f"Channel {channel_id}",
        "publishedAt": published_at.isoformat().replace("+00:00", "Z"),
        "description": "Synthetic description should be excluded from Stage 6 evidence.",
        "tags": list(tags),
    }
    if language is not None:
        snippet["defaultLanguage"] = language
    if category_id is not None:
        snippet["categoryId"] = category_id
    content_details: dict = {}
    if duration is not None:
        content_details["duration"] = duration
        content_details["definition"] = "hd"
        content_details["caption"] = "true"
    return {
        "id": video_id,
        "snippet": snippet,
        "contentDetails": content_details,
        "statistics": {
            "viewCount": str(views),
            "likeCount": str(max(0, views // 20)),
            "commentCount": str(max(0, views // 100)),
        },
        "topicDetails": {"topicCategories": ["https://en.wikipedia.org/wiki/Education"]},
    }


def _channel_item(channel_id: str, published_at: datetime, subscribers: int) -> dict:
    return {
        "id": channel_id,
        "snippet": {
            "title": f"Channel {channel_id}",
            "publishedAt": published_at.isoformat().replace("+00:00", "Z"),
            "country": "US",
        },
        "statistics": {
            "subscriberCount": str(subscribers),
            "viewCount": str(subscribers * 20),
            "videoCount": "50",
        },
    }


def build_synthetic_api_dataset():
    """17 videos across 3 channels with realistic metadata and 2 snapshots.

    One video per channel is a strong outlier; one short video is missing
    duration/language/category metadata to exercise incomplete API responses.
    """

    channels: dict[str, dict] = {}
    channel_specs = {
        "c1": (T2 - timedelta(days=45), 20_000),
        "c2": (T2 - timedelta(days=60), 25_000),
        "c3": (T2 - timedelta(days=1200), 30_000),
    }
    for channel_id, (published, subscribers) in channel_specs.items():
        channels[channel_id] = _channel_item(channel_id, published, subscribers)

    videos_t0: dict[str, dict] = {}
    videos_t2: dict[str, dict] = {}
    video_ids: list[str] = []
    for channel_id in channel_specs:
        for j in range(6):
            video_id = f"{channel_id}v{j}"
            video_ids.append(video_id)
            published_at = T2 - timedelta(days=2 + (j % 5))
            title = f"AI Tools for Teachers lesson {j} {channel_id}"
            views_t0 = 100 + j * 20
            views_t2 = 60_000 if j == 5 else 100 + j * 25
            videos_t0[video_id] = _video_item(
                video_id=video_id,
                channel_id=channel_id,
                title=title,
                published_at=published_at,
                views=views_t0,
            )
            videos_t2[video_id] = _video_item(
                video_id=video_id,
                channel_id=channel_id,
                title=title,
                published_at=published_at,
                views=views_t2,
                tags=("ai", "education"),
            )
    # Short/incomplete videos.
    for index, channel_id in enumerate(("c1", "c2")):
        video_id = f"{channel_id}short"
        video_ids.append(video_id)
        published_at = T2 - timedelta(days=2)
        videos_t0[video_id] = _video_item(
            video_id=video_id,
            channel_id=channel_id,
            title=f"AI Tools for Teachers quick tip {index}",
            published_at=published_at,
            views=50,
            duration="PT1M" if index == 0 else None,
            language="en" if index == 0 else None,
            category_id="27" if index == 0 else None,
            tags=("ai", "education"),
        )
        videos_t2[video_id] = _video_item(
            video_id=video_id,
            channel_id=channel_id,
            title=f"AI Tools for Teachers quick tip {index}",
            published_at=published_at,
            views=5_000 if index == 0 else 400,
            duration="PT1M" if index == 0 else None,
            language="en" if index == 0 else None,
            category_id="27" if index == 0 else None,
            tags=("ai", "education"),
        )
    items = [{"id": {"videoId": video_id}} for video_id in video_ids]
    pages = [
        SearchPage(items=items[:9], next_page_token="page-2"),
        SearchPage(items=items[9:], next_page_token=None),
    ]
    return channels, videos_t0, videos_t2, pages, video_ids


def _clear_default_queries(repository: Repository) -> None:
    for query in repository.list_search_queries():
        repository.delete_search_query(int(query["id"]))


def _configure_settings(monkeypatch, db_path: Path) -> Settings:
    for key in list(os.environ):
        if key.upper().startswith("AI_"):
            monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv("DATABASE_PATH", str(db_path))
    monkeypatch.setenv("YOUTUBE_API_KEY", "")
    monkeypatch.setenv("SNAPSHOT_DEDUP_MINUTES", "15")
    monkeypatch.setenv("MAX_SEARCH_QUERIES", "12")
    monkeypatch.setenv("MAX_RESULTS_PER_QUERY", "25")
    monkeypatch.setenv("MAX_PAGES_PER_QUERY", "2")
    monkeypatch.setenv("LOOKBACK_DAYS", "30")
    monkeypatch.setenv("RETRY_BASE_DELAY_SECONDS", "0.01")
    monkeypatch.setenv("RETRY_MAX_DELAY_SECONDS", "0.1")
    return Settings()


def test_full_end_to_end_pipeline_collector_to_ai_export_and_cache(tmp_path, monkeypatch):
    db_path = tmp_path / "e2e.db"
    url = sqlite_url(db_path)
    upgrade_database(url)
    settings = _configure_settings(monkeypatch, db_path)
    clock = MutableClock(T0)
    channels, videos_t0, videos_t2, pages, video_ids = build_synthetic_api_dataset()

    with Database(url) as db:
        repository = Repository(
            db,
            snapshot_dedup_interval=timedelta(minutes=15),
            clock=clock,
        )
        _clear_default_queries(repository)
        repository.create_search_query(
            "AI tools for teachers", language="en", order="date", content_type="any"
        )
        fake = FakeClient(
            search_pages={"AI tools for teachers": pages},
            videos=videos_t0,
            channels=channels,
        )
        collector = Collector(fake, repository, settings, clock=clock)
        first_run = collector.discover(max_queries=5, max_pages=5, results_per_query=25)
        assert first_run["status"] == "completed"
        assert first_run["search_pages_fetched"] == 2
        assert first_run["videos_found"] == len(video_ids)
        assert first_run["videos_new"] == len(video_ids)
        assert first_run["channels_processed"] == 3

        # Second collection at T2: update external stats, refresh existing videos.
        clock.set(T2)
        fake.videos = videos_t2
        second_run = collector.refresh(video_limit=100, channel_limit=100)
        assert second_run["status"] == "completed"
        assert second_run["videos_updated"] == len(video_ids)
        assert second_run["channels_processed"] == 3
        # Repeat collection must preserve data and add new snapshots.
        clock.advance(minutes=30)
        third_run = collector.refresh(video_limit=100, channel_limit=100)
        assert third_run["status"] == "completed"
        assert third_run["videos_updated"] == len(video_ids)
        # Third snapshot same stats within dedup interval? advance >15 min and stats changed? stats same as second -> same stats within interval -> after 30 min >15 so written.
        with db.session() as session:
            assert session.execute(text("SELECT COUNT(*) FROM videos")).scalar_one() == len(video_ids)
            assert session.execute(text("SELECT COUNT(*) FROM channels")).scalar_one() == 3
            video_snapshot_count = session.execute(
                text("SELECT COUNT(*) FROM video_snapshots")
            ).scalar_one()
            assert video_snapshot_count >= len(video_ids) * 2

        as_of = clock.current
        analytics = AnalyticsEngine(repository, clock=clock).calculate(
            as_of=as_of, config=AnalyticsConfig(period_days=30, min_confidence=0.5)
        )
        assert analytics.videos_analyzed == len(video_ids)
        assert any(row["latest_views"] == 60_000 for row in analytics.rows)
        assert all(row["latest_views"] is not None for row in analytics.rows if row["video_id"].endswith("v0"))
        # Incomplete metadata must not be invented.
        incomplete = next(row for row in analytics.rows if row["video_id"] == "c2short")
        assert incomplete["duration_seconds"] is None
        assert incomplete["default_language"] is None
        assert incomplete["category_id"] is None
        assert incomplete["metadata_known"] is True

        trends = TrendEngine(repository, clock=clock).calculate(
            as_of=as_of, config=TrendConfig(lookback_days=60)
        )
        assert trends.trends_count >= 1
        trend = trends.rows[0]
        assert trend["total_videos"] >= 3
        assert trend["total_channels"] >= 2

        opportunities = OpportunityEngine(repository, clock=clock).calculate(
            as_of=as_of, config=OpportunityConfig()
        )
        assert opportunities.opportunities_count >= 1
        top_opportunity = opportunities.rows[0]
        assert top_opportunity["evidence_confidence"] is not None

        # Stage 6 pipeline from the actual persisted trend/opportunity data.
        service = AIAnalystService(
            repository,
            config=AIConfig(
                enabled=False,
                analysis_language="en",
                concept_language="en",
            ),
            clock=clock,
        )
        outcome = service.analyze_trend(int(trend["id"]), as_of=as_of)
        assert outcome.mode == "deterministic"
        assert outcome.result.target.type == "trend"
        assert outcome.result.observed_facts
        assert outcome.result.statistical_patterns
        assert outcome.result.hypotheses
        assert outcome.result.recommendations
        assert outcome.concepts
        assert outcome.result.evidence_fingerprint
        assert outcome.result.provenance["source_snapshot_ids"]["video_snapshot_ids"]
        assert outcome.result.provenance["source_snapshot_ids"]["metadata_snapshot_ids"]
        assert outcome.result.provenance["source_snapshot_ids"]["trend_id"] == int(trend["id"])
        assert repository.list_ai_llm_calls() == []
        # Evidence metadata never includes descriptions.
        bundle = outcome.evidence_bundle
        assert bundle is not None
        assert all(
            "description" not in (ref.value if isinstance(ref.value, dict) else {})
            for ref in bundle.evidence
        )
        assert any("Descriptions" in item or "descriptions" in item for item in bundle.limitations)

        # Cache hit.
        cached = service.analyze_trend(int(trend["id"]), as_of=as_of)
        assert cached.reused_existing is True
        assert cached.run_id == outcome.run_id
        assert len(repository.list_ai_runs()) == 1

        # Regeneration increments attempt, preserves history.
        regenerated = service.analyze_trend(
            int(trend["id"]), as_of=as_of, regenerate=True
        )
        assert regenerated.attempt == 2
        assert regenerated.run_key == outcome.run_key
        assert len(repository.list_ai_runs()) == 2
        old_analysis = repository.get_ai_analysis(outcome.analysis_row_id)
        assert old_analysis is not None
        assert old_analysis["result"]["analysis_id"] == outcome.result.analysis_id

        # Opportunity target also works from the same persisted dataset.
        opportunity_outcome = service.analyze_opportunity(
            int(top_opportunity["opportunity_id"]), as_of=as_of
        )
        assert opportunity_outcome.result.target.type == "opportunity"
        assert (
            opportunity_outcome.result.confidence.evidence_confidence.value
            == pytest.approx(top_opportunity["evidence_confidence"] / 100.0)
        )

        # Export JSON and Markdown.
        json_path = tmp_path / "e2e_report.json"
        md_path = tmp_path / "e2e_report.md"
        payload = service.export_analysis(
            analysis_row_id=outcome.analysis_row_id,
            fmt="json",
            output_path=str(json_path),
        )
        parsed = json.loads(payload)
        assert parsed["analysis_id"] == outcome.result.analysis_id
        assert parsed["concepts"]
        assert parsed["evidence"]
        assert parsed["limitations"]
        assert parsed["token_usage"]["requests"] == 0
        markdown = service.export_analysis(
            run_id=outcome.run_id, fmt="markdown", output_path=str(md_path)
        )
        assert json_path.exists() and md_path.exists()
        assert "## Summary" in markdown
        assert "## Generated Concepts and Priorities" in markdown
        assert "deterministic (no LLM was used)" in markdown

        # History and budget views through CLI on the same isolated database.
        assert main(["ai", "history"]) == 0
        assert main(["ai", "list-concepts"]) == 0
        assert main(["ai", "budget"]) == 0
        assert main(["ai", "usage"]) == 0
        # Existing Stage 3-5 commands remain offline-capable on the same DB.
        assert main(["analytics", "--as-of", as_of.isoformat()]) == 0
        assert main(["trends", "--as-of", as_of.isoformat()]) == 0
        assert main(["opportunities", "--as-of", as_of.isoformat()]) == 0
        assert main(["runs"]) == 0


def test_historical_leakage_member_snapshot_ids_and_grounding_semantics(database, clock):
    """Regression for future snapshot ids inside TrendGroupVideo and semantic unit abuse."""
    from discovery.ai import Claim, EvidenceBundle, EvidenceReference, GroundingEngine
    from discovery.database import Trend, TrendGroupVideo, TrendRun, VideoSnapshot
    from discovery.database.models import VideoMetadataSnapshot

    clock.set(T2)
    repo = Repository(database, clock=clock)
    seed_run = repo.start_run("seed")
    from discovery.database import VideoData, VideoStats
    repo.upsert_video(
        VideoData(
            "v1",
            channel_id="c1",
            title="Historical title",
            published_at=T2 - timedelta(days=1),
            stats=VideoStats(100, 1, 1),
        ),
        run_id=seed_run,
    )
    repo.finish_run(seed_run)
    with database.session() as session:
        # Minimal historical trend row referencing a future snapshot id explicitly.
        run = TrendRun(
            run_key="leak-run",
            calculated_at=T2,
            as_of=T2,
            algorithm_version="stage4-trends-v1",
            input_fingerprint="i" * 64,
            status="completed",
            videos_used=["v1"],
            snapshot_ids=[],
            metadata_snapshot_ids=[],
        )
        session.add(run)
        session.flush()
        trend = Trend(
            trend_run_id=int(run.id),
            trend_key="leak-trend",
            label="leak",
            status="emerging",
            trend_score=50.0,
            created_at=T2,
        )
        session.add(trend)
        session.flush()
        future_snapshot = VideoSnapshot(
            video_id="v1",
            captured_at=T2 + timedelta(hours=2),
            view_count=999_999,
        )
        session.add(future_snapshot)
        session.flush()
        future_id = int(future_snapshot.id)
        past_snapshot = session.scalars(
            select(VideoSnapshot).where(VideoSnapshot.video_id == "v1")
        ).first()
        assert past_snapshot is not None
        session.add(
            TrendGroupVideo(
                trend_id=int(trend.id),
                video_id="v1",
                channel_id="c1",
                title="Historical title",
                published_at=T2 - timedelta(days=1),
                format="long_form",
                metadata_snapshot_id=int(
                    session.scalars(
                        select(VideoMetadataSnapshot).where(
                            VideoMetadataSnapshot.video_id == "v1"
                        )
                    ).first().id
                ),
                video_snapshot_ids=[int(past_snapshot.id), future_id],
                latest_views=100,
            )
        )
        session.flush()
        trend_id = int(trend.id)
    bundle = EvidenceBuilder(repo, clock=clock).build_trend(trend_id, as_of=T2)
    assert future_id not in bundle.video_snapshot_ids
    stat_ref = next(ref for ref in bundle.evidence if ref.evidence_id == "video_v1_stat")
    assert future_id not in stat_ref.snapshot_ids
    assert all(sample["latest_views"] != 999_999 for sample in bundle.video_samples)

    # Generic unit evidence cannot ground a high-stakes audience/views statement.
    evidence = [
        EvidenceReference(
            evidence_id="ev_score",
            evidence_type="trend_metric",
            source="Trend.score",
            value=0.3,
            unit="score",
        )
    ]
    manual = EvidenceBundle(
        target=bundle.target,
        as_of=T2,
        calculated_at=T2 + timedelta(minutes=1),
        evidence=evidence,
        evidence_fingerprint="f" * 64,
    )
    claim = Claim(
        claim_id="c",
        claim_type="observed_fact",
        statement="Audience grew by 30%.",
        evidence_ids=["ev_score"],
        bindings=[{"evidence_id": "ev_score", "value": 0.3, "unit": "score"}],
        grounding_status="verified",
        grounding_validity=1.0,
    )
    outcome = GroundingEngine(manual).validate_claims([claim], source="deterministic")
    assert outcome.claims[0].grounding_status == "invalid_grounding"
    assert outcome.rejected_claims
    # LLM cannot assign itself grounding/confidence values.
    llm_claim = Claim(
        claim_id="llm_c",
        claim_type="observed_fact",
        statement="Something observed.",
        evidence_ids=["ev_score"],
        bindings=[],
        grounding_status="verified",
        grounding_validity=1.0,
        confidence=0.999,
        confidence_qualitative="high",
    )
    llm_outcome = GroundingEngine(manual).validate_claims([llm_claim], source="llm")
    assert llm_outcome.claims[0].grounding_status == "unverified_claim"
    assert llm_outcome.claims[0].confidence != 0.999
    assert llm_outcome.claims[0].grounding_validity == 0.5

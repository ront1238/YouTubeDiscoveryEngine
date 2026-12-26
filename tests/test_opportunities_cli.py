from __future__ import annotations

from datetime import timedelta

import pytest
from sqlalchemy import select

from discovery.database import (
    AnalyticsRun,
    Database,
    Opportunity,
    OpportunityRun,
    OpportunityScoreHistory,
    Repository,
    TrendRun,
)
from discovery.database.migrations import upgrade_database
from discovery.opportunities import OPPORTUNITY_CATEGORIES
from main import _print_opportunity_list_row, main
from tests.conftest import MutableClock, sqlite_url
from tests.test_opportunities_engine import AS_OF, seed_rich_ai_dataset

UTC = AS_OF.tzinfo


@pytest.fixture
def cli_db(monkeypatch, tmp_path):
    path = tmp_path / "opportunities_cli.db"
    monkeypatch.setenv("DATABASE_PATH", str(path))
    monkeypatch.setenv("YOUTUBE_API_KEY", "")
    monkeypatch.setenv("SNAPSHOT_DEDUP_MINUTES", "15")
    return path


def _seed_dataset(path) -> None:
    url = sqlite_url(path)
    upgrade_database(url)
    clock = MutableClock(AS_OF - timedelta(hours=1))
    with Database(url) as db:
        repository = Repository(db, clock=clock)
        seed_rich_ai_dataset(repository, clock, AS_OF, AS_OF - timedelta(hours=1))


def _opportunities(path) -> list[Opportunity]:
    with Database(sqlite_url(path)) as db:
        with db.session() as session:
            return list(
                session.scalars(select(Opportunity).order_by(Opportunity.id)).all()
            )


def test_opportunities_cli_works_without_api_key_and_lists_explanations(cli_db, capsys):
    _seed_dataset(cli_db)
    as_of_arg = AS_OF.isoformat()

    assert main(["opportunities", "--as-of", as_of_arg]) == 0
    out = capsys.readouterr().out
    assert "OPPORTUNITIES — run #1" in out
    assert "algorithm=stage5-opportunities-v1" in out
    assert "trends_evaluated=1 | opportunities=1" in out
    assert "sort=score | category=any | showing=1" in out
    assert "Opportunity" in out and "/100" in out
    assert "Potential" in out and "Evidence Confidence" in out
    assert "components: trend_momentum=" in out
    assert "competition_level=" in out and "newcomer_success=" in out
    assert "entry_accessibility=" in out and "market_stability=" in out
    assert "positive: " in out
    assert "negative: " in out
    assert "Opportunity Score is not a forecast" in out
    assert "YouTube API key is missing" not in out

    with Database(sqlite_url(cli_db)) as db:
        with db.session() as session:
            runs = session.scalars(select(OpportunityRun)).all()
            assert len(runs) == 1
            run = runs[0]
            assert run.as_of == AS_OF
            assert run.algorithm_version == "stage5-opportunities-v1"
            assert run.trend_run_id is not None
            assert run.analytics_run_id is not None
            assert run.opportunities_count == 1
            assert session.query(Opportunity).count() == 1
            assert session.query(OpportunityScoreHistory).count() == 1
            assert session.query(TrendRun).count() == 1
            assert session.query(AnalyticsRun).count() == 1

    # Repeated calculation reuses the stored run and does not duplicate rows.
    assert main(["opportunities", "--as-of", as_of_arg]) == 0
    repeated = capsys.readouterr().out
    assert "(reused existing calculation)" in repeated
    with Database(sqlite_url(cli_db)) as db:
        with db.session() as session:
            assert session.query(OpportunityRun).count() == 1
            assert session.query(Opportunity).count() == 1
            assert session.query(OpportunityScoreHistory).count() == 1


def test_opportunities_cli_filters_category_sort_and_limit(cli_db, capsys):
    _seed_dataset(cli_db)
    as_of_arg = AS_OF.isoformat()
    assert main(["opportunities", "--as-of", as_of_arg]) == 0
    list_output = capsys.readouterr().out
    stored = _opportunities(cli_db)
    assert len(stored) == 1
    category = stored[0].category
    assert category in OPPORTUNITY_CATEGORIES
    label = stored[0].label
    assert label in list_output

    assert main(
        ["opportunities", "--as-of", as_of_arg, "--category", category]
    ) == 0
    out = capsys.readouterr().out
    assert "showing=1" in out
    assert label in out
    assert "(reused existing calculation)" in out

    other = next(
        item for item in OPPORTUNITY_CATEGORIES if item != category
    )
    assert main(
        ["opportunities", "--as-of", as_of_arg, "--category", other]
    ) == 0
    out = capsys.readouterr().out
    assert "showing=0" in out
    assert "No opportunities match the filters." in out

    for sort_field in ("score", "potential", "confidence", "trend_momentum", "competition_level"):
        assert main(
            ["opportunities", "--as-of", as_of_arg, "--sort", sort_field, "--limit", "1"]
        ) == 0
        out = capsys.readouterr().out
        assert f"sort={sort_field}" in out
        assert "showing=1" in out
        assert label in out


def test_opportunities_cli_detail_shows_all_components_analysis_and_history(cli_db, capsys):
    _seed_dataset(cli_db)
    as_of_arg = AS_OF.isoformat()
    assert main(["opportunities", "--as-of", as_of_arg]) == 0
    capsys.readouterr()
    stored = _opportunities(cli_db)
    assert len(stored) == 1
    opportunity = stored[0]

    assert main(["opportunities", "--opportunity-id", str(opportunity.id)]) == 0
    detail = capsys.readouterr().out
    assert f"OPPORTUNITY #{opportunity.id} — {opportunity.label}" in detail
    assert f"category={opportunity.category}" in detail
    assert f"Opportunity Score={opportunity.opportunity_score:.2f}/100" in detail
    assert f"Potential Score={opportunity.potential_score:.2f}/100" in detail
    assert f"Evidence Confidence={opportunity.evidence_confidence:.2f}/100" in detail
    assert "algorithm=stage5-opportunities-v1" in detail
    assert "provenance: trend_run_id=" in detail
    assert "analytics_run_id=" in detail
    assert "snapshot_ids=[" in detail
    assert "metadata_snapshot_ids=[" in detail
    assert "channel_snapshot_ids=[" in detail
    assert "channel_metadata_snapshot_ids=[" in detail
    assert "summary:" in detail
    assert "method:" in detail
    assert "Positive signals:" in detail
    assert "Negative signals:" in detail
    assert "Components (score 0-100 | declared weight | used weight | weighted points | basis):" in detail
    for component in (
        "trend_momentum",
        "competition_level",
        "newcomer_success",
        "entry_accessibility",
        "market_stability",
        "data_confidence",
    ):
        assert component in detail
    assert "weights_declared=" in detail and "weights_used=" in detail
    assert "Competition Analysis:" in detail
    assert "top-3 publication share=" in detail
    assert "top-3 period view share=" in detail
    assert "HHI period views=" in detail and "HHI normalized=" in detail
    assert "videos with period views=" in detail
    assert "lifetime views=" in detail and "(diagnostic)" in detail
    assert "Newcomer Analysis (categories are mutually exclusive and never merged):" in detail
    for category in ("verified_new", "small_channel", "recently_observed", "unknown"):
        assert category in detail
    assert "Channel classification:" in detail
    assert "subscribers=" in detail
    assert "Entry Accessibility (observable metadata only):" in detail
    assert "production_complexity=unknown" in detail
    assert "Market Stability (current vs previous equal windows):" in detail
    assert "24h:" in detail and "7d:" in detail and "30d:" in detail
    assert "fade risk=" in detail
    assert "Data Confidence / Evidence Confidence:" in detail
    assert "channel snapshot coverage=" in detail
    assert "Opportunity Score history for the same trend_key (1):" in detail
    assert f"opportunity=#{opportunity.id}" in detail

    # Detail is read-only: no recalculation or new rows.
    with Database(sqlite_url(cli_db)) as db:
        with db.session() as session:
            assert session.query(OpportunityRun).count() == 1
            assert session.query(TrendRun).count() == 1
            assert session.query(Opportunity).count() == 1

    assert main(["opportunities", "--opportunity-id", "999999"]) == 1
    assert "Opportunity #999999 not found." in capsys.readouterr().err


def test_opportunities_cli_empty_database_and_missing_detail(cli_db, capsys):
    assert main(["opportunities", "--as-of", AS_OF.isoformat()]) == 0
    out = capsys.readouterr().out
    assert "trends_evaluated=0 | opportunities=0" in out
    assert "No thematic trends discovered at this cutoff; no opportunities to score." in out
    with Database(sqlite_url(cli_db)) as db:
        with db.session() as session:
            run = session.scalars(select(OpportunityRun)).one()
            assert run.opportunities_count == 0
            assert run.trends_evaluated == 0
            assert session.query(Opportunity).count() == 0
            assert session.query(OpportunityScoreHistory).count() == 0

    assert main(["opportunities", "--opportunity-id", "1"]) == 1
    assert "Opportunity #1 not found." in capsys.readouterr().err


def test_opportunities_cli_does_not_require_api_key_even_without_env_value(
    cli_db, monkeypatch, capsys
):
    monkeypatch.delenv("YOUTUBE_API_KEY", raising=False)
    _seed_dataset(cli_db)
    assert main(["opportunities", "--as-of", AS_OF.isoformat()]) == 0
    out = capsys.readouterr().out
    assert "OPPORTUNITIES — run #1" in out
    assert "YouTube API key is missing" not in out
    assert "Configuration error" not in out


def test_cli_marks_unconfirmed_potential_and_unavailable_signals(capsys):
    row = {
        "label": "test / trend",
        "opportunity_score": None,
        "potential_score": 92.5,
        "evidence_confidence": 20.0,
        "category": "insufficient_data",
        "components": {"trend_momentum": 95.0, "competition_level": None},
        "explanation": {
            "potential_score_is_confirmed": False,
            "positive_signals": [],
            "negative_signals": ["insufficient_data_for_reliable_score"],
            "unavailable_signals": [
                "newcomer_success_unavailable:newcomer_performance_unavailable"
            ],
            "missing_components": ["competition_level"],
        },
        "limitations": ["missing_competition_level:no_competition_signals"],
    }
    _print_opportunity_list_row(1, row)
    out = capsys.readouterr().out
    assert "Opportunity n/a/100" in out
    assert "insufficient_data" in out
    assert "Potential 92.50/100 (unconfirmed)" in out
    assert "negative: insufficient_data_for_reliable_score" in out
    assert (
        "unavailable: newcomer_success_unavailable:newcomer_performance_unavailable"
        in out
    )
    assert "missing components (omitted, weights renormalized): competition_level" in out


def test_opportunities_cli_rejects_invalid_options(cli_db):
    for argv in (
        ["opportunities", "--category", "perfect"],
        ["opportunities", "--sort", "views"],
        ["opportunities", "--limit", "0"],
        ["opportunities", "--as-of", "not-a-date"],
        ["opportunities", "--opportunity-id", "0"],
    ):
        with pytest.raises(SystemExit) as exc_info:
            main(argv)
        assert exc_info.value.code == 2

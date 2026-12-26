from __future__ import annotations

from datetime import datetime, timedelta, timezone

from discovery.opportunities import OpportunityConfig, OpportunityEngine
from discovery.trends import TrendConfig, TrendEngine
from tests.test_opportunities_engine import seed_rich_ai_dataset

UTC = timezone.utc
AS_OF = datetime(2026, 1, 1, 12, 0, 0, tzinfo=UTC)


def seed_pipeline_dataset(repository, clock, *, prefix: str = "", as_of: datetime = AS_OF):
    seed_rich_ai_dataset(
        repository, clock, as_of, as_of - timedelta(hours=1), prefix=prefix
    )
    clock.set(as_of)
    trend_result = TrendEngine(repository, clock=clock).calculate(
        as_of=as_of, config=TrendConfig()
    )
    opportunity_result = OpportunityEngine(repository, clock=clock).calculate(
        as_of=as_of, config=OpportunityConfig()
    )
    return trend_result, opportunity_result

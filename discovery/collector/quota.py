from __future__ import annotations

from datetime import datetime, time, timedelta, timezone
from zoneinfo import ZoneInfo

from discovery.collector.errors import QuotaExceededError
from discovery.database.records import ApiUsage
from discovery.database.repository import Repository
from discovery.timeutils import to_utc

PACIFIC = ZoneInfo("America/Los_Angeles")
GENERAL_METHODS = frozenset({"videos.list", "channels.list"})


def quota_day_bounds(now: datetime) -> tuple[datetime, datetime]:
    """Return the current YouTube quota day [start, end) in UTC.

    YouTube daily quotas reset at midnight Pacific Time, including DST changes.
    """

    local = to_utc(now).astimezone(PACIFIC)
    start_local = local.replace(hour=0, minute=0, second=0, microsecond=0)
    end_local = datetime.combine(local.date() + timedelta(days=1), time.min, tzinfo=PACIFIC)
    return start_local.astimezone(timezone.utc), end_local.astimezone(timezone.utc)


class QuotaManager:
    """Preliminary local quota guard persisted in collection_runs.

    Before every HTTP attempt (including retries) it sums usage for the current
    Pacific quota day and reserves one call. search.list has its own bucket;
    videos.list and channels.list consume the general budget (1 unit per call).
    """

    def __init__(
        self,
        repository: Repository,
        run_id: int,
        *,
        now: datetime,
        search_daily_limit: int = 100,
        general_daily_limit: int = 10000,
    ) -> None:
        for name, limit in (
            ("search_daily_limit", search_daily_limit),
            ("general_daily_limit", general_daily_limit),
        ):
            if isinstance(limit, bool) or not isinstance(limit, int) or limit < 0:
                raise ValueError(f"{name} must be a non-negative integer")
        self.repository = repository
        self.run_id = run_id
        self.search_daily_limit = search_daily_limit
        self.general_daily_limit = general_daily_limit
        self.day_start, self.day_end = quota_day_bounds(now)

    def reserve(self, method: str) -> None:
        if method == "search.list":
            usage = self.usage()
            if usage.search_list_calls >= self.search_daily_limit:
                raise QuotaExceededError(
                    "Local quota guard: daily search.list call limit reached "
                    f"({usage.search_list_calls}/{self.search_daily_limit})",
                    method=method,
                    category="local_quota",
                )
        elif method in GENERAL_METHODS:
            usage = self.usage()
            if usage.general_calls >= self.general_daily_limit:
                raise QuotaExceededError(
                    "Local quota guard: daily general quota units limit reached "
                    f"({usage.general_calls}/{self.general_daily_limit})",
                    method=method,
                    category="local_quota",
                )
        else:
            raise ValueError(f"Unsupported YouTube API method: {method}")
        self.repository.increment_run_api_call(self.run_id, method)

    def usage(self) -> ApiUsage:
        return self.repository.get_api_usage(self.day_start, self.day_end)

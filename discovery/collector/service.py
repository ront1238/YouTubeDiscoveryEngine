from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from datetime import datetime, timedelta

from discovery.collector.errors import YouTubeAPIError
from discovery.collector.parsers import parse_channel, parse_video
from discovery.collector.quota import QuotaManager
from discovery.collector.youtube_api import SearchPage
from discovery.config import Settings
from discovery.database.records import (
    ChannelData,
    RunProgress,
    SearchHit,
    SearchQuerySpec,
    VideoData,
)
from discovery.database.repository import Repository
from discovery.redaction import safe_error_message
from discovery.timeutils import to_utc, utc_now

BATCH_SIZE = 50
MAX_ERROR_TEXT = 8000
MAX_QUERIES_HARD_LIMIT = 100
MAX_PAGES_HARD_LIMIT = 50


def chunks(items, size=BATCH_SIZE):
    for index in range(0, len(items), size):
        yield items[index:index + size]


@dataclass
class _RunState:
    run_id: int
    progress: RunProgress = field(default_factory=RunProgress)
    errors: list[str] = field(default_factory=list)
    found_ids: set[str] = field(default_factory=set)
    had_work: bool = False
    video_cache: dict[str, VideoData | None] = field(default_factory=dict)
    upserted_video_ids: set[str] = field(default_factory=set)
    stage8_video_ids: set[str] = field(default_factory=set)
    stage8_channel_ids: set[str] = field(default_factory=set)
    channels_requested: set[str] = field(default_factory=set)
    channels_processed: set[str] = field(default_factory=set)

    def add_error(self, exc: BaseException, api_key: object = None) -> str:
        message = safe_error_message(exc, api_key)
        self.add_error_message(message)
        return message

    def add_error_message(self, message: str) -> None:
        if message and message not in self.errors:
            self.errors.append(message)


class Collector:
    """Stage 2 collector: configurable searches, pagination, batched details,
    independent channel refresh, quota accounting and partial-failure handling.
    """

    def __init__(
        self,
        client,
        repository: Repository,
        settings: Settings,
        *,
        clock: Callable[[], datetime] | None = None,
    ):
        self.client = client
        self.repository = repository
        self.settings = settings
        self._clock = clock if clock is not None else getattr(repository, "now", utc_now)

    # --------------------------------------------------------------- helpers

    def _now(self) -> datetime:
        return to_utc(self._clock())

    @property
    def _api_key(self) -> object:
        return getattr(self.client, "api_key", None)

    def _set_on_request(self, callback: Callable[[str], None] | None) -> None:
        try:
            self.client.on_request = callback
        except (AttributeError, TypeError):
            pass

    def _add_error(self, state: _RunState, exc: BaseException) -> str:
        return state.add_error(exc, self._api_key)

    def _format_error(self, exc: BaseException) -> str:
        return safe_error_message(exc, self._api_key)

    @staticmethod
    def _resolve_limit(
        value: int | None,
        default: int,
        name: str,
        *,
        maximum: int | None = None,
    ) -> int:
        resolved = default if value is None else value
        if isinstance(resolved, bool) or not isinstance(resolved, int) or resolved < 1:
            raise ValueError(f"{name} must be a positive integer")
        if maximum is not None and resolved > maximum:
            raise ValueError(f"{name} must not exceed {maximum}")
        return resolved

    def _begin_run(
        self, command: str, now: datetime
    ) -> tuple[_RunState, QuotaManager]:
        run_id = self.repository.start_run(command, started_at=now)
        state = _RunState(run_id=run_id)
        quota = QuotaManager(
            self.repository,
            run_id,
            now=now,
            search_daily_limit=self.settings.search_daily_limit,
            general_daily_limit=self.settings.general_daily_limit,
        )
        self._set_on_request(quota.reserve)
        return state, quota

    def _finalize(self, state: _RunState, *, force_status: str | None = None) -> dict[str, object]:
        state.progress.videos_found = len(state.found_ids)
        if force_status is not None:
            status = force_status
        elif state.errors:
            status = "partial" if state.had_work else "failed"
        else:
            status = "completed"
        error_text: str | None = None
        if state.errors:
            error_text = "\n".join(state.errors)[:MAX_ERROR_TEXT]
        self.repository.finish_run(
            state.run_id,
            status=status,
            error=error_text,
            progress=state.progress,
        )
        run = self.repository.get_run(state.run_id)
        if run is None:  # pragma: no cover - defensive
            raise LookupError(f"Collection run {state.run_id} disappeared")
        run["errors"] = list(state.errors)
        return run

    def _execute(
        self,
        command: str,
        operation: Callable[[_RunState, QuotaManager], None],
    ) -> dict[str, object]:
        now = self._now()
        state, quota = self._begin_run(command, now)
        try:
            operation(state, quota)
        except Exception as exc:
            self._add_error(state, exc)
            try:
                self._finalize(state, force_status="failed")
            finally:
                self._set_on_request(None)
            raise
        self._set_on_request(None)
        self._enqueue_stage8_jobs(state)
        return self._finalize(state)

    def _enqueue_stage8_jobs(self, state: _RunState) -> None:
        """Enqueue Stage 8 thumbnail/metadata jobs for collected videos.

        This is lightweight SQLite bookkeeping only; no image download or
        pattern analysis runs here. The worker stays disabled until explicitly
        started. Unchanged observations/snapshots produce identical dedupe keys.
        """

        if not state.stage8_video_ids and not state.stage8_channel_ids:
            return
        try:
            from discovery.patterns.config import Stage8Config
            from discovery.patterns.pipeline import Stage8Scheduler

            config = Stage8Config()
            if not config.auto_enqueue_enabled:
                return
            scheduler = Stage8Scheduler(
                self.repository.db, config, clock=self._clock
            )
            for video_id in sorted(state.stage8_video_ids):
                try:
                    scheduler.enqueue_collected_video(video_id)
                except Exception as exc:
                    state.add_error_message(
                        f"Stage8 enqueue skipped for {video_id}: "
                        f"{type(exc).__name__}: {exc}"
                    )
            for channel_id in sorted(state.stage8_channel_ids):
                try:
                    scheduler.enqueue_collected_channel(channel_id)
                except Exception as exc:
                    state.add_error_message(
                        f"Stage8 channel enqueue skipped for {channel_id}: "
                        f"{type(exc).__name__}: {exc}"
                    )
        except Exception as exc:
            state.add_error_message(
                f"Stage8 enqueue skipped: {type(exc).__name__}: {exc}"
            )

    @staticmethod
    def _extract_video_id(item: object) -> str | None:
        if not isinstance(item, Mapping):
            return None
        identifier = item.get("id")
        if not isinstance(identifier, Mapping):
            return None
        video_id = identifier.get("videoId")
        if isinstance(video_id, str) and video_id.strip():
            return video_id.strip()
        return None

    @staticmethod
    def _matches_content_type(video_format: str, content_type: str) -> bool:
        if content_type == "any":
            return True
        return video_format == content_type

    def _log_search(
        self,
        state: _RunState,
        query: SearchQuerySpec,
        *,
        results_count: int,
        pages_fetched: int,
        status: str,
        error: str | None,
    ) -> int:
        search_run_id = self.repository.add_search_run(
            query.phrase,
            results_count,
            run_id=state.run_id,
            searched_at=self._now(),
            search_query_id=query.id,
            pages_fetched=pages_fetched,
            status=status,
            error=error,
        )
        state.progress.search_queries_processed += 1
        return search_run_id

    # ----------------------------------------------------------- discover

    def discover(
        self,
        *,
        max_queries: int | None = None,
        max_pages: int | None = None,
        results_per_query: int | None = None,
    ) -> dict[str, object]:
        query_limit = self._resolve_limit(
            max_queries,
            self.settings.max_search_queries,
            "max_queries",
            maximum=MAX_QUERIES_HARD_LIMIT,
        )
        page_limit = self._resolve_limit(
            max_pages,
            self.settings.max_pages_per_query,
            "max_pages",
            maximum=MAX_PAGES_HARD_LIMIT,
        )
        results_limit = self._resolve_limit(
            results_per_query,
            self.settings.max_results_per_query,
            "results_per_query",
            maximum=50,
        )

        def operation(state: _RunState, quota: QuotaManager) -> None:
            now = self._now()
            queries = self.repository.get_active_search_queries(limit=query_limit)
            for query in queries:
                stop = self._process_query(
                    state,
                    query,
                    now=now,
                    max_pages=page_limit,
                    max_results=results_limit,
                )
                if stop:
                    break

        return self._execute("discover", operation)

    def _process_query(
        self,
        state: _RunState,
        query: SearchQuerySpec,
        *,
        now: datetime,
        max_pages: int,
        max_results: int,
    ) -> bool:
        """Process one search profile. Returns True when the whole run must stop."""

        lookback_days = query.published_within_days or self.settings.lookback_days
        published_after = now - timedelta(days=lookback_days)

        page_token: str | None = None
        seen_tokens: set[str] = set()
        pages_fetched = 0
        results_count = 0
        collected: list[tuple[str, int, int]] = []
        query_status = "completed"
        query_error: str | None = None

        while pages_fetched < max_pages:
            try:
                page: SearchPage = self.client.search_videos(
                    query.phrase,
                    published_after,
                    max_results,
                    language=query.language,
                    region=query.region,
                    order=query.order,
                    category_id=query.category_id,
                    content_type=query.content_type,
                    page_token=page_token,
                )
            except YouTubeAPIError as exc:
                query_error = self._add_error(state, exc)
                query_status = "partial" if pages_fetched > 0 else "failed"
                if exc.fatal:
                    self._log_search(
                        state,
                        query,
                        results_count=results_count,
                        pages_fetched=pages_fetched,
                        status=query_status,
                        error=query_error,
                    )
                    return True
                break

            pages_fetched += 1
            state.had_work = True
            state.progress.search_pages_fetched += 1
            items = page.items or []
            results_count += len(items)
            offset = len(collected)
            for index, item in enumerate(items):
                video_id = self._extract_video_id(item)
                if video_id is None:
                    state.progress.items_skipped += 1
                    continue
                state.found_ids.add(video_id)
                collected.append((video_id, offset + index + 1, pages_fetched))

            next_token = page.next_page_token
            if not next_token:
                break
            if next_token in seen_tokens:
                query_status = "partial"
                query_error = (
                    "PaginationError: YouTube returned a repeated nextPageToken "
                    f"for query {query.phrase!r}"
                )
                state.add_error_message(query_error)
                break
            seen_tokens.add(next_token)
            page_token = next_token

        search_run_id = self._log_search(
            state,
            query,
            results_count=results_count,
            pages_fetched=pages_fetched,
            status=query_status,
            error=query_error,
        )
        if pages_fetched == 0 or not collected:
            return False

        unique_items: dict[str, tuple[int, int]] = {}
        for video_id, position, page_number in collected:
            unique_items.setdefault(video_id, (position, page_number))

        # Fetch details only for IDs not yet fetched in this run.
        new_ids = [video_id for video_id in unique_items if video_id not in state.video_cache]
        for batch in chunks(new_ids, BATCH_SIZE):
            try:
                raw_videos = self.client.get_videos(batch)
            except YouTubeAPIError as exc:
                self._add_error(state, exc)
                state.progress.items_skipped += len(batch)
                if exc.fatal:
                    return True
                for video_id in batch:
                    state.video_cache[video_id] = None
                continue

            state.had_work = True
            parsed_by_id: dict[str, VideoData] = {}
            for item in raw_videos:
                parsed = parse_video(
                    item, short_max_seconds=self.settings.short_max_seconds
                )
                if parsed is not None:
                    parsed_by_id.setdefault(parsed.video_id, parsed)
            for video_id in batch:
                parsed = parsed_by_id.get(video_id)
                if parsed is None:
                    state.video_cache[video_id] = None
                    state.progress.items_skipped += 1
                else:
                    state.video_cache[video_id] = parsed

        accepted: list[tuple[str, int, int, VideoData]] = []
        for video_id, (position, page_number) in unique_items.items():
            video = state.video_cache.get(video_id)
            if video is None:
                continue
            if self._matches_content_type(video.format, query.content_type):
                accepted.append((video_id, position, page_number, video))
            else:
                state.progress.items_skipped += 1

        to_upsert = [
            (video_id, video)
            for video_id, _position, _page, video in accepted
            if video_id not in state.upserted_video_ids
        ]
        if to_upsert:
            existing_ids = self.repository.get_existing_video_ids(
                [video_id for video_id, _ in to_upsert]
            )
            for video_id, video in to_upsert:
                self.repository.upsert_video(video, run_id=state.run_id)
                state.upserted_video_ids.add(video_id)
                state.stage8_video_ids.add(video_id)
                if video_id in existing_ids:
                    state.progress.videos_updated += 1
                else:
                    state.progress.videos_new += 1
                state.had_work = True

        hits = [
            SearchHit(video_id, position=position, page_number=page_number)
            for video_id, position, page_number, _video in accepted
        ]
        if hits:
            self.repository.add_video_search_hits(search_run_id, hits)

        new_channel_ids: list[str] = []
        for _video_id, _position, _page, video in accepted:
            channel_id = video.channel_id
            if channel_id and channel_id not in state.channels_requested:
                state.channels_requested.add(channel_id)
                new_channel_ids.append(channel_id)
        return self._fetch_channels(state, new_channel_ids)

    def _fetch_channels(self, state: _RunState, channel_ids: list[str]) -> bool:
        """Fetch/upsert channel batches. Returns True when the run must stop."""

        for batch in chunks(channel_ids, BATCH_SIZE):
            try:
                raw_channels = self.client.get_channels(batch)
            except YouTubeAPIError as exc:
                self._add_error(state, exc)
                state.progress.items_skipped += len(batch)
                if exc.fatal:
                    return True
                continue

            state.had_work = True
            parsed_by_id: dict[str, ChannelData] = {}
            for item in raw_channels:
                parsed = parse_channel(item)
                if parsed is not None:
                    parsed_by_id.setdefault(parsed.channel_id, parsed)
            for channel_id in batch:
                channel = parsed_by_id.get(channel_id)
                if channel is None:
                    state.progress.items_skipped += 1
                    continue
                self.repository.upsert_channel(channel, run_id=state.run_id)
                state.stage8_channel_ids.add(channel_id)
                if channel_id not in state.channels_processed:
                    state.channels_processed.add(channel_id)
                    state.progress.channels_processed += 1
                state.had_work = True
        return False

    # ------------------------------------------------------------ refresh

    def refresh(
        self,
        *,
        video_limit: int | None = None,
        channel_limit: int | None = None,
    ) -> dict[str, object]:
        resolved_video_limit = self._resolve_limit(
            video_limit,
            self.settings.refresh_video_limit,
            "video_limit",
            maximum=100000,
        )
        resolved_channel_limit = self._resolve_limit(
            channel_limit,
            self.settings.channel_refresh_limit,
            "channel_limit",
            maximum=100000,
        )

        def operation(state: _RunState, quota: QuotaManager) -> None:
            stopped = self._refresh_channels(state, resolved_channel_limit)
            if not stopped:
                self._refresh_videos(state, resolved_video_limit)

        return self._execute("refresh", operation)

    def refresh_channels(self, *, limit: int | None = None) -> dict[str, object]:
        resolved_limit = self._resolve_limit(
            limit,
            self.settings.channel_refresh_limit,
            "limit",
            maximum=100000,
        )

        def operation(state: _RunState, quota: QuotaManager) -> None:
            self._refresh_channels(state, resolved_limit)

        return self._execute("channels", operation)

    def _refresh_channels(self, state: _RunState, limit: int) -> bool:
        channel_ids = self.repository.get_channel_ids(limit=limit, tracked_only=True)
        return self._fetch_channels(state, channel_ids)

    def _refresh_videos(self, state: _RunState, limit: int) -> bool:
        video_ids = self.repository.get_video_ids(limit=limit)
        for batch in chunks(video_ids, BATCH_SIZE):
            try:
                raw_videos = self.client.get_videos(batch)
            except YouTubeAPIError as exc:
                self._add_error(state, exc)
                state.progress.items_skipped += len(batch)
                if exc.fatal:
                    return True
                continue

            state.had_work = True
            parsed_by_id: dict[str, VideoData] = {}
            for item in raw_videos:
                parsed = parse_video(
                    item, short_max_seconds=self.settings.short_max_seconds
                )
                if parsed is not None:
                    parsed_by_id.setdefault(parsed.video_id, parsed)
            for video_id in batch:
                video = parsed_by_id.get(video_id)
                if video is None:
                    state.progress.items_skipped += 1
                    continue
                self.repository.upsert_video(video, run_id=state.run_id)
                state.stage8_video_ids.add(video_id)
                state.progress.videos_updated += 1
                state.had_work = True
        return False

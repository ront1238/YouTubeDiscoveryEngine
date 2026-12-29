from __future__ import annotations

from collections.abc import Callable, Iterable, Mapping, Sequence
from datetime import datetime, timedelta
from decimal import Decimal

from sqlalchemy import delete, func, inspect as sa_inspect, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from discovery.database.models import (
    AIAnalysis,
    AIAnalysisConcept,
    AIConcept,
    AILLMCall,
    AIRun,
    Channel,
    ChannelMetadataSnapshot,
    ChannelSnapshot,
    CollectionRun,
    SearchQuery,
    SearchRun,
    Video,
    VideoMetadataSnapshot,
    VideoSearchHit,
    VideoSnapshot,
)
from discovery.database.records import (
    ApiUsage,
    ChannelData,
    ChannelStats,
    RunProgress,
    SearchHit,
    SearchQuerySpec,
    VideoData,
    VideoStats,
    normalize_search_query,
)
from discovery.database.session import Database
from discovery.timeutils import parse_utc, to_utc, utc_now

RUN_STATUSES = frozenset({"running", "completed", "failed", "partial"})
SEARCH_RUN_STATUSES = frozenset({"completed", "partial", "failed"})
SEARCH_QUERY_UPDATE_FIELDS = frozenset(
    {
        "phrase",
        "language",
        "region",
        "published_within_days",
        "order",
        "category_id",
        "content_type",
        "active",
    }
)
API_CALL_COLUMNS = {
    "search.list": "search_list_calls",
    "videos.list": "videos_list_calls",
    "channels.list": "channels_list_calls",
}
RUN_DICT_FIELDS = (
    "id",
    "command",
    "started_at",
    "finished_at",
    "status",
    "error",
    "search_list_calls",
    "videos_list_calls",
    "channels_list_calls",
    "search_queries_processed",
    "search_pages_fetched",
    "videos_found",
    "videos_new",
    "videos_updated",
    "channels_processed",
    "items_skipped",
)


def _require_positive_limit(limit: int) -> None:
    if isinstance(limit, bool) or not isinstance(limit, int) or limit < 1:
        raise ValueError("limit must be a positive integer")


def _require_non_negative_int(value: int, field_name: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise ValueError(f"{field_name} must be a non-negative integer")
    return value


AI_MONEY_LIMIT = Decimal("1000000000000")


def _require_ai_money(value: object, field_name: str) -> Decimal | None:
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, Decimal):
        raise ValueError(f"{field_name} must be a Decimal or None")
    if not value.is_finite() or value < 0:
        raise ValueError(f"{field_name} must be a finite non-negative Decimal")
    if value >= AI_MONEY_LIMIT:
        raise ValueError(
            f"{field_name} must fit Numeric(18,6): at most 12 integer digits"
        )
    exponent = value.normalize().as_tuple().exponent
    if isinstance(exponent, int) and exponent < -6:
        raise ValueError(f"{field_name} must have at most 6 decimal places")
    return Decimal("0") if value == 0 else value


def _chunks(items: Sequence[object], size: int = 500):
    for index in range(0, len(items), size):
        yield items[index:index + size]


def _search_query_dict(query: SearchQuery) -> dict[str, object]:
    return {
        "id": query.id,
        "phrase": query.phrase,
        "language": query.language,
        "region": query.region,
        "published_within_days": query.published_within_days,
        "order": query.order,
        "category_id": query.category_id,
        "content_type": query.content_type,
        "active": bool(query.active),
        "created_at": query.created_at,
        "updated_at": query.updated_at,
    }


def _run_dict(run: CollectionRun) -> dict[str, object]:
    return {field: getattr(run, field) for field in RUN_DICT_FIELDS}


class Repository:
    """Persistence operations for channels, videos, snapshots, searches and runs.

    All writes are performed through SQLAlchemy sessions. Unknown statistics are
    stored as NULL. A single run can add at most one snapshot per entity; between
    different runs an identical snapshot is only written after the configured
    deduplication interval has elapsed since the previous snapshot.
    """

    def __init__(
        self,
        database: Database,
        *,
        snapshot_dedup_interval: timedelta = timedelta(minutes=15),
        clock: Callable[[], datetime] = utc_now,
    ) -> None:
        if snapshot_dedup_interval < timedelta(0):
            raise ValueError("snapshot_dedup_interval must not be negative")
        self.db = database
        self.snapshot_dedup_interval = snapshot_dedup_interval
        self._clock = clock

    def _now(self) -> datetime:
        return to_utc(self._clock())

    def now(self) -> datetime:
        """Return the repository clock in UTC (shared with the collector)."""

        return self._now()

    # ------------------------------------------------------------------ runs

    def start_run(self, command: str, *, started_at: datetime | None = None) -> int:
        command = command.strip()
        if not command:
            raise ValueError("command must not be empty")
        if len(command) > 32:
            raise ValueError("command must not exceed 32 characters")
        timestamp = to_utc(started_at) if started_at is not None else self._now()
        with self.db.session() as session:
            run = CollectionRun(
                command=command,
                started_at=timestamp,
                status="running",
            )
            session.add(run)
            session.flush()
            return int(run.id)

    def finish_run(
        self,
        run_id: int,
        *,
        status: str = "completed",
        error: str | None = None,
        finished_at: datetime | None = None,
        progress: RunProgress | None = None,
    ) -> None:
        if status not in RUN_STATUSES:
            raise ValueError(f"Unsupported run status: {status}")
        timestamp = to_utc(finished_at) if finished_at is not None else self._now()
        with self.db.session() as session:
            run = session.get(CollectionRun, run_id)
            if run is None:
                raise LookupError(f"Collection run {run_id} does not exist")
            run.status = status
            run.error = error
            run.finished_at = timestamp
            if progress is not None:
                for field_name in RunProgress.__dataclass_fields__:
                    value = getattr(progress, field_name)
                    if (
                        isinstance(value, bool)
                        or not isinstance(value, int)
                        or value < 0
                    ):
                        raise ValueError(f"{field_name} must be a non-negative integer")
                    setattr(run, field_name, value)

    def increment_run_api_call(self, run_id: int, method: str) -> None:
        column_name = API_CALL_COLUMNS.get(method)
        if column_name is None:
            raise ValueError(f"Unsupported YouTube API method: {method}")
        column = getattr(CollectionRun, column_name)
        with self.db.session() as session:
            result = session.execute(
                update(CollectionRun)
                .where(CollectionRun.id == run_id)
                .values({column_name: column + 1})
            )
            if result.rowcount == 0:
                raise LookupError(f"Collection run {run_id} does not exist")

    def get_api_usage(self, day_start: datetime, day_end: datetime) -> ApiUsage:
        start = to_utc(day_start)
        end = to_utc(day_end)
        with self.db.session() as session:
            row = session.execute(
                select(
                    func.coalesce(func.sum(CollectionRun.search_list_calls), 0),
                    func.coalesce(func.sum(CollectionRun.videos_list_calls), 0),
                    func.coalesce(func.sum(CollectionRun.channels_list_calls), 0),
                ).where(
                    CollectionRun.started_at >= start,
                    CollectionRun.started_at < end,
                )
            ).one()
            return ApiUsage(
                search_list_calls=int(row[0]),
                videos_list_calls=int(row[1]),
                channels_list_calls=int(row[2]),
            )

    def get_run(self, run_id: int) -> dict[str, object] | None:
        with self.db.session() as session:
            run = session.get(CollectionRun, run_id)
            return None if run is None else _run_dict(run)

    def list_runs(self, limit: int = 10) -> list[dict[str, object]]:
        _require_positive_limit(limit)
        with self.db.session() as session:
            runs = session.scalars(
                select(CollectionRun).order_by(CollectionRun.id.desc()).limit(limit)
            ).all()
            return [_run_dict(run) for run in runs]

    def add_search_run(
        self,
        query: str,
        results_count: int,
        *,
        run_id: int,
        searched_at: datetime | None = None,
        search_query_id: int | None = None,
        pages_fetched: int = 0,
        status: str = "completed",
        error: str | None = None,
    ) -> int:
        if not isinstance(query, str) or not query.strip():
            raise ValueError("query must be a non-empty string")
        _require_non_negative_int(results_count, "results_count")
        _require_non_negative_int(pages_fetched, "pages_fetched")
        if status not in SEARCH_RUN_STATUSES:
            raise ValueError(f"Unsupported search run status: {status}")
        timestamp = to_utc(searched_at) if searched_at is not None else self._now()
        with self.db.session() as session:
            self._require_run(session, run_id)
            if search_query_id is not None and session.get(SearchQuery, search_query_id) is None:
                raise LookupError(f"Search query {search_query_id} does not exist")
            search_run = SearchRun(
                query=query.strip(),
                results_count=results_count,
                searched_at=timestamp,
                collection_run_id=run_id,
                search_query_id=search_query_id,
                pages_fetched=pages_fetched,
                status=status,
                error=error,
            )
            session.add(search_run)
            session.flush()
            return int(search_run.id)

    # --------------------------------------------------------- search queries

    def create_search_query(
        self,
        phrase: str,
        *,
        language: str | None = None,
        region: str | None = None,
        published_within_days: int | None = None,
        order: str = "date",
        category_id: str | None = None,
        content_type: str = "any",
        active: bool = True,
    ) -> int:
        values = normalize_search_query(
            phrase=phrase,
            language=language,
            region=region,
            published_within_days=published_within_days,
            order=order,
            category_id=category_id,
            content_type=content_type,
            active=active,
        )
        now = self._now()
        with self.db.session() as session:
            query = SearchQuery(**values, created_at=now, updated_at=now)
            session.add(query)
            session.flush()
            return int(query.id)

    def list_search_queries(self, *, active_only: bool = False) -> list[dict[str, object]]:
        with self.db.session() as session:
            statement = select(SearchQuery).order_by(SearchQuery.id.asc())
            if active_only:
                statement = statement.where(SearchQuery.active.is_(True))
            return [_search_query_dict(query) for query in session.scalars(statement).all()]

    def get_search_query(self, query_id: int) -> dict[str, object] | None:
        with self.db.session() as session:
            query = session.get(SearchQuery, query_id)
            return None if query is None else _search_query_dict(query)

    def get_active_search_queries(self, limit: int | None = None) -> list[SearchQuerySpec]:
        if limit is not None:
            _require_positive_limit(limit)
        with self.db.session() as session:
            statement = (
                select(SearchQuery)
                .where(SearchQuery.active.is_(True))
                .order_by(SearchQuery.id.asc())
            )
            if limit is not None:
                statement = statement.limit(limit)
            return [
                SearchQuerySpec(
                    id=int(query.id),
                    phrase=query.phrase,
                    language=query.language,
                    region=query.region,
                    published_within_days=query.published_within_days,
                    order=query.order,
                    category_id=query.category_id,
                    content_type=query.content_type,
                    active=bool(query.active),
                )
                for query in session.scalars(statement).all()
            ]

    def update_search_query(self, query_id: int, changes: Mapping[str, object]) -> bool:
        unknown_fields = set(changes) - SEARCH_QUERY_UPDATE_FIELDS
        if unknown_fields:
            raise ValueError(f"Unsupported search query fields: {sorted(unknown_fields)}")
        with self.db.session() as session:
            query = session.get(SearchQuery, query_id)
            if query is None:
                raise LookupError(f"Search query {query_id} does not exist")
            if not changes:
                return False
            merged = {
                "phrase": changes["phrase"] if "phrase" in changes else query.phrase,
                "language": changes["language"] if "language" in changes else query.language,
                "region": changes["region"] if "region" in changes else query.region,
                "published_within_days": (
                    changes["published_within_days"]
                    if "published_within_days" in changes
                    else query.published_within_days
                ),
                "order": changes["order"] if "order" in changes else query.order,
                "category_id": (
                    changes["category_id"] if "category_id" in changes else query.category_id
                ),
                "content_type": (
                    changes["content_type"] if "content_type" in changes else query.content_type
                ),
                "active": changes["active"] if "active" in changes else bool(query.active),
            }
            values = normalize_search_query(**merged)
            for field_name, value in values.items():
                setattr(query, field_name, value)
            query.updated_at = self._now()
            return True

    def set_search_query_active(self, query_id: int, active: bool) -> bool:
        try:
            return self.update_search_query(query_id, {"active": active})
        except LookupError:
            return False

    def delete_search_query(self, query_id: int) -> bool:
        with self.db.session() as session:
            query = session.get(SearchQuery, query_id)
            if query is None:
                return False
            session.execute(
                update(SearchRun)
                .where(SearchRun.search_query_id == query_id)
                .values(search_query_id=None)
            )
            session.execute(delete(SearchQuery).where(SearchQuery.id == query_id))
            return True

    # -------------------------------------------------------------- channels

    def upsert_channel(self, channel: ChannelData, *, run_id: int) -> bool:
        """Insert or update channel metadata and optionally append a snapshot.

        Returns True when a new channel snapshot was written.
        """

        now = self._now()
        with self.db.session() as session:
            self._require_run(session, run_id)
            entity = session.get(Channel, channel.channel_id)
            if entity is None:
                entity = Channel(
                    channel_id=channel.channel_id,
                    created_at=now,
                    updated_at=now,
                )
                session.add(entity)
            else:
                entity.updated_at = now
            self._apply_channel_fields(entity, channel)
            session.flush()
            self._record_channel_metadata_snapshot(
                session,
                entity,
                run_id=run_id,
                captured_at=now,
            )
            if channel.thumbnail_urls is not None or channel.banner_url is not None:
                from discovery.database.models import ChannelVisualMetadata

                latest_visual = session.scalars(
                    select(ChannelVisualMetadata)
                    .where(ChannelVisualMetadata.channel_id == entity.channel_id)
                    .order_by(
                        ChannelVisualMetadata.captured_at.desc(),
                        ChannelVisualMetadata.id.desc(),
                    )
                    .limit(1)
                ).first()
                avatar_urls = dict(channel.thumbnail_urls) if channel.thumbnail_urls else None
                if (
                    latest_visual is None
                    or latest_visual.avatar_urls != avatar_urls
                    or latest_visual.banner_url != channel.banner_url
                ):
                    session.add(
                        ChannelVisualMetadata(
                            channel_id=entity.channel_id,
                            run_id=run_id,
                            captured_at=now,
                            avatar_urls=avatar_urls,
                            banner_url=channel.banner_url,
                        )
                    )
                    session.flush()

            if channel.stats is None or not channel.stats.has_measurements:
                return False
            return self._record_channel_snapshot(
                session,
                channel_id=channel.channel_id,
                stats=channel.stats,
                run_id=run_id,
                captured_at=now,
            )

    @staticmethod
    def _apply_channel_fields(entity: Channel, channel: ChannelData) -> None:
        if channel.title is not None:
            entity.title = channel.title
        published_at = parse_utc(channel.published_at)
        if published_at is not None:
            entity.published_at = published_at
        if channel.country is not None and channel.country.strip():
            entity.country = channel.country.strip().upper()

    def _record_channel_metadata_snapshot(
        self,
        session: Session,
        entity: Channel,
        *,
        run_id: int,
        captured_at: datetime,
    ) -> bool:
        """Append a channel metadata version only when effective metadata changed.

        No historical versions are fabricated for channels that existed before
        migration 0008; their first version is recorded on the next update.
        """

        current = _channel_metadata_values(entity)
        latest = session.scalars(
            select(ChannelMetadataSnapshot)
            .where(ChannelMetadataSnapshot.channel_id == entity.channel_id)
            .order_by(
                ChannelMetadataSnapshot.captured_at.desc(),
                ChannelMetadataSnapshot.id.desc(),
            )
            .limit(1)
        ).first()
        if latest is not None and _channel_metadata_values(latest) == current:
            return False

        session.add(
            ChannelMetadataSnapshot(
                channel_id=entity.channel_id,
                run_id=run_id,
                captured_at=captured_at,
                **current,
            )
        )
        session.flush()
        return True

    def _record_channel_snapshot(
        self,
        session: Session,
        *,
        channel_id: str,
        stats: ChannelStats,
        run_id: int,
        captured_at: datetime,
    ) -> bool:
        existing_in_run = session.scalar(
            select(ChannelSnapshot.id)
            .where(
                ChannelSnapshot.channel_id == channel_id,
                ChannelSnapshot.run_id == run_id,
            )
            .limit(1)
        )
        if existing_in_run is not None:
            return False

        latest = session.scalars(
            select(ChannelSnapshot)
            .where(ChannelSnapshot.channel_id == channel_id)
            .order_by(ChannelSnapshot.captured_at.desc(), ChannelSnapshot.id.desc())
            .limit(1)
        ).first()
        if latest is not None and _same_channel_stats(latest, stats):
            if captured_at - latest.captured_at < self.snapshot_dedup_interval:
                return False

        snapshot = ChannelSnapshot(
            channel_id=channel_id,
            run_id=run_id,
            captured_at=captured_at,
            subscriber_count=stats.subscriber_count,
            total_views=stats.total_views,
            video_count=stats.video_count,
        )
        try:
            with session.begin_nested():
                session.add(snapshot)
                session.flush()
        except IntegrityError:
            return False
        return True

    # ---------------------------------------------------------------- videos

    def upsert_video(self, video: VideoData, *, run_id: int) -> bool:
        """Insert or update video metadata and optionally append a snapshot.

        Missing metadata fields never overwrite previously known values. Statistics
        are stored only in video_snapshots; an empty/absent statistics payload does
        not create a snapshot. Returns True when a new snapshot was written.
        """

        now = self._now()
        with self.db.session() as session:
            self._require_run(session, run_id)
            self._ensure_channel_exists(session, video, now, run_id=run_id)

            entity = session.get(Video, video.video_id)
            if entity is None:
                entity = Video(
                    video_id=video.video_id,
                    created_at=now,
                    updated_at=now,
                    video_url=video.video_url
                    or f"https://www.youtube.com/watch?v={video.video_id}",
                )
                session.add(entity)
            else:
                entity.updated_at = now

            if video.channel_id is not None:
                entity.channel_id = video.channel_id
            self._apply_video_fields(entity, video)
            session.flush()
            self._record_metadata_snapshot(session, entity, run_id=run_id, captured_at=now)
            if video.thumbnail_urls:
                # Stage 8.1: URL metadata history only; no image is downloaded
                # by Collector and no extra YouTube API request is made.
                from discovery.vision.thumbnails import record_thumbnail_metadata

                record_thumbnail_metadata(
                    session,
                    video_id=entity.video_id,
                    thumbnails=video.thumbnail_urls,
                    observed_at=now,
                    run_id=run_id,
                )

            if video.stats is None or not video.stats.has_measurements:
                return False
            return self._record_video_snapshot(
                session,
                video_id=video.video_id,
                stats=video.stats,
                run_id=run_id,
                captured_at=now,
            )

    def _ensure_channel_exists(
        self,
        session: Session,
        video: VideoData,
        now: datetime,
        *,
        run_id: int,
    ) -> None:
        if video.channel_id is None:
            return
        if session.get(Channel, video.channel_id) is not None:
            return
        entity = Channel(
            channel_id=video.channel_id,
            title=video.channel_title,
            created_at=now,
            updated_at=now,
        )
        session.add(entity)
        session.flush()
        self._record_channel_metadata_snapshot(
            session,
            entity,
            run_id=run_id,
            captured_at=now,
        )

    @staticmethod
    def _apply_video_fields(entity: Video, video: VideoData) -> None:
        if video.channel_title is not None:
            entity.channel_title = video.channel_title
        if video.title is not None:
            entity.title = video.title
        if video.description is not None:
            entity.description = video.description
        published_at = parse_utc(video.published_at)
        if published_at is not None:
            entity.published_at = published_at
        if video.duration is not None:
            entity.duration = video.duration
        if video.duration_seconds is not None:
            entity.duration_seconds = video.duration_seconds
        if video.video_url is not None:
            entity.video_url = video.video_url
        if video.default_language is not None:
            entity.default_language = video.default_language
        if video.default_audio_language is not None:
            entity.default_audio_language = video.default_audio_language
        if video.category_id is not None:
            entity.category_id = video.category_id
        if video.live_broadcast_content is not None:
            entity.live_broadcast_content = video.live_broadcast_content
        if video.definition is not None:
            entity.definition = video.definition
        if video.has_captions is not None:
            entity.has_captions = video.has_captions
        if video.licensed_content is not None:
            entity.licensed_content = video.licensed_content
        if video.embeddable is not None:
            entity.embeddable = video.embeddable
        if video.tags is not None:
            # Tags are a set semantically; canonical ordering makes metadata
            # history deduplication insensitive to API order changes.
            entity.tags = sorted(set(video.tags))
        if video.topic_categories is not None:
            # Three API states are distinct:
            # * None  -> field absent: keep previously known value;
            # * ()    -> present but empty: do not silently erase known non-empty
            #            categories; establish a known-empty value only when
            #            nothing was known before;
            # * data  -> replace with the new confirmed categories.
            if len(video.topic_categories) > 0:
                entity.topic_categories = list(video.topic_categories)
            elif entity.topic_categories is None:
                entity.topic_categories = []
        # "unknown" means duration was unavailable; it must not erase a known
        # heuristic classification or its estimate flag from an earlier refresh.
        if video.format != "unknown" or entity.format is None:
            entity.format = video.format
            entity.format_is_estimate = video.format_is_estimate

    def _record_metadata_snapshot(
        self,
        session: Session,
        entity: Video,
        *,
        run_id: int,
        captured_at: datetime,
    ) -> bool:
        """Append a metadata version only when effective metadata actually changed.

        Metadata snapshots are separate from statistics snapshots: absent API fields
        never erase known metadata, and an unchanged effective state creates no
        duplicate version. Legacy videos receive their first version only when they
        are next updated, never with a backdated timestamp.
        """

        current = _metadata_values(entity)
        latest = session.scalars(
            select(VideoMetadataSnapshot)
            .where(VideoMetadataSnapshot.video_id == entity.video_id)
            .order_by(
                VideoMetadataSnapshot.captured_at.desc(),
                VideoMetadataSnapshot.id.desc(),
            )
            .limit(1)
        ).first()
        if latest is not None and _metadata_values(latest) == current:
            return False

        session.add(
            VideoMetadataSnapshot(
                video_id=entity.video_id,
                run_id=run_id,
                captured_at=captured_at,
                **current,
            )
        )
        session.flush()
        return True

    def _record_video_snapshot(
        self,
        session: Session,
        *,
        video_id: str,
        stats: VideoStats,
        run_id: int,
        captured_at: datetime,
    ) -> bool:
        existing_in_run = session.scalar(
            select(VideoSnapshot.id)
            .where(
                VideoSnapshot.video_id == video_id,
                VideoSnapshot.run_id == run_id,
            )
            .limit(1)
        )
        if existing_in_run is not None:
            return False

        latest = session.scalars(
            select(VideoSnapshot)
            .where(VideoSnapshot.video_id == video_id)
            .order_by(VideoSnapshot.captured_at.desc(), VideoSnapshot.id.desc())
            .limit(1)
        ).first()
        if latest is not None and _same_video_stats(latest, stats):
            if captured_at - latest.captured_at < self.snapshot_dedup_interval:
                return False

        snapshot = VideoSnapshot(
            video_id=video_id,
            run_id=run_id,
            captured_at=captured_at,
            view_count=stats.view_count,
            like_count=stats.like_count,
            comment_count=stats.comment_count,
        )
        try:
            with session.begin_nested():
                session.add(snapshot)
                session.flush()
        except IntegrityError:
            return False
        return True

    @staticmethod
    def _require_run(session: Session, run_id: int) -> CollectionRun:
        run = session.get(CollectionRun, run_id)
        if run is None:
            raise LookupError(f"Collection run {run_id} does not exist")
        return run

    # ---------------------------------------------------------- search hits

    def add_video_search_hits(
        self, search_run_id: int, hits: Sequence[SearchHit]
    ) -> int:
        """Persist query -> video hits, skipping unknown videos and duplicates."""

        if not hits:
            return 0
        normalized: dict[str, SearchHit] = {}
        for hit in hits:
            if not isinstance(hit, SearchHit):
                raise TypeError("hits must contain SearchHit instances")
            if hit.position is not None:
                _require_positive_limit(hit.position)
            if hit.page_number is not None:
                _require_positive_limit(hit.page_number)
            normalized.setdefault(hit.video_id, hit)

        with self.db.session() as session:
            if session.get(SearchRun, search_run_id) is None:
                raise LookupError(f"Search run {search_run_id} does not exist")
            existing_hits = set(
                session.scalars(
                    select(VideoSearchHit.video_id).where(
                        VideoSearchHit.search_run_id == search_run_id
                    )
                ).all()
            )
            existing_videos: set[str] = set()
            candidate_ids = [
                video_id for video_id in normalized if video_id not in existing_hits
            ]
            for batch in _chunks(candidate_ids):
                existing_videos.update(
                    session.scalars(
                        select(Video.video_id).where(Video.video_id.in_(batch))
                    ).all()
                )
            inserted = 0
            for video_id, hit in normalized.items():
                if video_id in existing_hits or video_id not in existing_videos:
                    continue
                session.add(
                    VideoSearchHit(
                        search_run_id=search_run_id,
                        video_id=video_id,
                        position=hit.position,
                        page_number=hit.page_number,
                    )
                )
                inserted += 1
            session.flush()
            return inserted

    # --------------------------------------------------------------- queries

    def get_video_ids(self, limit: int = 500) -> list[str]:
        _require_positive_limit(limit)
        with self.db.session() as session:
            rows = session.scalars(
                select(Video.video_id)
                .order_by(Video.updated_at.asc(), Video.video_id.asc())
                .limit(limit)
            ).all()
            return list(rows)

    def get_channel_ids(self, limit: int = 500, *, tracked_only: bool = True) -> list[str]:
        _require_positive_limit(limit)
        with self.db.session() as session:
            statement = select(Channel.channel_id)
            if tracked_only:
                statement = statement.where(Channel.tracked.is_(True))
            statement = statement.order_by(
                Channel.updated_at.asc(), Channel.channel_id.asc()
            ).limit(limit)
            return list(session.scalars(statement).all())

    def set_channel_tracked(self, channel_id: str, tracked: bool) -> bool:
        with self.db.session() as session:
            channel = session.get(Channel, channel_id)
            if channel is None:
                return False
            channel.tracked = bool(tracked)
            return True

    def get_existing_video_ids(self, video_ids: Iterable[str]) -> set[str]:
        unique_ids = list(dict.fromkeys(video_ids))
        existing: set[str] = set()
        if not unique_ids:
            return existing
        with self.db.session() as session:
            for batch in _chunks(unique_ids):
                existing.update(
                    session.scalars(
                        select(Video.video_id).where(Video.video_id.in_(batch))
                    ).all()
                )
        return existing

    def list_video_report_rows(
        self, *, as_of: datetime | None = None
    ) -> list[dict[str, object]]:
        """Return videos with their latest video and channel snapshots (if any).

        When ``as_of`` is supplied, only snapshots and historical metadata
        versions captured at or before that moment are considered, so historical
        reports cannot see future statistics, titles, formats or channel names.
        Legacy entities with no metadata-history rows at all retain a current
        compat fallback only when their entity row itself existed at ``as_of``.
        """

        cutoff = to_utc(as_of) if as_of is not None else None
        video_statement = select(
            VideoSnapshot.video_id.label("video_id"),
            VideoSnapshot.view_count.label("view_count"),
            VideoSnapshot.like_count.label("like_count"),
            VideoSnapshot.comment_count.label("comment_count"),
            VideoSnapshot.captured_at.label("captured_at"),
            func.row_number()
            .over(
                partition_by=VideoSnapshot.video_id,
                order_by=(VideoSnapshot.captured_at.desc(), VideoSnapshot.id.desc()),
            )
            .label("row_number"),
        )
        if cutoff is not None:
            video_statement = video_statement.where(VideoSnapshot.captured_at <= cutoff)
        video_ranked = video_statement.subquery("video_snapshot_ranked")
        video_latest = (
            select(video_ranked)
            .where(video_ranked.c.row_number == 1)
            .subquery("video_snapshot_latest")
        )

        channel_statement = select(
            ChannelSnapshot.channel_id.label("channel_id"),
            ChannelSnapshot.subscriber_count.label("subscriber_count"),
            ChannelSnapshot.captured_at.label("captured_at"),
            func.row_number()
            .over(
                partition_by=ChannelSnapshot.channel_id,
                order_by=(ChannelSnapshot.captured_at.desc(), ChannelSnapshot.id.desc()),
            )
            .label("row_number"),
        )
        if cutoff is not None:
            channel_statement = channel_statement.where(ChannelSnapshot.captured_at <= cutoff)
        channel_ranked = channel_statement.subquery("channel_snapshot_ranked")
        channel_latest = (
            select(channel_ranked)
            .where(channel_ranked.c.row_number == 1)
            .subquery("channel_snapshot_latest")
        )

        columns = [
            Video.video_id,
            Video.channel_id,
            Video.channel_title.label("video_channel_title"),
            Video.title,
            Video.video_url,
            Video.published_at,
            Video.duration,
            Video.duration_seconds,
            Video.default_language,
            Video.default_audio_language,
            Video.category_id,
            Video.format,
            Video.format_is_estimate,
            video_latest.c.view_count,
            video_latest.c.like_count,
            video_latest.c.comment_count,
            video_latest.c.captured_at.label("snapshot_at"),
            Channel.title.label("channel_title"),
            channel_latest.c.subscriber_count,
            channel_latest.c.captured_at.label("channel_snapshot_at"),
        ]
        join_metadata = cutoff is not None
        if join_metadata:
            metadata_statement = (
                select(
                    VideoMetadataSnapshot.video_id.label("video_id"),
                    VideoMetadataSnapshot.id.label("metadata_id"),
                    VideoMetadataSnapshot.title.label("meta_title"),
                    VideoMetadataSnapshot.format.label("meta_format"),
                    VideoMetadataSnapshot.format_is_estimate.label("meta_format_is_estimate"),
                    VideoMetadataSnapshot.default_language.label("meta_default_language"),
                    VideoMetadataSnapshot.default_audio_language.label("meta_default_audio_language"),
                    VideoMetadataSnapshot.category_id.label("meta_category_id"),
                    VideoMetadataSnapshot.duration_seconds.label("meta_duration_seconds"),
                    VideoMetadataSnapshot.channel_id.label("meta_channel_id"),
                    func.row_number()
                    .over(
                        partition_by=VideoMetadataSnapshot.video_id,
                        order_by=(
                            VideoMetadataSnapshot.captured_at.desc(),
                            VideoMetadataSnapshot.id.desc(),
                        ),
                    )
                    .label("row_number"),
                )
                .where(VideoMetadataSnapshot.captured_at <= cutoff)
            )
            metadata_ranked = metadata_statement.subquery("video_metadata_ranked")
            metadata_latest = (
                select(metadata_ranked)
                .where(metadata_ranked.c.row_number == 1)
                .subquery("video_metadata_latest")
            )
            metadata_history = (
                select(
                    VideoMetadataSnapshot.video_id.label("video_id"),
                    func.count(VideoMetadataSnapshot.id).label("history_count"),
                )
                .group_by(VideoMetadataSnapshot.video_id)
                .subquery("video_metadata_history")
            )
            channel_metadata_statement = (
                select(
                    ChannelMetadataSnapshot.channel_id.label("channel_id"),
                    ChannelMetadataSnapshot.id.label("channel_metadata_id"),
                    ChannelMetadataSnapshot.title.label("channel_meta_title"),
                    func.row_number()
                    .over(
                        partition_by=ChannelMetadataSnapshot.channel_id,
                        order_by=(
                            ChannelMetadataSnapshot.captured_at.desc(),
                            ChannelMetadataSnapshot.id.desc(),
                        ),
                    )
                    .label("row_number"),
                )
                .where(ChannelMetadataSnapshot.captured_at <= cutoff)
            )
            channel_metadata_ranked = channel_metadata_statement.subquery(
                "channel_metadata_ranked"
            )
            channel_metadata_latest = (
                select(channel_metadata_ranked)
                .where(channel_metadata_ranked.c.row_number == 1)
                .subquery("channel_metadata_latest")
            )
            channel_metadata_history = (
                select(
                    ChannelMetadataSnapshot.channel_id.label("channel_id"),
                    func.count(ChannelMetadataSnapshot.id).label("history_count"),
                )
                .group_by(ChannelMetadataSnapshot.channel_id)
                .subquery("channel_metadata_history")
            )
            effective_channel_id = func.coalesce(
                metadata_latest.c.meta_channel_id, Video.channel_id
            )
            columns.extend(
                [
                    metadata_latest.c.metadata_id,
                    metadata_latest.c.meta_title,
                    metadata_latest.c.meta_format,
                    metadata_latest.c.meta_format_is_estimate,
                    metadata_latest.c.meta_default_language,
                    metadata_latest.c.meta_default_audio_language,
                    metadata_latest.c.meta_category_id,
                    metadata_latest.c.meta_duration_seconds,
                    metadata_latest.c.meta_channel_id,
                    metadata_history.c.history_count.label("metadata_history_count"),
                    Video.created_at.label("video_created_at"),
                    effective_channel_id.label("effective_channel_id"),
                    channel_metadata_latest.c.channel_metadata_id,
                    channel_metadata_latest.c.channel_meta_title,
                    channel_metadata_history.c.history_count.label(
                        "channel_metadata_history_count"
                    ),
                    Channel.created_at.label("channel_created_at"),
                ]
            )
            statement = (
                select(*columns)
                .select_from(Video)
                .outerjoin(video_latest, video_latest.c.video_id == Video.video_id)
                .outerjoin(metadata_latest, metadata_latest.c.video_id == Video.video_id)
                .outerjoin(
                    metadata_history, metadata_history.c.video_id == Video.video_id
                )
                .outerjoin(Channel, Channel.channel_id == effective_channel_id)
                .outerjoin(
                    channel_metadata_latest,
                    channel_metadata_latest.c.channel_id == effective_channel_id,
                )
                .outerjoin(
                    channel_metadata_history,
                    channel_metadata_history.c.channel_id == effective_channel_id,
                )
                .outerjoin(
                    channel_latest,
                    channel_latest.c.channel_id == effective_channel_id,
                )
            )
        else:
            statement = (
                select(*columns)
                .select_from(Video)
                .outerjoin(video_latest, video_latest.c.video_id == Video.video_id)
                .outerjoin(Channel, Channel.channel_id == Video.channel_id)
                .outerjoin(channel_latest, channel_latest.c.channel_id == Video.channel_id)
            )
        with self.db.session() as session:
            raw_rows = [dict(row) for row in session.execute(statement).mappings().all()]
            if cutoff is None:
                return raw_rows
            for row in raw_rows:
                metadata_row_exists = row.get("metadata_id") is not None
                if metadata_row_exists:
                    row["title"] = row.get("meta_title")
                    row["format"] = row.get("meta_format") or "unknown"
                    row["format_is_estimate"] = bool(
                        row.get("meta_format_is_estimate", True)
                    )
                    row["default_language"] = row.get("meta_default_language")
                    row["default_audio_language"] = row.get("meta_default_audio_language")
                    row["category_id"] = row.get("meta_category_id")
                    row["duration_seconds"] = row.get("meta_duration_seconds")
                    if row.get("duration_seconds") != row.get("meta_duration_seconds"):
                        row["duration"] = None
                elif (row.get("metadata_history_count") or 0) == 0:
                    # Legacy entity created through old import without metadata
                    # history: current fields are visible only if the row existed.
                    created_at = row.get("video_created_at")
                    if created_at is not None and to_utc(created_at) <= cutoff:
                        pass
                    else:
                        row["title"] = None
                        row["format"] = "unknown"
                        row["format_is_estimate"] = True
                        row["default_language"] = None
                        row["default_audio_language"] = None
                        row["category_id"] = None
                        row["duration"] = None
                        row["duration_seconds"] = None
                else:
                    row["title"] = None
                    row["format"] = "unknown"
                    row["format_is_estimate"] = True
                    row["default_language"] = None
                    row["default_audio_language"] = None
                    row["category_id"] = None
                    row["duration"] = None
                    row["duration_seconds"] = None

                channel_metadata_exists = row.get("channel_metadata_id") is not None
                if channel_metadata_exists:
                    row["channel_title"] = row.get("channel_meta_title")
                elif (row.get("channel_metadata_history_count") or 0) == 0:
                    channel_created_at = row.get("channel_created_at")
                    if channel_created_at is None or to_utc(channel_created_at) > cutoff:
                        row["channel_title"] = None
                        row["video_channel_title"] = None
                    elif row.get("channel_title") is None:
                        row["channel_title"] = None
                else:
                    row["channel_title"] = None
                    row["video_channel_title"] = None
                if row.get("channel_title") is not None:
                    row["video_channel_title"] = row["channel_title"]
            return raw_rows

    # ------------------------------------------------------------- AI Analyst

    @staticmethod
    def _require_ai_text(value: object, field_name: str, *, max_length: int | None = None) -> str:
        if not isinstance(value, str) or not value.strip():
            raise ValueError(f"{field_name} must be a non-empty string")
        cleaned = value.strip()
        if max_length is not None and len(cleaned) > max_length:
            raise ValueError(f"{field_name} must not exceed {max_length} characters")
        return cleaned

    @staticmethod
    def _ai_row_dict(row: object) -> dict[str, object]:
        mapper = sa_inspect(type(row))
        return {
            attr.columns[0].name: getattr(row, attr.key)
            for attr in mapper.column_attrs  # type: ignore[union-attr]
        }

    def create_ai_run(
        self,
        *,
        run_key: str,
        calculated_at: datetime,
        as_of: datetime,
        analysis_type: str,
        target_type: str,
        target_id: str,
        target_key: str,
        algorithm_version: str,
        schema_version: str,
        evidence_fingerprint: str,
        attempt: int = 1,
        batch_id: str | None = None,
        mode: str = "deterministic",
        provider: str | None = None,
        model: str | None = None,
        prompt_version: str | None = None,
        analysis_language: str = "ru",
        concept_language: str | None = None,
        status: str = "running",
        parameters: dict | None = None,
        requested_scope: dict | None = None,
        analyses_count: int = 0,
        ai_calls_count: int = 0,
        input_tokens: int = 0,
        output_tokens: int = 0,
        estimated_cost: Decimal | None = None,
        cost_currency: str | None = None,
        cost_status: str | None = None,
        limitations: dict | None = None,
        created_at: datetime | None = None,
    ) -> int:
        run_key = self._require_ai_text(run_key, "run_key", max_length=64)
        analysis_type = self._require_ai_text(analysis_type, "analysis_type", max_length=32)
        target_type = self._require_ai_text(target_type, "target_type", max_length=16)
        target_id = self._require_ai_text(target_id, "target_id", max_length=64)
        target_key = self._require_ai_text(target_key, "target_key", max_length=128)
        algorithm_version = self._require_ai_text(
            algorithm_version, "algorithm_version", max_length=32
        )
        schema_version = self._require_ai_text(schema_version, "schema_version", max_length=32)
        evidence_fingerprint = self._require_ai_text(
            evidence_fingerprint, "evidence_fingerprint", max_length=64
        )
        if isinstance(attempt, bool) or not isinstance(attempt, int) or attempt < 1:
            raise ValueError("attempt must be a positive integer")
        for field_name, value in (
            ("analyses_count", analyses_count),
            ("ai_calls_count", ai_calls_count),
            ("input_tokens", input_tokens),
            ("output_tokens", output_tokens),
        ):
            _require_non_negative_int(value, field_name)
        if estimated_cost is not None:
            estimated_cost = _require_ai_money(estimated_cost, "estimated_cost")
        created = to_utc(created_at) if created_at is not None else self._now()
        with self.db.session() as session:
            run = AIRun(
                run_key=run_key,
                attempt=attempt,
                batch_id=batch_id,
                calculated_at=to_utc(calculated_at),
                as_of=to_utc(as_of),
                analysis_type=analysis_type,
                target_type=target_type,
                target_id=target_id,
                target_key=target_key,
                algorithm_version=algorithm_version,
                schema_version=schema_version,
                mode=mode,
                provider=provider,
                model=model,
                prompt_version=prompt_version,
                analysis_language=analysis_language,
                concept_language=concept_language,
                status=status,
                parameters=parameters,
                evidence_fingerprint=evidence_fingerprint,
                requested_scope=requested_scope,
                analyses_count=analyses_count,
                ai_calls_count=ai_calls_count,
                input_tokens=input_tokens,
                output_tokens=output_tokens,
                estimated_cost=estimated_cost,
                cost_currency=cost_currency,
                cost_status=cost_status,
                limitations=limitations,
                created_at=created,
            )
            session.add(run)
            session.flush()
            return int(run.id)

    def get_ai_run(
        self,
        run_id: int | None = None,
        *,
        run_key: str | None = None,
        attempt: int | None = None,
    ) -> dict[str, object] | None:
        if run_id is None and run_key is None:
            raise ValueError("run_id or run_key is required")
        if run_id is not None and run_key is not None:
            raise ValueError("provide only one of run_id or run_key")
        with self.db.session() as session:
            if run_id is not None:
                run = session.get(AIRun, run_id)
                return None if run is None else self._ai_row_dict(run)
            if not isinstance(run_key, str) or not run_key.strip():
                raise ValueError("run_key must be a non-empty string")
            if attempt is not None:
                if isinstance(attempt, bool) or not isinstance(attempt, int) or attempt < 1:
                    raise ValueError("attempt must be a positive integer")
                run = session.scalar(
                    select(AIRun)
                    .where(AIRun.run_key == run_key.strip(), AIRun.attempt == attempt)
                    .limit(1)
                )
            else:
                run = session.scalars(
                    select(AIRun)
                    .where(AIRun.run_key == run_key.strip())
                    .order_by(AIRun.attempt.desc(), AIRun.id.desc())
                    .limit(1)
                ).first()
            return None if run is None else self._ai_row_dict(run)

    def create_ai_analysis(
        self,
        *,
        ai_run_id: int,
        summary: str | None = None,
        confidence: dict | None = None,
        result: dict | None = None,
        provenance: dict | None = None,
        limitations: list[str] | None = None,
        created_at: datetime | None = None,
    ) -> int:
        with self.db.session() as session:
            if session.get(AIRun, ai_run_id) is None:
                raise LookupError(f"AI run {ai_run_id} does not exist")
            analysis = AIAnalysis(
                ai_run_id=ai_run_id,
                summary=summary,
                confidence=confidence,
                result=result,
                provenance=provenance,
                limitations=limitations,
                created_at=to_utc(created_at) if created_at is not None else self._now(),
            )
            session.add(analysis)
            session.flush()
            return int(analysis.id)

    def get_ai_analysis(self, analysis_id: int) -> dict[str, object] | None:
        with self.db.session() as session:
            analysis = session.get(AIAnalysis, analysis_id)
            return None if analysis is None else self._ai_row_dict(analysis)

    def create_ai_concept(
        self,
        *,
        concept_key: str,
        concept_language: str,
        name: str,
        concept_key_version: str = "concept-key-v1",
        target_audience: dict | None = None,
        format_description: str | None = None,
        core_mechanic: str | None = None,
        estimated_duration: dict | None = None,
        production_method: dict | None = None,
        differentiation: str | None = None,
        differentiation_axes: list | None = None,
        elements_from_observed_patterns: list | None = None,
        hypothesis_elements: list | None = None,
        supporting_evidence: list | None = None,
        risks: list | None = None,
        content_dependencies: list | None = None,
        priority_analysis_id: int | None = None,
        priority_score: float | None = None,
        priority_confidence: float | None = None,
        priority_qualitative_confidence: str | None = None,
        priority_components: dict | None = None,
        priority_weights: dict | None = None,
        priority_category: str | None = None,
        priority_history: list | None = None,
        similarity_warning: dict | None = None,
        similarity_warning_history: list | None = None,
        manual_review_status: str = "unreviewed",
        manual_review_notes: str | None = None,
        differentiation_review: dict | None = None,
        reviewed_at: datetime | None = None,
        created_at: datetime | None = None,
    ) -> int:
        concept_key = self._require_ai_text(concept_key, "concept_key", max_length=64)
        concept_language = self._require_ai_text(
            concept_language, "concept_language", max_length=16
        )
        name = self._require_ai_text(name, "name")
        concept_key_version = self._require_ai_text(
            concept_key_version, "concept_key_version", max_length=16
        )
        if manual_review_status not in {
            "unreviewed",
            "needs_review",
            "approved",
            "rejected",
        }:
            raise ValueError("Unsupported manual_review_status")
        now = self._now()
        created = to_utc(created_at) if created_at is not None else now
        with self.db.session() as session:
            if (
                priority_analysis_id is not None
                and session.get(AIAnalysis, priority_analysis_id) is None
            ):
                raise LookupError(f"AI analysis {priority_analysis_id} does not exist")
            concept = AIConcept(
                concept_key=concept_key,
                concept_key_version=concept_key_version,
                concept_language=concept_language,
                name=name,
                target_audience=target_audience,
                format_description=format_description,
                core_mechanic=core_mechanic,
                estimated_duration=estimated_duration,
                production_method=production_method,
                differentiation=differentiation,
                differentiation_axes=differentiation_axes,
                elements_from_observed_patterns=elements_from_observed_patterns,
                hypothesis_elements=hypothesis_elements,
                supporting_evidence=supporting_evidence,
                risks=risks,
                content_dependencies=content_dependencies,
                priority_analysis_id=priority_analysis_id,
                priority_score=priority_score,
                priority_confidence=priority_confidence,
                priority_qualitative_confidence=priority_qualitative_confidence,
                priority_components=priority_components,
                priority_weights=priority_weights,
                priority_category=priority_category,
                priority_history=priority_history,
                similarity_warning=similarity_warning,
                similarity_warning_history=similarity_warning_history,
                manual_review_status=manual_review_status,
                manual_review_notes=manual_review_notes,
                differentiation_review=differentiation_review,
                reviewed_at=to_utc(reviewed_at) if reviewed_at is not None else None,
                created_at=created,
                updated_at=created,
            )
            session.add(concept)
            session.flush()
            return int(concept.id)

    def get_ai_concept(
        self,
        concept_id: int | None = None,
        *,
        concept_key: str | None = None,
    ) -> dict[str, object] | None:
        if concept_id is None and concept_key is None:
            raise ValueError("concept_id or concept_key is required")
        if concept_id is not None and concept_key is not None:
            raise ValueError("provide only one of concept_id or concept_key")
        with self.db.session() as session:
            if concept_id is not None:
                concept = session.get(AIConcept, concept_id)
            else:
                if not isinstance(concept_key, str) or not concept_key.strip():
                    raise ValueError("concept_key must be a non-empty string")
                concept = session.scalar(
                    select(AIConcept).where(
                        AIConcept.concept_key == concept_key.strip()
                    )
                )
            return None if concept is None else self._ai_row_dict(concept)

    def link_analysis_concept(
        self,
        *,
        analysis_id: int,
        concept_id: int,
        role: str = "generated",
        analysis_snapshot: dict | None = None,
        linked_at: datetime | None = None,
    ) -> bool:
        if role not in {"generated", "referenced"}:
            raise ValueError("role must be generated or referenced")
        with self.db.session() as session:
            if session.get(AIAnalysis, analysis_id) is None:
                raise LookupError(f"AI analysis {analysis_id} does not exist")
            if session.get(AIConcept, concept_id) is None:
                raise LookupError(f"AI concept {concept_id} does not exist")
            existing = session.get(AIAnalysisConcept, (concept_id, analysis_id))
            if existing is not None:
                return False
            link = AIAnalysisConcept(
                concept_id=concept_id,
                analysis_id=analysis_id,
                role=role,
                analysis_snapshot=analysis_snapshot,
                linked_at=to_utc(linked_at) if linked_at is not None else self._now(),
            )
            session.add(link)
            session.flush()
            return True

    def list_analysis_concepts(self, analysis_id: int) -> list[dict[str, object]]:
        with self.db.session() as session:
            links = session.scalars(
                select(AIAnalysisConcept)
                .where(AIAnalysisConcept.analysis_id == analysis_id)
                .order_by(AIAnalysisConcept.concept_id.asc())
            ).all()
            return [self._ai_row_dict(link) for link in links]

    def create_ai_llm_call(
        self,
        *,
        budget_day: str,
        provider: str,
        model: str,
        request_hash: str,
        reserved_at: datetime,
        expires_at: datetime,
        reserved_requests: int = 1,
        reserved_input_tokens: int = 0,
        reserved_output_tokens: int = 0,
        reserved_cost: Decimal | None = None,
        ai_run_id: int | None = None,
        ai_analysis_id: int | None = None,
        prompt_version: str | None = None,
        task: str | None = None,
        response_hash: str | None = None,
        status: str = "reserved",
        finished_at: datetime | None = None,
        actual_requests: int | None = None,
        actual_input_tokens: int | None = None,
        actual_output_tokens: int | None = None,
        actual_cost: Decimal | None = None,
        usage_estimated: bool = False,
        input_bound_mode: str = "byte_upper_bound",
        strict_token_bound: bool = False,
        outcome_unknown: bool = False,
        outcome_was_unknown: bool = False,
        reconciliation_pending: bool = False,
        late_response_received: bool = False,
        reconciled_at: datetime | None = None,
        unknown_reason: str | None = None,
        terminal_reason: str | None = None,
        reservation_overrun: bool = False,
        overrun_input_tokens: int = 0,
        overrun_output_tokens: int = 0,
        overrun_cost: Decimal | None = None,
        budget_limit_exceeded: bool = False,
        duplicate_late_response_count: int = 0,
        reported_usage: dict | None = None,
        http_status: int | None = None,
        finish_reason: str | None = None,
        duration_ms: int | None = None,
        error_sanitized: str | None = None,
        metadata: dict | None = None,
        created_at: datetime | None = None,
    ) -> int:
        budget_day = self._require_ai_text(budget_day, "budget_day", max_length=10)
        provider = self._require_ai_text(provider, "provider", max_length=32)
        model = self._require_ai_text(model, "model", max_length=128)
        request_hash = self._require_ai_text(request_hash, "request_hash", max_length=64)
        now = self._now()
        payload = {
            "ai_run_id": ai_run_id,
            "ai_analysis_id": ai_analysis_id,
            "budget_day": budget_day,
            "provider": provider,
            "model": model,
            "prompt_version": prompt_version,
            "task": task,
            "request_hash": request_hash,
            "response_hash": response_hash,
            "status": status,
            "reserved_at": reserved_at,
            "expires_at": expires_at,
            "finished_at": finished_at,
            "reserved_requests": reserved_requests,
            "reserved_input_tokens": reserved_input_tokens,
            "reserved_output_tokens": reserved_output_tokens,
            "reserved_cost": reserved_cost,
            "actual_requests": actual_requests,
            "actual_input_tokens": actual_input_tokens,
            "actual_output_tokens": actual_output_tokens,
            "actual_cost": actual_cost,
            "usage_estimated": usage_estimated,
            "input_bound_mode": input_bound_mode,
            "strict_token_bound": strict_token_bound,
            "outcome_unknown": outcome_unknown,
            "outcome_was_unknown": outcome_was_unknown,
            "reconciliation_pending": reconciliation_pending,
            "late_response_received": late_response_received,
            "reconciled_at": reconciled_at,
            "unknown_reason": unknown_reason,
            "terminal_reason": terminal_reason,
            "reservation_overrun": reservation_overrun,
            "overrun_input_tokens": overrun_input_tokens,
            "overrun_output_tokens": overrun_output_tokens,
            "overrun_cost": overrun_cost,
            "budget_limit_exceeded": budget_limit_exceeded,
            "duplicate_late_response_count": duplicate_late_response_count,
            "reported_usage": reported_usage,
            "http_status": http_status,
            "finish_reason": finish_reason,
            "duration_ms": duration_ms,
            "error_sanitized": error_sanitized,
            "metadata": metadata if metadata is not None else {},
            "created_at": created_at if created_at is not None else now,
        }
        from discovery.ai.contracts import BudgetReservation

        reservation = BudgetReservation.model_validate(payload)
        with self.db.session() as session:
            if ai_run_id is not None and session.get(AIRun, ai_run_id) is None:
                raise LookupError(f"AI run {ai_run_id} does not exist")
            if ai_analysis_id is not None and session.get(AIAnalysis, ai_analysis_id) is None:
                raise LookupError(f"AI analysis {ai_analysis_id} does not exist")
            call = AILLMCall()
            self._apply_budget_reservation(call, reservation)
            session.add(call)
            session.flush()
            return int(call.id)

    @staticmethod
    def _apply_budget_reservation(call: AILLMCall, reservation: object) -> None:
        data = reservation.model_dump()  # type: ignore[attr-defined]
        for field_name, value in data.items():
            if field_name in {"id", "created_at"}:
                continue
            attribute = "metadata_json" if field_name == "metadata" else field_name
            setattr(call, attribute, value)
        call.created_at = reservation.created_at  # type: ignore[attr-defined]

    def update_ai_llm_call(self, call_id: int, **changes: object) -> dict[str, object]:
        from discovery.ai.contracts import BudgetReservation

        immutable = {"id", "created_at", "budget_day", "request_hash"}
        unknown = set(changes) - set(BudgetReservation.model_fields)
        if unknown:
            raise ValueError(
                "Unknown AI call fields: " + ", ".join(sorted(unknown))
            )
        forbidden = immutable.intersection(changes)
        if forbidden:
            raise ValueError(
                "Immutable AI call fields: " + ", ".join(sorted(forbidden))
            )
        with self.db.session() as session:
            call = session.get(AILLMCall, call_id)
            if call is None:
                raise LookupError(f"AI LLM call {call_id} does not exist")
            merged = self._ai_row_dict(call)
            if merged.get("metadata") is None:
                merged["metadata"] = {}
            merged.update(changes)
            if "metadata" in changes and changes["metadata"] is None:
                merged["metadata"] = {}
            reservation = BudgetReservation.model_validate(merged)
            self._apply_budget_reservation(call, reservation)
            session.flush()
            return self._ai_row_dict(call)

    def get_ai_llm_call(self, call_id: int) -> dict[str, object] | None:
        with self.db.session() as session:
            call = session.get(AILLMCall, call_id)
            return None if call is None else self._ai_row_dict(call)

    def list_ai_llm_calls(
        self,
        *,
        ai_run_id: int | None = None,
        budget_day: str | None = None,
        status: str | None = None,
        limit: int = 100,
    ) -> list[dict[str, object]]:
        _require_positive_limit(limit)
        with self.db.session() as session:
            statement = select(AILLMCall).order_by(AILLMCall.id.asc()).limit(limit)
            if ai_run_id is not None:
                statement = statement.where(AILLMCall.ai_run_id == ai_run_id)
            if budget_day is not None:
                statement = statement.where(AILLMCall.budget_day == budget_day)
            if status is not None:
                statement = statement.where(AILLMCall.status == status)
            return [self._ai_row_dict(call) for call in session.scalars(statement).all()]

    def list_ai_runs(self, *, limit: int = 50) -> list[dict[str, object]]:
        _require_positive_limit(limit)
        with self.db.session() as session:
            runs = session.scalars(
                select(AIRun).order_by(AIRun.id.desc()).limit(limit)
            ).all()
            return [self._ai_row_dict(run) for run in runs]

    def list_ai_analyses(self, *, limit: int = 50) -> list[dict[str, object]]:
        _require_positive_limit(limit)
        with self.db.session() as session:
            analyses = session.scalars(
                select(AIAnalysis).order_by(AIAnalysis.id.desc()).limit(limit)
            ).all()
            return [self._ai_row_dict(analysis) for analysis in analyses]

    def get_ai_analysis_by_run(self, ai_run_id: int) -> dict[str, object] | None:
        with self.db.session() as session:
            analysis = session.scalar(
                select(AIAnalysis)
                .where(AIAnalysis.ai_run_id == ai_run_id)
                .limit(1)
            )
            return None if analysis is None else self._ai_row_dict(analysis)

    def update_ai_run(self, run_id: int, **changes: object) -> dict[str, object]:
        allowed = {
            "status",
            "mode",
            "provider",
            "model",
            "prompt_version",
            "parameters",
            "requested_scope",
            "analyses_count",
            "ai_calls_count",
            "input_tokens",
            "output_tokens",
            "estimated_cost",
            "cost_currency",
            "cost_status",
            "limitations",
            "concept_language",
            "batch_id",
        }
        unknown = set(changes) - allowed
        if unknown:
            raise ValueError(
                "Unknown/immutable AI run fields: " + ", ".join(sorted(unknown))
            )
        if "estimated_cost" in changes:
            changes["estimated_cost"] = _require_ai_money(
                changes["estimated_cost"], "estimated_cost"
            )
        for name in ("analyses_count", "ai_calls_count", "input_tokens", "output_tokens"):
            if name in changes:
                _require_non_negative_int(changes[name], name)  # type: ignore[arg-type]
        with self.db.session() as session:
            run = session.get(AIRun, run_id)
            if run is None:
                raise LookupError(f"AI run {run_id} does not exist")
            for name, value in changes.items():
                setattr(run, name, value)
            session.flush()
            return self._ai_row_dict(run)

    def list_ai_concepts(
        self,
        *,
        limit: int = 100,
        manual_review_status: str | None = None,
    ) -> list[dict[str, object]]:
        _require_positive_limit(limit)
        with self.db.session() as session:
            statement = select(AIConcept).order_by(AIConcept.id.desc()).limit(limit)
            if manual_review_status is not None:
                statement = statement.where(
                    AIConcept.manual_review_status == manual_review_status
                )
            return [
                self._ai_row_dict(concept)
                for concept in session.scalars(statement).all()
            ]

    def update_ai_concept(self, concept_id: int, **changes: object) -> dict[str, object]:
        allowed = {
            "name",
            "target_audience",
            "format_description",
            "core_mechanic",
            "estimated_duration",
            "production_method",
            "differentiation",
            "differentiation_axes",
            "elements_from_observed_patterns",
            "hypothesis_elements",
            "supporting_evidence",
            "risks",
            "content_dependencies",
            "priority_analysis_id",
            "priority_score",
            "priority_confidence",
            "priority_qualitative_confidence",
            "priority_components",
            "priority_weights",
            "priority_category",
            "priority_history",
            "similarity_warning",
            "similarity_warning_history",
            "manual_review_status",
            "manual_review_notes",
            "differentiation_review",
            "reviewed_at",
        }
        unknown = set(changes) - allowed
        if unknown:
            raise ValueError(
                "Unknown/immutable AI concept fields: " + ", ".join(sorted(unknown))
            )
        if "manual_review_status" in changes and changes["manual_review_status"] not in {
            "unreviewed",
            "needs_review",
            "approved",
            "rejected",
        }:
            raise ValueError("Unsupported manual_review_status")
        with self.db.session() as session:
            concept = session.get(AIConcept, concept_id)
            if concept is None:
                raise LookupError(f"AI concept {concept_id} does not exist")
            if changes.get("priority_analysis_id") is not None:
                analysis_id = changes["priority_analysis_id"]
                if not isinstance(analysis_id, int) or session.get(AIAnalysis, analysis_id) is None:
                    raise LookupError(f"AI analysis {analysis_id} does not exist")
            if "reviewed_at" in changes and changes["reviewed_at"] is not None:
                changes["reviewed_at"] = to_utc(changes["reviewed_at"])  # type: ignore[arg-type]
            for name, value in changes.items():
                setattr(concept, name, value)
            concept.updated_at = self._now()
            session.flush()
            return self._ai_row_dict(concept)


METADATA_FIELDS = (
    "format",
    "format_is_estimate",
    "default_language",
    "default_audio_language",
    "category_id",
    "duration_seconds",
    "title",
    "tags",
    "description",
    "topic_categories",
    "channel_id",
)
CHANNEL_METADATA_FIELDS = ("title", "published_at", "country")


def _metadata_values(source) -> dict[str, object]:
    return {field_name: getattr(source, field_name) for field_name in METADATA_FIELDS}


def _channel_metadata_values(source) -> dict[str, object]:
    return {
        field_name: getattr(source, field_name)
        for field_name in CHANNEL_METADATA_FIELDS
    }


def _same_channel_stats(snapshot: ChannelSnapshot, stats: ChannelStats) -> bool:
    return (
        snapshot.subscriber_count == stats.subscriber_count
        and snapshot.total_views == stats.total_views
        and snapshot.video_count == stats.video_count
    )


def _same_video_stats(snapshot: VideoSnapshot, stats: VideoStats) -> bool:
    return (
        snapshot.view_count == stats.view_count
        and snapshot.like_count == stats.like_count
        and snapshot.comment_count == stats.comment_count
    )

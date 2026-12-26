from __future__ import annotations

from collections.abc import Callable, Iterable, Mapping, Sequence
from datetime import datetime, timedelta

from sqlalchemy import delete, func, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from discovery.database.models import (
    Channel,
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
            self._ensure_channel_exists(session, video, now)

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

            if video.stats is None or not video.stats.has_measurements:
                return False
            return self._record_video_snapshot(
                session,
                video_id=video.video_id,
                stats=video.stats,
                run_id=run_id,
                captured_at=now,
            )

    @staticmethod
    def _ensure_channel_exists(
        session: Session, video: VideoData, now: datetime
    ) -> None:
        if video.channel_id is None:
            return
        if session.get(Channel, video.channel_id) is not None:
            return
        session.add(
            Channel(
                channel_id=video.channel_id,
                title=video.channel_title,
                created_at=now,
                updated_at=now,
            )
        )
        session.flush()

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
            entity.topic_categories = list(video.topic_categories)
        # "unknown" means duration was unavailable; it must not erase a known
        # heuristic classification from an earlier successful refresh.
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

        When ``as_of`` is supplied, only snapshots captured at or before that
        moment are considered, so historical reports cannot see future data.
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

        statement = (
            select(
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
            )
            .select_from(Video)
            .outerjoin(video_latest, video_latest.c.video_id == Video.video_id)
            .outerjoin(Channel, Channel.channel_id == Video.channel_id)
            .outerjoin(channel_latest, channel_latest.c.channel_id == Video.channel_id)
        )
        with self.db.session() as session:
            rows = session.execute(statement).mappings().all()
            return [dict(row) for row in rows]


METADATA_FIELDS = (
    "format",
    "format_is_estimate",
    "default_language",
    "default_audio_language",
    "category_id",
    "duration_seconds",
    "title",
    "tags",
    "channel_id",
)


def _metadata_values(source) -> dict[str, object]:
    return {field_name: getattr(source, field_name) for field_name in METADATA_FIELDS}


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

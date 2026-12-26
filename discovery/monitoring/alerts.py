from __future__ import annotations

from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any

from discovery.monitoring.config import MonitoringSettings
from discovery.timeutils import parse_utc, to_utc

ALERT_VIRAL = "viral_video"
ALERT_TREND = "emerging_trend"
ALERT_OPPORTUNITY = "opportunity"
ALERT_TYPES = (ALERT_VIRAL, ALERT_TREND, ALERT_OPPORTUNITY)

_SIGNAL_LABELS: dict[str, str] = {
    "positive_trend_momentum": "растущий momentum тренда",
    "weak_or_negative_momentum": "слабый или отрицательный momentum",
    "growing_publication_output": "растёт частота публикаций",
    "publication_activity_declining": "публикационная активность снижается",
    "growing_views_per_day": "растут просмотры в день",
    "views_per_day_declining": "просмотры в день снижаются",
    "broad_acceleration": "широкое ускорение роста",
    "deceleration_broad": "широкое замедление роста",
    "comparatively_open_competition": "сравнительно открытая конкуренция",
    "high_competition_pressure": "высокое конкурентное давление",
    "views_not_overly_concentrated": "просмотры распределены без чрезмерной концентрации",
    "high_view_concentration_in_top3_channels": "высокая концентрация просмотров в топ-3 каналах",
    "high_channel_view_hhi": "высокая концентрация просмотров по каналам (HHI)",
    "several_independent_authors": "несколько независимых авторов",
    "increasing_publication_frequency": "растёт частота публикаций в нише",
    "small_channels_present": "присутствуют небольшие каналы",
    "successful_new_or_small_channels": "есть успешные новые или небольшие каналы",
    "limited_newcomer_success": "ограниченный успех новичков",
    "repeatable_successful_newcomers": "повторяемый успех новых авторов",
    "accessible_observable_format": "доступный наблюдаемый формат",
    "low_entry_accessibility": "низкая доступность входа",
    "successful_small_authors_present": "есть успешные небольшие авторы",
    "production_complexity_unknown": "сложность производства не определена по метаданным",
    "growth_sustained_across_windows": "рост устойчив в нескольких окнах",
    "weak_market_stability": "слабая устойчивость рынка",
    "fade_risk_signals": "есть признаки затухания",
    "limited_historical_window_activity": "ограниченная активность в историческом окне",
    "sufficient_evidence_confidence": "достаточная достоверность доказательств",
    "low_or_moderate_evidence_confidence": "низкая или умеренная достоверность доказательств",
    "insufficient_evidence_confidence": "недостаточная достоверность доказательств",
    "opportunity_score_capped_by_evidence_confidence": "оценка ограничена достоверностью",
    "opportunity_score_capped_by_component_coverage": "оценка ограничена неполным покрытием компонентов",
    "high_potential_not_confirmed_due_to_low_confidence": "высокий Potential не подтверждён достоверностью",
    "insufficient_data_for_reliable_score": "недостаточно данных для надёжной оценки",
    "low_overall_opportunity_score": "низкая итоговая оценка возможности",
}

_TOPIC_LABEL_OVERRIDES = {
    "channel_snapshots_missing_small_channel_count_not_substituted": "нет channel snapshots для оценки небольших каналов",
    "view_concentration_unavailable_no_period_view_history": "недостаточно истории просмотров за период",
    "period_views_missing_for_some_videos": "нет period views для части видео",
}


@dataclass(frozen=True, slots=True)
class AlertCandidate:
    alert_type: str
    alert_key: str
    entity_id: str
    title: str
    message: str
    metrics: dict[str, Any]
    priority: float = 0.0


def _as_float(value: object) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return float(value)


def _as_int(value: object) -> int | None:
    if isinstance(value, bool) or not isinstance(value, int):
        return None
    return int(value)


def _as_bool(value: object) -> bool | None:
    return value if isinstance(value, bool) else None


def _json_safe(value: object) -> object:
    if value is None or isinstance(value, (str, int, float, bool)):
        return value
    if isinstance(value, datetime):
        return to_utc(value).isoformat()
    if isinstance(value, Mapping):
        return {str(key): _json_safe(item) for key, item in value.items()}
    if isinstance(value, (list, tuple, set, frozenset)):
        return [_json_safe(item) for item in value]
    return str(value)


def _fmt_number(value: object, *, digits: int = 2) -> str:
    number = _as_float(value)
    if number is None:
        return "н/д"
    if digits == 0:
        return f"{int(round(number)):,}".replace(",", " ")
    return f"{number:,.{digits}f}".replace(",", " ")


def _fmt_int(value: object) -> str:
    number = _as_int(value)
    if number is None:
        return "н/д"
    return f"{number:,}".replace(",", " ")


def _fmt_ratio_pct(value: object, *, signed: bool = True) -> str:
    number = _as_float(value)
    if number is None:
        return "н/д"
    return f"{number * 100.0:+.1f}%" if signed else f"{number * 100.0:.1f}%"


def _fmt_date(value: object) -> str:
    parsed = parse_utc(value) if isinstance(value, (datetime, str)) else None
    return parsed.strftime("%Y-%m-%d") if parsed is not None else "н/д"


def _fmt_datetime(value: object) -> str:
    parsed = parse_utc(value) if isinstance(value, (datetime, str)) else None
    return parsed.strftime("%Y-%m-%d %H:%M UTC") if parsed is not None else "н/д"


def _fmt_flag(value: object) -> str:
    if value is True:
        return "да"
    if value is False:
        return "нет"
    return "н/д"


def _signal_label(code: object) -> str:
    text = str(code or "")
    if text in _SIGNAL_LABELS:
        return _SIGNAL_LABELS[text]
    if text in _TOPIC_LABEL_OVERRIDES:
        return _TOPIC_LABEL_OVERRIDES[text]
    if text.startswith("newcomer_success_unavailable:"):
        return "успех новичков недоступен: " + text.split(":", 1)[1]
    if text.startswith("missing_component:"):
        parts = text.split(":")
        component = parts[1] if len(parts) > 1 else "unknown"
        reason = parts[2] if len(parts) > 2 else "n/a"
        return f"компонент {component} недоступен ({reason})"
    return text or "н/д"


def _fmt_signal_lines(signals: object) -> list[str]:
    if not isinstance(signals, (list, tuple)):
        return ["—"]
    if not signals:
        return ["—"]
    return [f"• {_signal_label(item)}" for item in signals]


def _video_url(video_id: str, explicit: object = None) -> str:
    if isinstance(explicit, str) and explicit.startswith(("http://", "https://")):
        return explicit
    return f"https://www.youtube.com/watch?v={video_id}"


def truncate_message(text: str, max_chars: int) -> str:
    limit = max(1, int(max_chars))
    if len(text) <= limit:
        return text
    return text[: limit - 1] + "…"


class AlertEngine:
    """Builds high-signal Telegram alerts from existing Stage 3/4/5 rows.

    No formulas are recalculated here: the engine only applies configurable
    gates and renders evidence already produced by Analytics/Trends/Opportunities.
    """

    def __init__(self, config: MonitoringSettings) -> None:
        self.config = config

    # ------------------------------------------------------------- rendering

    def _viral_message(self, row: Mapping[str, object], subscribers: int | None) -> str:
        video_id = str(row["video_id"])
        title = str(row.get("title") or f"Видео {video_id}")
        channel_title = str(row.get("channel_title") or row.get("channel_id") or "н/д")
        fmt = str(row.get("format") or "unknown")
        if row.get("format_is_estimate") is True and fmt != "unknown":
            fmt = f"{fmt} (оценка)"
        url = _video_url(video_id, row.get("video_url"))
        views = row.get("latest_views")
        velocity = row.get("velocity_per_hour")
        acceleration = row.get("acceleration_per_hour2")
        direction = str(row.get("acceleration_direction") or "unknown")
        outlier_score = row.get("outlier_score")
        confidence = row.get("data_confidence")
        subscriber_text = _fmt_int(subscribers) if subscribers is not None else "н/д (нет данных)"
        outlier_text = _fmt_number(outlier_score)
        if row.get("outlier") is True:
            outlier_text += " (выше порога относительно канала)"
        elif outlier_score is None:
            outlier_text += " (baseline недоступен)"
        accel_text = (
            f"{_fmt_number(acceleration)} просмотров/ч² ({direction})"
            if acceleration is not None
            else f"н/д ({direction})"
        )
        lines = [
            "🔥 VIRAL VIDEO ALERT",
            f"Название: {title}",
            f"Канал: {channel_title}",
            f"Ссылка: {url}",
            f"Просмотры: {_fmt_int(views if isinstance(views, int) and not isinstance(views, bool) else None)}",
            f"Подписчики канала: {subscriber_text}",
            f"Формат: {fmt}",
            f"Дата публикации: {_fmt_date(row.get('published_at'))}",
            f"Velocity: {_fmt_number(velocity)} просмотров/ч",
            f"Acceleration: {accel_text}",
            f"Outlier Score: {outlier_text}",
            f"Data Confidence: {_fmt_number(confidence, digits=2)}",
            (
                "Сигналы Stage 3: rapid_growth="
                f"{_fmt_flag(row.get('rapid_growth'))}, accelerating="
                f"{_fmt_flag(row.get('accelerating'))}, outlier="
                f"{_fmt_flag(row.get('outlier'))}"
            ),
            "Это подтверждённый сигнал быстрого роста по метрикам Stage 3, а не прогноз виральности.",
        ]
        return truncate_message("\n".join(lines), self.config.monitor_message_max_chars)

    def _examples(
        self,
        row: Mapping[str, object],
        *,
        trend_detail_lookup: Callable[[int], Mapping[str, object] | None] | None,
    ) -> list[dict[str, object]]:
        detail = None
        trend_id = row.get("id", row.get("trend_id"))
        if trend_detail_lookup is not None and isinstance(trend_id, int):
            try:
                detail = trend_detail_lookup(trend_id)
            except Exception:
                detail = None
        examples: list[dict[str, object]] = []
        seen: set[str] = set()
        if isinstance(detail, Mapping):
            for member in detail.get("videos") or []:
                if not isinstance(member, Mapping):
                    continue
                video_id = member.get("video_id")
                if not isinstance(video_id, str) or not video_id or video_id in seen:
                    continue
                seen.add(video_id)
                examples.append(
                    {
                        "video_id": video_id,
                        "title": member.get("title") or video_id,
                        "url": _video_url(video_id),
                        "channel_id": member.get("channel_id"),
                        "latest_views": member.get("latest_views"),
                        "velocity_per_hour": member.get("velocity_per_hour"),
                    }
                )
                if len(examples) >= self.config.alert_examples_limit:
                    break
        if not examples:
            for video_id in row.get("video_ids") or []:
                if not isinstance(video_id, str) or not video_id or video_id in seen:
                    continue
                seen.add(video_id)
                examples.append(
                    {
                        "video_id": video_id,
                        "title": video_id,
                        "url": _video_url(video_id),
                        "channel_id": None,
                        "latest_views": None,
                        "velocity_per_hour": None,
                    }
                )
                if len(examples) >= self.config.alert_examples_limit:
                    break
        return examples

    @staticmethod
    def _example_lines(examples: Iterable[Mapping[str, object]]) -> list[str]:
        lines: list[str] = []
        for index, item in enumerate(examples, start=1):
            title = str(item.get("title") or item.get("video_id") or "видео")
            lines.append(f"{index}. {title} — {item.get('url')}")
        return lines or ["—"]

    def _trend_message(self, row: Mapping[str, object], examples: list[dict[str, object]]) -> str:
        label = str(row.get("label") or row.get("trend_key") or "тренд")
        status = str(row.get("status") or "insufficient_data")
        confidence = _as_float(row.get("data_confidence_score"))
        confidence_text = (
            f"{confidence / 100.0:.2f} ({confidence:.2f}/100)"
            if confidence is not None
            else "н/д"
        )
        channels = row.get("total_channels")
        if not isinstance(channels, int) or isinstance(channels, bool):
            channels_list = row.get("channels")
            channels = len(channels_list) if isinstance(channels_list, list) else None
        videos_total = row.get("total_videos")
        videos_current = row.get("videos_count")
        publication_growth = row.get("publication_growth")
        publication_growth_text = (
            f"{_fmt_int(publication_growth)} ({_fmt_ratio_pct(row.get('publication_growth_ratio'))})"
            if publication_growth is not None
            else "н/д"
        )
        lines = [
            "📈 EMERGING TREND ALERT",
            f"Тренд: {label}",
            f"Статус: {status}",
            f"Видео: всего {_fmt_int(videos_total)}, в текущем окне {_fmt_int(videos_current)}",
            f"Независимых каналов: {_fmt_int(channels)}",
            f"Динамика публикаций: {publication_growth_text}",
            f"Publication rate: {_fmt_number(row.get('publication_rate_per_day'))}/день "
            f"(изменение {_fmt_ratio_pct(row.get('publication_rate_change_ratio'))})",
            f"Медиана просмотров/день: {_fmt_number(row.get('median_views_per_day'))} "
            f"(изменение {_fmt_ratio_pct(row.get('median_views_per_day_change_ratio'))})",
            f"Медиана velocity: {_fmt_number(row.get('median_velocity_per_hour'))}/ч "
            f"(изменение {_fmt_ratio_pct(row.get('median_velocity_change_ratio'))})",
            f"Trend Score: {_fmt_number(row.get('trend_score'))}/100",
            f"Confidence: {confidence_text}",
            (
                f"High velocity/outlier: {_fmt_int(row.get('high_velocity_count'))} / "
                f"{_fmt_int(row.get('outlier_count'))} видео"
            ),
            "Примеры видео:",
            *self._example_lines(examples),
            "Trend Score — эвристический сигнал по метаданным и статистике, не прогноз виральности.",
        ]
        return truncate_message("\n".join(lines), self.config.monitor_message_max_chars)

    def _opportunity_message(
        self, row: Mapping[str, object], examples: list[dict[str, object]]
    ) -> str:
        label = str(row.get("label") or row.get("trend_key") or "возможность")
        explanation = row.get("explanation")
        explanation = explanation if isinstance(explanation, Mapping) else {}
        evidence_confidence = _as_float(row.get("evidence_confidence"))
        lines = [
            "💡 OPPORTUNITY ALERT",
            f"Тренд: {label}",
            f"Категория: {row.get('category') or 'н/д'}",
            f"Opportunity Score: {_fmt_number(row.get('opportunity_score'))}/100",
            f"Potential Score: {_fmt_number(row.get('potential_score'))}/100",
            (
                f"Evidence Confidence: {_fmt_number(row.get('evidence_confidence'))}/100"
                f" ({evidence_confidence / 100.0:.2f})"
                if evidence_confidence is not None
                else "Evidence Confidence: н/д"
            ),
            "Положительные сигналы:",
            *_fmt_signal_lines(explanation.get("positive_signals")),
            "Негативные сигналы:",
            *_fmt_signal_lines(explanation.get("negative_signals")),
            "Недоступные показатели:",
            *_fmt_signal_lines(explanation.get("unavailable_signals")),
            "Примеры видео:",
            *self._example_lines(examples),
            "Opportunity Score — оценка привлекательности ниши по доказательствам, не гарантия успеха или дохода.",
        ]
        return truncate_message("\n".join(lines), self.config.monitor_message_max_chars)

    # -------------------------------------------------------------- evaluate

    def evaluate(
        self,
        *,
        analytics_rows: Iterable[Mapping[str, object]],
        trend_rows: Iterable[Mapping[str, object]],
        opportunity_rows: Iterable[Mapping[str, object]],
        channel_subscriber_lookup: Callable[
            [Iterable[str]], Mapping[str, int | None]
        ]
        | None = None,
        trend_detail_lookup: Callable[[int], Mapping[str, object] | None]
        | None = None,
    ) -> list[AlertCandidate]:
        candidates: list[AlertCandidate] = []
        candidates.extend(
            self._evaluate_viral(
                analytics_rows, channel_subscriber_lookup=channel_subscriber_lookup
            )
        )
        candidates.extend(
            self._evaluate_trends(
                trend_rows, trend_detail_lookup=trend_detail_lookup
            )
        )
        candidates.extend(
            self._evaluate_opportunities(
                opportunity_rows, trend_detail_lookup=trend_detail_lookup
            )
        )
        return candidates

    def _evaluate_viral(
        self,
        analytics_rows: Iterable[Mapping[str, object]],
        *,
        channel_subscriber_lookup: Callable[
            [Iterable[str]], Mapping[str, int | None]
        ]
        | None,
    ) -> list[AlertCandidate]:
        if not self.config.alert_viral_enabled:
            return []
        qualifying: list[Mapping[str, object]] = []
        for row in analytics_rows:
            video_id = row.get("video_id")
            if not isinstance(video_id, str) or not video_id:
                continue
            if row.get("rapid_growth") is not True:
                continue
            if row.get("insufficient_data") is True:
                continue
            confidence = _as_float(row.get("data_confidence"))
            velocity = _as_float(row.get("velocity_per_hour"))
            if confidence is None or confidence < self.config.alert_viral_min_confidence:
                continue
            if velocity is None or velocity < self.config.alert_viral_min_velocity_per_hour:
                continue
            qualifying.append(row)
        if not qualifying:
            return []
        channel_ids = [
            str(row.get("channel_id"))
            for row in qualifying
            if isinstance(row.get("channel_id"), str) and row.get("channel_id")
        ]
        subscribers: Mapping[str, int | None] = {}
        if channel_subscriber_lookup is not None and channel_ids:
            try:
                subscribers = channel_subscriber_lookup(channel_ids)
            except Exception:
                subscribers = {}
        candidates: list[AlertCandidate] = []
        for row in qualifying:
            video_id = str(row["video_id"])
            channel_id = (
                str(row["channel_id"])
                if isinstance(row.get("channel_id"), str)
                else None
            )
            subscriber_count = (
                subscribers.get(channel_id) if channel_id is not None else None
            )
            if isinstance(subscriber_count, bool) or not isinstance(
                subscriber_count, int
            ):
                subscriber_count = None
            title = str(row.get("title") or f"Видео {video_id}")
            url = _video_url(video_id, row.get("video_url"))
            metrics = _json_safe(
                {
                    "video_id": video_id,
                    "channel_id": channel_id,
                    "title": title,
                    "channel_title": row.get("channel_title"),
                    "video_url": url,
                    "views": row.get("latest_views"),
                    "subscribers": subscriber_count,
                    "format": row.get("format") or "unknown",
                    "published_at": row.get("published_at"),
                    "velocity_per_hour": row.get("velocity_per_hour"),
                    "acceleration_per_hour2": row.get("acceleration_per_hour2"),
                    "acceleration_direction": row.get("acceleration_direction"),
                    "outlier_score": row.get("outlier_score"),
                    "data_confidence": row.get("data_confidence"),
                    "rapid_growth": row.get("rapid_growth"),
                    "accelerating": row.get("accelerating"),
                    "outlier": row.get("outlier"),
                    "latest_snapshot_at": row.get("latest_snapshot_at"),
                    "example_links": [url],
                }
            )
            priority = (
                float(row.get("data_confidence") or 0.0) * 100.0
                + min(float(row.get("velocity_per_hour") or 0.0), 1_000_000.0) / 1000.0
            )
            candidates.append(
                AlertCandidate(
                    alert_type=ALERT_VIRAL,
                    alert_key=f"viral_video:{video_id}",
                    entity_id=video_id,
                    title=title,
                    message=self._viral_message(row, subscriber_count),
                    metrics=metrics if isinstance(metrics, dict) else {},
                    priority=priority,
                )
            )
        candidates.sort(key=lambda item: item.priority, reverse=True)
        return candidates

    def _evaluate_trends(
        self,
        trend_rows: Iterable[Mapping[str, object]],
        *,
        trend_detail_lookup: Callable[[int], Mapping[str, object] | None] | None,
    ) -> list[AlertCandidate]:
        if not self.config.alert_trend_enabled:
            return []
        candidates: list[AlertCandidate] = []
        for row in trend_rows:
            trend_key = row.get("trend_key")
            if not isinstance(trend_key, str) or not trend_key:
                continue
            status = str(row.get("status") or "insufficient_data")
            if status not in self.config.alert_trend_statuses:
                continue
            score = _as_float(row.get("trend_score"))
            if score is None or score < self.config.alert_trend_min_score:
                continue
            confidence_raw = _as_float(row.get("data_confidence_score"))
            if confidence_raw is None:
                continue
            confidence = confidence_raw / 100.0
            if confidence < self.config.alert_trend_min_confidence:
                continue
            examples = self._examples(row, trend_detail_lookup=trend_detail_lookup)
            title = str(row.get("label") or trend_key)
            metrics = _json_safe(
                {
                    "trend_id": row.get("id", row.get("trend_id")),
                    "trend_key": trend_key,
                    "label": title,
                    "status": status,
                    "trend_score": score,
                    "data_confidence": confidence,
                    "data_confidence_score": confidence_raw,
                    "videos_count": row.get("videos_count"),
                    "total_videos": row.get("total_videos"),
                    "channels_count": row.get("channels_count"),
                    "total_channels": row.get("total_channels"),
                    "publication_growth": row.get("publication_growth"),
                    "publication_growth_ratio": row.get("publication_growth_ratio"),
                    "publication_rate_per_day": row.get("publication_rate_per_day"),
                    "publication_rate_change_ratio": row.get("publication_rate_change_ratio"),
                    "median_views_per_day": row.get("median_views_per_day"),
                    "median_views_per_day_change_ratio": row.get(
                        "median_views_per_day_change_ratio"
                    ),
                    "median_velocity_per_hour": row.get("median_velocity_per_hour"),
                    "median_velocity_change_ratio": row.get("median_velocity_change_ratio"),
                    "high_velocity_count": row.get("high_velocity_count"),
                    "high_acceleration_count": row.get("high_acceleration_count"),
                    "outlier_count": row.get("outlier_count"),
                    "example_links": [item["url"] for item in examples],
                }
            )
            candidates.append(
                AlertCandidate(
                    alert_type=ALERT_TREND,
                    alert_key=f"emerging_trend:{trend_key}",
                    entity_id=trend_key,
                    title=title,
                    message=self._trend_message(row, examples),
                    metrics=metrics if isinstance(metrics, dict) else {},
                    priority=score,
                )
            )
        candidates.sort(key=lambda item: item.priority, reverse=True)
        return candidates

    def _evaluate_opportunities(
        self,
        opportunity_rows: Iterable[Mapping[str, object]],
        *,
        trend_detail_lookup: Callable[[int], Mapping[str, object] | None] | None,
    ) -> list[AlertCandidate]:
        if not self.config.alert_opportunity_enabled:
            return []
        candidates: list[AlertCandidate] = []
        for row in opportunity_rows:
            category = str(row.get("category") or "insufficient_data")
            if category == "insufficient_data":
                continue
            if category not in self.config.alert_opportunity_categories:
                continue
            score = _as_float(row.get("opportunity_score"))
            if score is None or score < self.config.alert_opportunity_min_score:
                continue
            confidence_raw = _as_float(row.get("evidence_confidence"))
            if confidence_raw is None:
                continue
            confidence = confidence_raw / 100.0
            if confidence < self.config.alert_opportunity_min_confidence:
                continue
            trend_key = str(
                row.get("trend_key")
                or row.get("opportunity_id")
                or row.get("id")
                or ""
            )
            if not trend_key:
                continue
            examples = self._examples(row, trend_detail_lookup=trend_detail_lookup)
            title = str(row.get("label") or trend_key)
            explanation = row.get("explanation")
            explanation = explanation if isinstance(explanation, Mapping) else {}
            metrics = _json_safe(
                {
                    "opportunity_id": row.get("opportunity_id", row.get("id")),
                    "trend_id": row.get("trend_id"),
                    "trend_key": row.get("trend_key"),
                    "label": title,
                    "category": category,
                    "opportunity_score": score,
                    "potential_score": row.get("potential_score"),
                    "evidence_confidence": confidence_raw,
                    "trend_score": row.get("trend_score"),
                    "positive_signals": explanation.get("positive_signals") or [],
                    "negative_signals": explanation.get("negative_signals") or [],
                    "unavailable_signals": explanation.get("unavailable_signals") or [],
                    "example_links": [item["url"] for item in examples],
                }
            )
            candidates.append(
                AlertCandidate(
                    alert_type=ALERT_OPPORTUNITY,
                    alert_key=f"opportunity:{trend_key}",
                    entity_id=trend_key,
                    title=title,
                    message=self._opportunity_message(row, examples),
                    metrics=metrics if isinstance(metrics, dict) else {},
                    priority=score,
                )
            )
        candidates.sort(key=lambda item: item.priority, reverse=True)
        return candidates

    # -------------------------------------------------------------- dedupe

    def is_significant_change(
        self, candidate: AlertCandidate, previous_metrics: object
    ) -> bool:
        previous = previous_metrics if isinstance(previous_metrics, Mapping) else {}
        current = candidate.metrics
        if candidate.alert_type == ALERT_VIRAL:
            previous_views = _as_int(previous.get("views"))
            current_views = _as_int(current.get("views"))
            if previous_views is None or current_views is None:
                return True
            if previous_views <= 0:
                if current_views > previous_views:
                    return True
            elif (
                (current_views - previous_views) / previous_views * 100.0
                >= self.config.alert_repeat_min_views_growth_pct
            ):
                return True
            previous_velocity = _as_float(previous.get("velocity_per_hour"))
            current_velocity = _as_float(current.get("velocity_per_hour"))
            if previous_velocity is None or current_velocity is None:
                return True
            if previous_velocity == 0:
                if current_velocity > 0:
                    return True
            elif (
                abs(current_velocity - previous_velocity)
                / abs(previous_velocity)
                * 100.0
                >= self.config.alert_repeat_min_velocity_change_pct
            ):
                return True
            for flag in ("accelerating", "outlier"):
                if current.get(flag) is True and previous.get(flag) is not True:
                    return True
            return False
        if candidate.alert_type == ALERT_TREND:
            previous_score = _as_float(previous.get("trend_score"))
            current_score = _as_float(current.get("trend_score"))
            if previous_score is None or current_score is None:
                return True
            if (
                abs(current_score - previous_score)
                >= self.config.alert_trend_repeat_score_delta
            ):
                return True
            if str(previous.get("status") or "") != str(current.get("status") or ""):
                return True
            return False
        previous_score = _as_float(previous.get("opportunity_score"))
        current_score = _as_float(current.get("opportunity_score"))
        if previous_score is None or current_score is None:
            return True
        if (
            abs(current_score - previous_score)
            >= self.config.alert_opportunity_repeat_score_delta
        ):
            return True
        previous_potential = _as_float(previous.get("potential_score"))
        current_potential = _as_float(current.get("potential_score"))
        if (
            previous_potential is not None
            and current_potential is not None
            and abs(current_potential - previous_potential)
            >= self.config.alert_opportunity_repeat_score_delta
        ):
            return True
        return str(previous.get("category") or "") != str(current.get("category") or "")

    def should_create_event(
        self,
        candidate: AlertCandidate,
        state: Mapping[str, object] | None,
        *,
        now: datetime,
    ) -> bool:
        if not state:
            return True
        last_sent = parse_utc(state.get("last_sent_at"))
        if last_sent is None:
            return True
        cooldown = timedelta(minutes=self.config.alert_repeat_cooldown_minutes)
        if to_utc(now) < last_sent + cooldown:
            return False
        return self.is_significant_change(candidate, state.get("last_metrics"))


__all__ = [
    "ALERT_OPPORTUNITY",
    "ALERT_TREND",
    "ALERT_TYPES",
    "ALERT_VIRAL",
    "AlertCandidate",
    "AlertEngine",
    "truncate_message",
]

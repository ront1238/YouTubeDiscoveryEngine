from __future__ import annotations

import html
import re
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any

from discovery.monitoring.config import MonitoringSettings
from discovery.monitoring.viral_rating import ViralRating, rate_viral_video
from discovery.timeutils import parse_utc, to_utc

ALERT_VIRAL = "viral_video"
ALERT_TREND = "emerging_trend"
ALERT_OPPORTUNITY = "opportunity"
ALERT_TYPES = (ALERT_VIRAL, ALERT_TREND, ALERT_OPPORTUNITY)

# Calibrated fallback for videos confirmed only by accelerating=True when no
# channel-baseline outlier confirmation exists.
_VIRAL_ACCEL_MIN_LATEST_DELTA = 200
_VIRAL_ACCEL_MIN_TWO_INTERVAL_DELTA = 300
_VIRAL_ACCEL_MIN_24H_RATIO = 0.5
_VIRAL_REPEAT_MIN_VELOCITY_MULTIPLIER = 1.5
_VIRAL_BASELINE_MIN_PEERS = 5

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

_PATTERN_FEATURE_LABELS = {
    "bright_thumbnail": "светлое превью",
    "dark_thumbnail": "тёмное превью",
    "high_contrast_thumbnail": "контрастное превью",
    "high_saturation_thumbnail": "насыщенное превью",
    "low_saturation_thumbnail": "приглушённое превью",
    "warm_thumbnail": "тёплые тона превью",
    "title_has_question": "вопрос в заголовке",
    "title_has_exclamation": "восклицание в заголовке",
    "title_has_digit": "цифра в заголовке",
    "title_has_uppercase_word": "слово капсом в заголовке",
    "title_long": "длинный заголовок",
    "title_short": "короткий заголовок",
    "description_nonempty": "заполненное описание",
    "has_topic_categories": "указаны тематические категории",
    "tags_count": "количество тегов",
    "topic_categories_count": "количество тем",
    "thumbnail_phash": "совпадение превью (dHash)",
    "mean_luma": "яркость превью",
    "std_luma": "контраст превью",
    "mean_saturation": "насыщенность превью",
    "std_saturation": "разброс насыщенности превью",
    "title_char_count": "длина заголовка",
    "title_word_count": "число слов в заголовке",
    "description_char_count": "длина описания",
    "description_word_count": "число слов в описании",
}

_FORMAT_LABELS = {
    "short_candidate": "короткое (Shorts)",
    "long_form": "длинное",
}

_PATTERN_FEATURE_LABELS.update(
    {
        "thumbnail_centered_focus": "центрированная композиция превью",
        "thumbnail_rule_of_thirds_focus": "акцент в зоне третей превью",
        "thumbnail_high_edge_density": "насыщенное деталями превью",
        "thumbnail_high_colorfulness": "высокая цветность превью",
        "thumbnail_person_region": "человекоподобная область на превью (эвристика)",
        "thumbnail_person_centered": "человекоподобная область по центру (эвристика)",
        "thumbnail_warm_palette": "тёплая палитра превью",
        "thumbnail_cool_palette": "холодная палитра превью",
        "thumbnail_balanced_composition": "сбалансированная композиция превью",
        "colorfulness": "цветность превью",
        "edge_density": "плотность контуров превью",
        "center_salience": "акцент в центре превью",
        "skin_tone_share": "человекоподобная область (эвристика)",
        "visual_style_cluster": "визуальный стиль превью",
        "dominant_hue_family": "цветовая семья превью",
        "channel_avatar_style_cluster": "стиль аватарки канала",
        "channel_banner_style_cluster": "стиль шапки канала",
        "channel_avatar_person_region": "аватарка с человекоподобной областью",
        "channel_branding_hue_consistent": "единая цветовая семья аватарки и шапки",
        "title_question_hook": "вопросный заголовок",
        "title_curiosity_gap": "интрига в заголовке",
        "title_conflict": "конфликт в заголовке",
        "title_emotional_trigger": "эмоциональный триггер в заголовке",
        "title_how_to": "формат how-to",
        "title_list_format": "списочный формат",
        "title_personal_address": "обращение к зрителю",
        "title_superlative": "превосходная степень",
        "description_has_timestamps": "таймкоды глав",
        "description_has_links": "ссылки в описании",
        "description_has_hashtags": "хэштеги в описании",
        "description_has_cta": "призыв к действию",
        "transcript_opens_with_question": "вопрос в начале транскрипта",
        "transcript_hook_curiosity": "интрига в начале транскрипта",
        "transcript_has_conflict_markers": "конфликт в транскрипте",
        "transcript_has_emotional_markers": "эмоциональные маркеры",
        "transcript_has_resolution_near_end": "развязка ближе к концу",
        "transcript_uses_first_person": "личное повествование",
        "transcript_uses_direct_address": "обращение к зрителю",
    }
)

_ACCELERATION_LABELS = {
    "accelerating": "ускоряется",
    "decelerating": "замедляется",
    "stable": "стабильно",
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


def _viral_two_interval_delta(row: Mapping[str, object]) -> float | None:
    """Return views gained across the last two adjacent snapshot intervals.

    Fresh AnalyticsEngine rows carry the exact value. Older rows and stored
    video_metrics may only have the latest interval plus acceleration details;
    derive the previous interval from those persisted fields when possible.
    """

    direct = _as_float(row.get("latest_two_intervals_views_delta"))
    if direct is not None:
        return direct
    latest_delta = _as_int(row.get("latest_interval_views_delta"))
    latest_hours = _as_float(row.get("latest_interval_hours"))
    velocity = _as_float(row.get("velocity_per_hour"))
    velocity_change = _as_float(row.get("velocity_change"))
    acceleration_half_span = _as_float(row.get("acceleration_interval_hours"))
    if (
        latest_delta is None
        or latest_hours is None
        or velocity is None
        or velocity_change is None
        or acceleration_half_span is None
    ):
        return None
    previous_hours = 2.0 * acceleration_half_span - latest_hours
    previous_velocity = velocity - velocity_change
    if previous_hours <= 0 or previous_velocity < 0:
        return None
    return latest_delta + previous_velocity * previous_hours


def _viral_baseline_available(row: Mapping[str, object]) -> bool:
    sample_size = _as_int(row.get("baseline_sample_size"))
    return bool(
        (sample_size is not None and sample_size >= _VIRAL_BASELINE_MIN_PEERS)
        or _as_float(row.get("baseline_median_views_per_day")) is not None
        or _as_float(row.get("outlier_score")) is not None
    )


def _viral_passes_acceleration_fallback(row: Mapping[str, object]) -> bool:
    latest_delta = _as_int(row.get("latest_interval_views_delta"))
    two_interval_delta = _viral_two_interval_delta(row)
    velocity = _as_float(row.get("velocity_per_hour"))
    velocity_24h = _as_float(row.get("velocity_24h"))
    if (
        latest_delta is None
        or two_interval_delta is None
        or velocity is None
        or velocity_24h is None
    ):
        return False
    if latest_delta < _VIRAL_ACCEL_MIN_LATEST_DELTA:
        return False
    if two_interval_delta < _VIRAL_ACCEL_MIN_TWO_INTERVAL_DELTA:
        return False
    return velocity >= _VIRAL_ACCEL_MIN_24H_RATIO * velocity_24h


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


def _escape_html(value: object) -> str:
    return html.escape(str(value), quote=False)


def _escape_attr(value: object) -> str:
    return html.escape(str(value), quote=True)


def _fmt_compact_number(value: object) -> str | None:
    number = _as_float(value)
    if number is None:
        return None
    digits = 0 if abs(number) >= 100 else 1 if abs(number) >= 10 else 2
    text = _fmt_number(number, digits=digits)
    if "." in text:
        text = text.rstrip("0").rstrip(".")
    return text


def _plural_ru(count: int, one: str, few: str, many: str) -> str:
    value = abs(int(count))
    if value % 10 == 1 and value % 100 != 11:
        return one
    if 2 <= value % 10 <= 4 and not 12 <= value % 100 <= 14:
        return few
    return many


def _fmt_hours(value: object) -> str | None:
    hours = _as_float(value)
    if hours is None or hours <= 0:
        return None
    if hours < 1:
        return f"{max(1, round(hours * 60))} мин"
    if hours < 24:
        return f"{_fmt_compact_number(hours)} ч"
    days = hours / 24.0
    return f"{_fmt_compact_number(days)} дн"


def _fmt_age_days(age_days: object) -> str | None:
    age = _as_float(age_days)
    if age is None or age <= 0:
        return None
    return _fmt_hours(age * 24.0)


def _fmt_video_format(row: Mapping[str, object]) -> str | None:
    raw = str(row.get("format") or "").strip().lower()
    if not raw or raw == "unknown":
        return None
    label = _FORMAT_LABELS.get(raw, raw)
    if row.get("format_is_estimate") is True:
        label += " (оценка)"
    return label


def _truncate_html(text: str, max_chars: int) -> str:
    limit = max(1, int(max_chars))
    if len(text) <= limit:
        return text
    reserve = 32
    cut = text[: max(0, limit - 1 - reserve)]
    last_lt = cut.rfind("<")
    last_gt = cut.rfind(">")
    if last_lt > last_gt:
        cut = cut[:last_lt]
    last_amp = cut.rfind("&")
    if last_amp != -1 and ";" not in cut[last_amp:]:
        cut = cut[:last_amp]
    cut = cut.rstrip()
    closing = ""
    for tag in ("a", "b", "i", "code", "pre"):
        opened = len(re.findall(rf"<{tag}(?:\s[^>]*)?>", cut))
        closed = len(re.findall(rf"</{tag}>", cut))
        if opened > closed:
            closing += f"</{tag}>" * (opened - closed)
    result = cut + "…" + closing
    if len(result) <= limit:
        return result
    # Keep the hard limit even if an unusually long open-tag stack exists.
    return cut[: max(0, limit - 1 - len(closing))] + "…" + closing


def _common_denominator_lines(data: Mapping[str, object] | None) -> list[str]:
    patterns: list[Mapping[str, object]] = []
    if isinstance(data, Mapping):
        raw_patterns = data.get("patterns")
        if isinstance(raw_patterns, (list, tuple)):
            patterns = [item for item in raw_patterns if isinstance(item, Mapping)]
    if not patterns:
        # Only show the block when real confirmed patterns exist.
        return []
    lines = ["<b>Общий знаменатель</b>"]
    rendered = 0
    for item in patterns:
        feature = str(item.get("feature_name") or "").strip()
        if not feature:
            continue
        label = _PATTERN_FEATURE_LABELS.get(feature)
        if label is None:
            if feature.startswith("feature_association:"):
                continue
            label = feature.replace("_", " ")
        direction = str(item.get("direction") or "")
        if direction == "positive":
            relation = "чаще/выше у быстрорастущих"
        elif direction == "negative":
            relation = "реже/ниже у быстрорастущих"
        else:
            continue
        videos = _as_int(item.get("supporting_videos"))
        channels = _as_int(item.get("supporting_channels"))
        niches = _as_int(item.get("niche_count"))
        counts: list[str] = []
        if videos is not None:
            counts.append(f"{videos} видео")
        if channels is not None:
            counts.append(
                f"{channels} {_plural_ru(channels, 'канал', 'канала', 'каналов')}"
            )
        if niches is not None and niches > 0:
            counts.append(f"{niches} {_plural_ru(niches, 'ниша', 'ниши', 'ниш')}")
        line = f"• {_escape_html(label)} — {_escape_html(relation)}"
        if counts:
            line += f" ({', '.join(counts)})"
        lines.append(line)
        rendered += 1
        if rendered >= 2:
            break
    if rendered == 0:
        return []
    lines.append("<i>Подтверждённые ассоциации, не доказанная причина успеха.</i>")
    return lines


class AlertEngine:
    """Builds high-signal Telegram alerts from existing Stage 3/4/5 rows.

    No formulas are recalculated here: the engine only applies configurable
    gates and renders evidence already produced by Analytics/Trends/Opportunities.
    """

    def __init__(self, config: MonitoringSettings) -> None:
        self.config = config

    # ------------------------------------------------------------- rendering

    def _rating_lines(self, rating: ViralRating) -> list[str]:
        stars_text = "★" * rating.stars + "☆" * (5 - rating.stars)
        lines = [
            (
                f"⭐ <b>Перспективность: {rating.stars}/5</b> "
                f"{stars_text} · надёжность: {_escape_html(rating.reliability)}"
            )
        ]
        if rating.explanation:
            lines.append(
                "• "
                + "; ".join(_escape_html(item) for item in rating.explanation[:3])
            )
        if rating.low_reliability_note:
            lines.append(f"<i>⚠️ {_escape_html(rating.low_reliability_note)}</i>")
        lines.append(
            "<i>Шкала 1–5 — относительная перспективность, не вероятность успеха.</i>"
        )
        return lines

    def _viral_message(
        self,
        row: Mapping[str, object],
        subscribers: int | None,
        *,
        age_days: float | None,
        common_denominator: Mapping[str, object] | None,
        rating: ViralRating | None = None,
    ) -> str:
        if rating is None:
            rating = rate_viral_video(
                row, subscribers=subscribers, age_days=age_days
            )
        video_id = str(row["video_id"])
        title = str(row.get("title") or f"Видео {video_id}")
        channel_title = str(row.get("channel_title") or "").strip()
        url = _video_url(video_id, row.get("video_url"))
        lines = [
            "🎯 <b>VIRAL VIDEO ALERT</b>",
            "<b>━━━━━━━━━━━━━━</b>",
            f"<b>{_escape_html(title)}</b>",
        ]
        if channel_title:
            channel_line = f"Канал: <b>{_escape_html(channel_title)}</b>"
            if subscribers is not None:
                channel_line += f" · {_fmt_int(subscribers)} подписчиков"
            lines.append(channel_line)

        views = _as_int(row.get("latest_views"))
        views_delta = _as_int(row.get("views_delta"))
        elapsed_hours = _as_float(row.get("elapsed_hours"))
        if views is not None:
            views_line = f"👁 Просмотры: <b>{_fmt_int(views)}</b>"
            if views_delta is not None and views_delta >= 0:
                views_line += f" · +{_fmt_int(views_delta)}"
                duration = _fmt_hours(elapsed_hours)
                if duration:
                    views_line += f" за {duration}"
            lines.append(views_line)

        velocity_text = _fmt_compact_number(row.get("velocity_per_hour"))
        if velocity_text is not None:
            lines.append(f"⚡ Скорость: <b>{_escape_html(velocity_text)}/ч</b>")

        acceleration_text = _fmt_compact_number(row.get("acceleration_per_hour2"))
        if acceleration_text is not None:
            accel_line = f"📈 Ускорение: {_escape_html(acceleration_text)}/ч²"
            direction = str(row.get("acceleration_direction") or "")
            direction_label = _ACCELERATION_LABELS.get(direction)
            if direction_label:
                accel_line += f" ({direction_label})"
            lines.append(accel_line)

        meta_parts: list[str] = []
        age_text = _fmt_age_days(age_days)
        if age_text is not None:
            meta_parts.append(f"Возраст: {age_text}")
        format_text = _fmt_video_format(row)
        if format_text is not None:
            meta_parts.append(f"Формат: {_escape_html(format_text)}")
        if meta_parts:
            lines.append("🕒 " + " · ".join(meta_parts))

        reasons: list[str] = []
        threshold = float(self.config.alert_viral_min_velocity_per_hour)
        if velocity_text is not None:
            if threshold > 0:
                reasons.append(
                    f"скорость {velocity_text}/ч выше порога "
                    f"{_fmt_compact_number(threshold)}/ч"
                )
            else:
                reasons.append(f"скорость роста {velocity_text}/ч")
        if row.get("outlier") is True:
            reasons.append("темп выше обычных видео канала")
        if row.get("accelerating") is True:
            reasons.append("рост ускоряется")
        if row.get("outlier") is not True:
            if _viral_baseline_available(row):
                reasons.append("необычность относительно канала не подтверждена")
            else:
                reasons.append(
                    "необычность относительно канала не подтверждена: "
                    "нет baseline канала"
                )
        if (
            subscribers is not None
            and subscribers <= int(self.config.alert_viral_small_channel_max_subscribers)
        ):
            reasons.append("заметный рост при небольшой базе подписчиков")

        lines.append("<b>━━━━━━━━━━━━━━</b>")
        lines.extend(self._rating_lines(rating))
        lines.append("<b>━━━━━━━━━━━━━━</b>")
        lines.append("<b>Почему в уведомлении</b>")
        for reason in reasons:
            lines.append(f"• {_escape_html(reason)}")
        lines.append("<b>━━━━━━━━━━━━━━</b>")
        lines.extend(_common_denominator_lines(common_denominator))
        lines.append(
            f'🔗 <a href="{_escape_attr(url)}">Смотреть видео</a>'
        )
        return _truncate_html(
            "\n".join(lines), self.config.monitor_message_max_chars
        )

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
        common_denominator: Mapping[str, object] | None = None,
        now: datetime | None = None,
    ) -> list[AlertCandidate]:
        candidates: list[AlertCandidate] = []
        candidates.extend(
            self._evaluate_viral(
                analytics_rows,
                channel_subscriber_lookup=channel_subscriber_lookup,
                common_denominator=common_denominator,
                now=now,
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

    @staticmethod
    def _viral_age_days(
        row: Mapping[str, object], now: datetime | None
    ) -> float | None:
        age = _as_float(row.get("age_days"))
        if age is not None:
            return age
        published_raw = row.get("published_at")
        published = (
            parse_utc(published_raw)
            if isinstance(published_raw, (datetime, str))
            else None
        )
        if published is None:
            return None
        reference: datetime | None = None
        if now is not None:
            reference = to_utc(now)
        else:
            latest_raw = row.get("latest_snapshot_at")
            if isinstance(latest_raw, (datetime, str)):
                reference = parse_utc(latest_raw)
        if reference is None:
            return None
        return (to_utc(reference) - to_utc(published)).total_seconds() / 86400.0

    @staticmethod
    def _viral_has_history(row: Mapping[str, object]) -> bool:
        checked = False
        for key in ("view_snapshot_count", "snapshot_count"):
            value = _as_int(row.get(key))
            if value is not None:
                checked = True
                if value < 2:
                    return False
        for key in ("source_snapshot_ids",):
            value = row.get(key)
            if isinstance(value, (list, tuple, set, frozenset)):
                checked = True
                if len(value) < 2:
                    return False
        if not checked:
            for key in ("latest_interval_hours", "elapsed_hours"):
                value = _as_float(row.get(key))
                if value is not None and value <= 0:
                    return False
        return True

    def _evaluate_viral(
        self,
        analytics_rows: Iterable[Mapping[str, object]],
        *,
        channel_subscriber_lookup: Callable[
            [Iterable[str]], Mapping[str, int | None]
        ]
        | None,
        common_denominator: Mapping[str, object] | None = None,
        now: datetime | None = None,
    ) -> list[AlertCandidate]:
        if not self.config.alert_viral_enabled:
            return []
        qualifying: list[tuple[Mapping[str, object], float]] = []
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
            if not self._viral_has_history(row):
                continue
            age_days = self._viral_age_days(row, now)
            if (
                age_days is None
                or age_days <= 0
                or age_days > float(self.config.alert_viral_max_age_days)
            ):
                continue
            # rapid_growth alone is not enough: require an independent Stage 3
            # confirmation (relative outlier to channel baseline or acceleration).
            # A channel-baseline outlier is sufficient confirmation by itself.
            # When confirmation comes only from accelerating=True, require the
            # calibrated F1 materiality/persistence checks.
            if row.get("outlier") is not True:
                if row.get("accelerating") is not True:
                    continue
                if not _viral_passes_acceleration_fallback(row):
                    continue
            qualifying.append((row, age_days))
        if not qualifying:
            return []
        channel_ids = [
            str(row.get("channel_id"))
            for row, _age in qualifying
            if isinstance(row.get("channel_id"), str) and row.get("channel_id")
        ]
        subscribers: Mapping[str, int | None] = {}
        if channel_subscriber_lookup is not None and channel_ids:
            try:
                subscribers = channel_subscriber_lookup(channel_ids)
            except Exception:
                subscribers = {}
        candidates: list[AlertCandidate] = []
        common_denominator_used = False
        for row, age_days in qualifying:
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
            rating = rate_viral_video(
                row, subscribers=subscriber_count, age_days=age_days
            )
            denominator_for_message = (
                common_denominator if not common_denominator_used else None
            )
            rendered_denominator = bool(
                _common_denominator_lines(denominator_for_message)
            )
            if rendered_denominator:
                common_denominator_used = True
            metrics = _json_safe(
                {
                    "video_id": video_id,
                    "channel_id": channel_id,
                    "title": title,
                    "channel_title": row.get("channel_title"),
                    "video_url": url,
                    "views": row.get("latest_views"),
                    "views_delta": row.get("views_delta"),
                    "elapsed_hours": row.get("elapsed_hours"),
                    "subscribers": subscriber_count,
                    "format": row.get("format") or "unknown",
                    "published_at": row.get("published_at"),
                    "age_days": age_days,
                    "velocity_per_hour": row.get("velocity_per_hour"),
                    "velocity_6h": row.get("velocity_6h"),
                    "velocity_24h": row.get("velocity_24h"),
                    "latest_interval_hours": row.get("latest_interval_hours"),
                    "latest_interval_views_delta": row.get(
                        "latest_interval_views_delta"
                    ),
                    "latest_two_intervals_views_delta": _viral_two_interval_delta(
                        row
                    ),
                    "acceleration_per_hour2": row.get("acceleration_per_hour2"),
                    "acceleration_direction": row.get("acceleration_direction"),
                    "outlier_score": row.get("outlier_score"),
                    "baseline_sample_size": row.get("baseline_sample_size"),
                    "baseline_available": _viral_baseline_available(row),
                    "data_confidence": row.get("data_confidence"),
                    "rapid_growth": row.get("rapid_growth"),
                    "accelerating": row.get("accelerating"),
                    "outlier": row.get("outlier"),
                    "latest_snapshot_at": row.get("latest_snapshot_at"),
                    "prospect_rating": rating.as_dict(),
                    "rating_stars": rating.stars,
                    "rating_reliability": rating.reliability,
                    "example_links": [url],
                    **(
                        {
                            "common_denominator_digest": str(
                                common_denominator.get("digest") or ""
                            )
                        }
                        if rendered_denominator and isinstance(common_denominator, Mapping)
                        else {}
                    ),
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
                    message=self._viral_message(
                        row,
                        subscriber_count,
                        age_days=age_days,
                        common_denominator=denominator_for_message,
                        rating=rating,
                    ),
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
            # A repeat must be a fresh growth event, never cumulative views
            # growth on a plateau. Compare current velocity with the reference
            # stored on the previous alert; velocity drops are not events.
            previous_velocity = _as_float(previous.get("velocity_per_hour"))
            current_velocity = _as_float(current.get("velocity_per_hour"))
            if previous_velocity is None or current_velocity is None:
                return False
            if previous_velocity <= 0:
                velocity_surge = current_velocity > 0
            else:
                velocity_surge = (
                    current_velocity
                    >= previous_velocity * _VIRAL_REPEAT_MIN_VELOCITY_MULTIPLIER
                )
            if not velocity_surge:
                return False
            previous_outlier = _as_bool(previous.get("outlier"))
            new_outlier = (
                current.get("outlier") is True and previous_outlier is False
            )
            if new_outlier:
                return True
            current_velocity_24h = _as_float(current.get("velocity_24h"))
            if current_velocity_24h is None:
                return False
            return current_velocity >= current_velocity_24h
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

from __future__ import annotations

import hashlib
import math
import re
import statistics
import unicodedata
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

from discovery.ai.confidence import compute_pattern_support
from discovery.ai.contracts import (
    EvidenceBundle,
    EvidenceReference,
    StatisticalPattern,
)
from discovery.timeutils import parse_utc

TITLE_ANGLE_VALUES = (
    "question",
    "how_to",
    "list_number",
    "comparison",
    "warning",
    "emotional",
    "statement",
)
DURATION_BUCKETS: tuple[tuple[str, int | None, int | None], ...] = (
    ("under_one_minute", None, 60),
    ("one_to_three_minutes", 60, 180),
    ("three_to_ten_minutes", 180, 600),
    ("ten_to_thirty_minutes", 600, 1800),
    ("over_thirty_minutes", 1800, None),
)
CADENCE_VALUES = ("frequent", "regular", "sparse")

_QUESTION_WORDS = {
    "who", "what", "why", "how", "when", "where", "which", "is", "are", "can",
    "do", "does", "did", "should", "would", "could", "will",
    "кто", "что", "почему", "зачем", "как", "когда", "где", "какой", "какая",
    "какие", "какое", "сколько", "можно", "ли", "разве",
    "что", "почему", "как", "когда", "где", "какой", "какая",
    "por", "que", "como", "cuando", "donde", "pourquoi", "comment", "quand",
    "warum", "wie", "wann", "为什么", "什么", "如何", "怎么", "吗", "哪",
}
_HOW_TO_PATTERNS = (
    "how to", "how i", "guide", "tutorial", "step by step", "walkthrough",
    "как ", "гайд", "инструкция", "пошагово", "туториал", "руководство",
)
_COMPARISON_TERMS = (
    " vs ", " vs. ", "versus", "compared", "comparison", "better than",
    " or ", "сравнение", "против", "лучше чем", "или ",
)
_WARNING_TERMS = (
    "mistake", "mistakes", "wrong", "never", "don't", "dont", "avoid", "error",
    "stop doing", "warning", "pitfall", "ошибка", "ошибки", "не делай",
    "нельзя", "избегай", "неправильно", "опасно", "внимание",
)
_EMOTIONAL_TERMS = (
    "shocking", "insane", "crazy", "amazing", "unbelievable", "secret",
    "biggest", "best", "worst", "ultimate", "hidden", "brutal", "epic",
    "шок", "шокирующий", "невероятно", "секрет", "секретный", "лучший",
    "худший", "безумный", "главный", "скрытый", "мощный",
)
_LIST_NUMBER_RE = re.compile(
    r"(?<![\w])(?:\d+\s*(?:ways|tips|tricks|reasons|steps|things|mistakes|ideas|facts|rules|secrets))"
    r"|^\s*(?:top\s*)?\d+\s*[\.\):\-]?\s+"
    r"|(?<![\w])(?:топ|top)\s*\d+",
    re.IGNORECASE,
)
_STOPWORDS = {
    "the", "a", "an", "and", "or", "of", "to", "in", "on", "for", "with", "is",
    "are", "was", "were", "be", "by", "at", "as", "it", "this", "that", "from",
    "you", "your", "i", "we", "they", "he", "she", "my", "our", "their", "not",
    "no", "do", "does", "did", "how", "what", "why", "when", "where", "who",
    "и", "в", "во", "на", "с", "со", "по", "к", "ко", "от", "до", "из", "за",
    "для", "не", "что", "как", "это", "этот", "эта", "эти", "а", "но", "или",
    "я", "мы", "ты", "вы", "он", "она", "они", "о", "об", "у", "же", "ли", "бы",
    "о", "про", "все", "всё", "его", "ее", "её", "их", "так", "то", "при",
    "der", "die", "das", "und", "oder", "mit", "von", "zu", "fur", "für",
    "le", "la", "les", "de", "du", "des", "et", "ou", "un", "une",
    "el", "los", "las", "y", "o", "con", "para", "por", "un", "una",
}
_CJK_RE = re.compile(r"[\u3040-\u30ff\u3400-\u4dbf\u4e00-\u9fff\uac00-\ud7af]")
_WORD_RE = re.compile(r"[^\W_]+(?:['’\-][^\W_]+)?", re.UNICODE)


def _normalize_text(value: object) -> str:
    if not isinstance(value, str):
        return ""
    normalized = unicodedata.normalize("NFKC", value).strip()
    return re.sub(r"\s+", " ", normalized)


def _tokens(text: str) -> list[str]:
    normalized = unicodedata.normalize("NFKC", text).casefold()
    tokens: list[str] = []
    for match in _WORD_RE.finditer(normalized):
        token = match.group(0).strip("'-")
        if not token:
            continue
        if _CJK_RE.search(token):
            # CJK text often has no word spaces: use character bigrams and
            # single-character fallbacks instead of treating a long run as one token.
            chars = [char for char in token if not char.isspace()]
            if len(chars) == 1:
                tokens.append(chars[0])
            else:
                tokens.extend(
                    chars[index] + chars[index + 1]
                    for index in range(len(chars) - 1)
                )
        else:
            tokens.append(token)
    return tokens


def _content_tokens(text: str) -> list[str]:
    return [token for token in _tokens(text) if token not in _STOPWORDS]


def classify_title_angles(title: str | None) -> list[str]:
    text = _normalize_text(title)
    if not text:
        return []
    lowered = text.casefold().replace("ё", "е")
    padded = f" {lowered} "
    angles: list[str] = []
    first_word = _tokens(lowered)[0] if _tokens(lowered) else ""
    if "?" in text or first_word in _QUESTION_WORDS or first_word in {"?"}:
        angles.append("question")
    if any(pattern in lowered for pattern in _HOW_TO_PATTERNS):
        angles.append("how_to")
    if _LIST_NUMBER_RE.search(text):
        angles.append("list_number")
    if any(term in padded for term in _COMPARISON_TERMS):
        angles.append("comparison")
    if any(term in lowered for term in _WARNING_TERMS):
        angles.append("warning")
    if "!" in text or any(term in lowered for term in _EMOTIONAL_TERMS):
        angles.append("emotional")
    if not angles:
        angles.append("statement")
    return angles


def title_features(title: str | None) -> dict[str, Any]:
    text = _normalize_text(title)
    if not text:
        return {
            "known": False,
            "title": None,
            "length_chars": None,
            "length_words": None,
            "has_question": None,
            "has_number": None,
            "has_emotional": None,
            "has_colon": None,
            "has_brackets": None,
            "angles": [],
            "tokens": [],
        }
    words = _content_tokens(text)
    lowered = text.casefold()
    return {
        "known": True,
        "title": text,
        "length_chars": len(text),
        "length_words": len(_tokens(text)),
        "has_question": "?" in text or (bool(_tokens(text)) and _tokens(text)[0] in _QUESTION_WORDS),
        "has_number": any(char.isdigit() for char in text),
        "has_emotional": any(term in lowered for term in _EMOTIONAL_TERMS) or "!" in text,
        "has_colon": ":" in text or "|" in text or "—" in text or " - " in text,
        "has_brackets": any(bracket in text for bracket in "()[]【】（）"),
        "angles": classify_title_angles(title),
        "tokens": words,
    }


def duration_bucket(duration_seconds: object) -> str | None:
    if isinstance(duration_seconds, bool) or not isinstance(duration_seconds, (int, float)):
        return None
    seconds = float(duration_seconds)
    if not math.isfinite(seconds) or seconds < 0:
        return None
    for label, low, high in DURATION_BUCKETS:
        if (low is None or seconds >= low) and (high is None or seconds < high):
            return label
    return None


def normalize_format(value: object) -> str | None:
    if not isinstance(value, str):
        return None
    cleaned = value.strip().lower()
    if not cleaned or cleaned == "unknown":
        return None
    if cleaned in {"short", "shorts"}:
        return "shorts"
    if cleaned in {"long", "long_form", "longform", "video"}:
        return "long_form"
    return cleaned


def normalize_language(value: object) -> str | None:
    if not isinstance(value, str):
        return None
    cleaned = value.strip().lower()
    if not cleaned or cleaned == "unknown":
        return None
    return cleaned


def _median(values: list[float]) -> float | None:
    if not values:
        return None
    return float(statistics.median(values))


def _safe_id_part(value: str, max_length: int = 40) -> str:
    cleaned = re.sub(r"[^0-9A-Za-z]+", "_", unicodedata.normalize("NFKC", value)).strip("_").lower()
    if not cleaned:
        cleaned = hashlib.sha256(value.encode("utf-8")).hexdigest()[:10]
    if len(cleaned) > max_length:
        cleaned = cleaned[:max_length]
    return cleaned


def _round(value: float | None, digits: int = 6) -> float | None:
    if value is None or not math.isfinite(float(value)):
        return None
    return round(float(value), digits)


@dataclass(frozen=True, slots=True)
class MetadataIntelligenceResult:
    patterns: list[StatisticalPattern] = field(default_factory=list)
    evidence: list[EvidenceReference] = field(default_factory=list)
    title_metrics: dict[str, Any] = field(default_factory=dict)
    video_metrics: dict[str, Any] = field(default_factory=dict)
    channel_metrics: dict[str, Any] = field(default_factory=dict)
    success: dict[str, Any] = field(default_factory=dict)
    limitations: list[str] = field(default_factory=list)
    unverifiable_attributes: list[dict[str, str]] = field(default_factory=list)
    audience_fit: None = None

    @property
    def summary(self) -> dict[str, Any]:
        return {
            "title_metrics": dict(self.title_metrics),
            "video_metrics": dict(self.video_metrics),
            "channel_metrics": dict(self.channel_metrics),
            "success": dict(self.success),
            "patterns_count": len(self.patterns),
            "confirmed_patterns_count": sum(
                1 for pattern in self.patterns if pattern.status == "confirmed"
            ),
            "insufficient_patterns_count": sum(
                1 for pattern in self.patterns if pattern.status == "insufficient_data"
            ),
            "unverifiable_attributes": list(self.unverifiable_attributes),
            "limitations": list(self.limitations),
            "audience_fit": None,
        }

    def as_dict(self) -> dict[str, Any]:
        return {
            "patterns": [pattern.model_dump() for pattern in self.patterns],
            "evidence": [reference.model_dump() for reference in self.evidence],
            "title_metrics": self.title_metrics,
            "video_metrics": self.video_metrics,
            "channel_metrics": self.channel_metrics,
            "success": self.success,
            "limitations": self.limitations,
            "unverifiable_attributes": self.unverifiable_attributes,
            "audience_fit": None,
        }


class MetadataIntelligence:
    """Deterministic metadata-only analysis of an EvidenceBundle.

    The analyzer never infers story, editing, visual mechanics, humor, script or
    production process. Missing values remain missing and are excluded from
    denominators; correlation is reported as descriptive, not causal.
    """

    def analyze(self, bundle: EvidenceBundle) -> MetadataIntelligenceResult:
        samples = [dict(sample) for sample in bundle.video_samples]
        channel_samples = [dict(item) for item in bundle.channel_samples]
        limitations = [
            "Metadata Intelligence uses only stored metadata and statistics; it "
            "cannot establish plot, editing, visual mechanics, humor, script or "
            "production process.",
            "Associations are descriptive and correlational; causal claims are not "
            "made and no statistical significance test was performed.",
            "Missing metadata and NULL metrics are excluded from denominators and "
            "are never replaced with zero.",
            "audience_fit is NULL in the Metadata Intelligence MVP.",
            "Video descriptions are excluded from the MVP.",
        ]

        # Success label: explicit Stage 3 signals first; otherwise a relative
        # views/day split ONLY among videos with adequate data confidence and
        # without an explicit insufficient_data flag. Videos with one snapshot /
        # insufficient history must not be promoted into statistical patterns.
        explicit_known = any(
            sample.get("outlier") is not None or sample.get("rapid_growth") is not None
            for sample in samples
        )
        success_basis = "explicit_outlier_or_rapid_growth"
        if not explicit_known:
            eligible_fallback = [
                sample
                for sample in samples
                if isinstance(sample.get("views_per_day"), (int, float))
                and not isinstance(sample.get("views_per_day"), bool)
                and float(sample["views_per_day"]) > 0
                and sample.get("insufficient_data") is not True
                and isinstance(sample.get("data_confidence"), (int, float))
                and not isinstance(sample.get("data_confidence"), bool)
                and float(sample["data_confidence"]) >= 0.50
            ]
            fallback_values = [float(sample["views_per_day"]) for sample in eligible_fallback]
            median_views_per_day = _median(fallback_values)
            if median_views_per_day is not None and len(fallback_values) >= 2:
                success_basis = "relative_views_per_day_median"
                eligible_ids = {id(sample) for sample in eligible_fallback}
                for sample in samples:
                    if id(sample) not in eligible_ids:
                        sample["success"] = None
                        continue
                    value = sample.get("views_per_day")
                    if isinstance(value, (int, float)) and not isinstance(value, bool):
                        sample["success"] = float(value) >= median_views_per_day
                    else:
                        sample["success"] = None
            else:
                success_basis = "insufficient_success_signal"
                for sample in samples:
                    sample["success"] = None
        else:
            for sample in samples:
                outlier = sample.get("outlier")
                rapid = sample.get("rapid_growth")
                if outlier is True or rapid is True:
                    sample["success"] = True
                elif outlier is False or rapid is False:
                    sample["success"] = False
                else:
                    sample["success"] = None
        if success_basis == "relative_views_per_day_median":
            limitations.append(
                "Success labels are a relative views-per-day split at the group "
                "median among videos with adequate data confidence because explicit "
                "Stage 3 success flags were unavailable."
            )
        elif success_basis == "explicit_outlier_or_rapid_growth":
            limitations.append(
                "Success labels use stored Stage 3 outlier/rapid-growth signals; "
                "they are proxies for performance, not proof of content quality."
            )
        else:
            limitations.append(
                "No reliable success signal was available; statistical patterns "
                "cannot be confirmed."
            )

        successes = sum(1 for sample in samples if sample.get("success") is True)
        failures = sum(1 for sample in samples if sample.get("success") is False)
        unknowns = sum(1 for sample in samples if sample.get("success") is None)
        success_info = {
            "basis": success_basis,
            "successful_videos": successes,
            "other_videos": failures,
            "unknown_success_videos": unknowns,
            "total_videos": len(samples),
        }

        # Title analysis.
        title_rows: list[dict[str, Any]] = []
        for sample in samples:
            features = title_features(sample.get("title"))
            title_rows.append(
                {
                    "video_id": sample.get("video_id"),
                    "channel_id": sample.get("channel_id"),
                    "success": sample.get("success"),
                    **features,
                }
            )
        known_titles = [row for row in title_rows if row["known"]]
        title_metrics: dict[str, Any] = {
            "known_count": len(known_titles),
            "missing_count": len(title_rows) - len(known_titles),
            "average_length_chars": _round(
                sum(row["length_chars"] for row in known_titles) / len(known_titles)
                if known_titles
                else None,
                2,
            ),
            "average_length_words": _round(
                sum(row["length_words"] for row in known_titles) / len(known_titles)
                if known_titles
                else None,
                2,
            ),
            "median_length_chars": _round(
                _median([row["length_chars"] for row in known_titles]), 2
            ),
            "median_length_words": _round(
                _median([row["length_words"] for row in known_titles]), 2
            ),
            "question_share": _round(
                sum(1 for row in known_titles if row["has_question"])
                / len(known_titles)
                if known_titles
                else None
            ),
            "number_share": _round(
                sum(1 for row in known_titles if row["has_number"])
                / len(known_titles)
                if known_titles
                else None
            ),
            "emotional_share": _round(
                sum(1 for row in known_titles if row["has_emotional"])
                / len(known_titles)
                if known_titles
                else None
            ),
            "colon_or_separator_share": _round(
                sum(1 for row in known_titles if row["has_colon"])
                / len(known_titles)
                if known_titles
                else None
            ),
            "brackets_share": _round(
                sum(1 for row in known_titles if row["has_brackets"])
                / len(known_titles)
                if known_titles
                else None
            ),
            "angle_distribution": dict(
                sorted(
                    Counter(
                        angle for row in known_titles for angle in row["angles"]
                    ).items()
                )
            ),
            "title_types": dict(
                sorted(
                    Counter(
                        "question"
                        if row["has_question"]
                        else "numeric_list"
                        if row["has_number"]
                        else "statement"
                        for row in known_titles
                    ).items()
                )
            ),
        }
        # Title metric comparison successful vs remaining (descriptive).
        for label, subset in (
            ("successful", [row for row in known_titles if row["success"] is True]),
            ("other", [row for row in known_titles if row["success"] is False]),
        ):
            title_metrics[f"{label}_comparison"] = {
                "count": len(subset),
                "average_length_chars": _round(
                    sum(row["length_chars"] for row in subset) / len(subset)
                    if subset
                    else None,
                    2,
                ),
                "median_length_chars": _round(
                    _median([row["length_chars"] for row in subset]), 2
                ),
                "question_share": _round(
                    sum(1 for row in subset if row["has_question"]) / len(subset)
                    if subset
                    else None
                ),
                "number_share": _round(
                    sum(1 for row in subset if row["has_number"]) / len(subset)
                    if subset
                    else None
                ),
                "emotional_share": _round(
                    sum(1 for row in subset if row["has_emotional"]) / len(subset)
                    if subset
                    else None
                ),
            }
        # Recurring tokens and phrases (NFKC/casefold, CJK bigrams).
        token_counter: Counter[str] = Counter()
        phrase_counter: Counter[str] = Counter()
        for row in known_titles:
            tokens = row["tokens"]
            token_counter.update(tokens)
            if len(tokens) >= 2:
                phrase_counter.update(
                    " ".join(tokens[index:index + 2])
                    for index in range(len(tokens) - 1)
                )
        title_metrics["recurring_tokens"] = [
            {"token": token, "count": count}
            for token, count in sorted(
                token_counter.items(), key=lambda item: (-item[1], item[0])
            )[:15]
            if count >= 2
        ]
        title_metrics["recurring_phrases"] = [
            {"phrase": phrase, "count": count}
            for phrase, count in sorted(
                phrase_counter.items(), key=lambda item: (-item[1], item[0])
            )[:15]
            if count >= 2
        ]

        # Video format/duration/language/category/cadence analysis.
        durations = [
            float(sample["duration_seconds"])
            for sample in samples
            if isinstance(sample.get("duration_seconds"), (int, float))
            and not isinstance(sample.get("duration_seconds"), bool)
            and float(sample["duration_seconds"]) >= 0
        ]
        format_distribution = Counter(
            normalize_format(sample.get("format"))
            for sample in samples
            if normalize_format(sample.get("format")) is not None
        )
        duration_distribution = Counter(
            duration_bucket(sample.get("duration_seconds"))
            for sample in samples
            if duration_bucket(sample.get("duration_seconds")) is not None
        )
        language_distribution = Counter(
            normalize_language(sample.get("language"))
            for sample in samples
            if normalize_language(sample.get("language")) is not None
        )
        category_distribution = Counter(
            str(sample.get("category_id"))
            for sample in samples
            if sample.get("category_id") not in (None, "")
        )

        # Channel publication cadence from historical publication timestamps.
        channel_dates: dict[str, list[datetime]] = defaultdict(list)
        for sample in samples:
            channel_id = sample.get("channel_id")
            published_at = parse_utc(sample.get("published_at"))
            if channel_id and published_at is not None:
                channel_dates[str(channel_id)].append(published_at)
        channel_cadence: dict[str, str] = {}
        for channel_id, dates in channel_dates.items():
            unique_dates = sorted(set(dates))
            if len(unique_dates) < 2:
                continue
            span_days = (
                unique_dates[-1] - unique_dates[0]
            ).total_seconds() / 86400.0
            if span_days <= 0:
                rate = float(len(unique_dates) - 1)
            else:
                rate = (len(unique_dates) - 1) / span_days
            if rate >= 1.0:
                channel_cadence[channel_id] = "frequent"
            elif rate >= 0.25:
                channel_cadence[channel_id] = "regular"
            else:
                channel_cadence[channel_id] = "sparse"
        cadence_distribution = Counter(channel_cadence.values())

        video_metrics: dict[str, Any] = {
            "duration_known_count": len(durations),
            "duration_missing_count": len(samples) - len(durations),
            "duration_median_seconds": _round(_median(durations), 2),
            "duration_min_seconds": _round(min(durations), 2) if durations else None,
            "duration_max_seconds": _round(max(durations), 2) if durations else None,
            "duration_distribution": dict(sorted(duration_distribution.items())),
            "format_distribution": dict(sorted(format_distribution.items())),
            "shorts_count": int(format_distribution.get("shorts", 0)),
            "long_form_count": int(format_distribution.get("long_form", 0)),
            "language_distribution": dict(sorted(language_distribution.items())),
            "category_distribution": dict(sorted(category_distribution.items())),
            "channel_cadence_distribution": dict(sorted(cadence_distribution.items())),
            "channel_cadence": dict(sorted(channel_cadence.items())),
        }

        # Channel distribution / repeat success / diversification.
        videos_per_channel = Counter(
            str(sample["channel_id"])
            for sample in samples
            if sample.get("channel_id")
        )
        success_per_channel: Counter[str] = Counter()
        for sample in samples:
            if sample.get("channel_id") and sample.get("success") is True:
                success_per_channel[str(sample["channel_id"])] += 1
        total_videos_by_channel = sum(videos_per_channel.values())
        top_share = (
            max(videos_per_channel.values()) / total_videos_by_channel
            if total_videos_by_channel
            else None
        )
        hhi = (
            sum(
                (count / total_videos_by_channel) ** 2
                for count in videos_per_channel.values()
            )
            if total_videos_by_channel
            else None
        )
        repeat_success_channels = sorted(
            channel_id
            for channel_id, count in success_per_channel.items()
            if count >= 2
        )
        channel_metrics: dict[str, Any] = {
            "independent_channels": len(videos_per_channel),
            "declared_channel_samples": len(channel_samples),
            "publication_distribution": dict(sorted(videos_per_channel.items())),
            "videos_by_channel": dict(sorted(videos_per_channel.items())),
            "successes_by_channel": dict(sorted(success_per_channel.items())),
            "repeat_success_channels": repeat_success_channels,
            "repeat_success_channel_count": len(repeat_success_channels),
            "repeat_success_rate": _round(
                len(repeat_success_channels) / len(videos_per_channel)
                if videos_per_channel
                else None
            ),
            "top_channel_share": _round(top_share),
            "hhi": _round(hhi),
            "diversification_note": (
                "Source diversification is descriptive and is not a probability of "
                "success or proof of originality."
            ),
        }

        # Feature maps per video.
        feature_rows: list[dict[str, Any]] = []
        for sample in samples:
            angles = classify_title_angles(sample.get("title"))
            channel_id = sample.get("channel_id")
            cadence = channel_cadence.get(str(channel_id)) if channel_id else None
            feature_rows.append(
                {
                    "video_id": str(sample.get("video_id")),
                    "channel_id": str(channel_id) if channel_id else None,
                    "title": sample.get("title"),
                    "success": sample.get("success"),
                    "features": {
                        "format": normalize_format(sample.get("format")),
                        "duration_bucket": duration_bucket(sample.get("duration_seconds")),
                        "title_angle": angles if angles else None,
                        "cadence": cadence,
                        "language": normalize_language(sample.get("language")),
                        "category": (
                            str(sample.get("category_id"))
                            if sample.get("category_id") not in (None, "")
                            else None
                        ),
                    },
                }
            )

        candidate_patterns: list[dict[str, Any]] = []
        feature_values: dict[str, list[str]] = {}
        for feature in ("format", "duration_bucket", "title_angle", "cadence", "language", "category"):
            values: set[str] = set()
            for row in feature_rows:
                raw_value = row["features"].get(feature)
                if isinstance(raw_value, list):
                    values.update(str(value) for value in raw_value if value)
                elif raw_value is not None:
                    values.add(str(raw_value))
            feature_values[feature] = sorted(values)

        for feature, values in feature_values.items():
            for value in values:
                in_group: list[dict[str, Any]] = []
                out_group: list[dict[str, Any]] = []
                for row in feature_rows:
                    if row.get("success") is None:
                        continue
                    raw = row["features"].get(feature)
                    if isinstance(raw, list):
                        matched = value in raw
                    else:
                        matched = raw == value
                    if matched:
                        in_group.append(row)
                    else:
                        out_group.append(row)
                n = len(in_group)
                successful_group = [row for row in in_group if row.get("success") is True]
                k = len(successful_group)
                supporting_video_ids = sorted(
                    str(row["video_id"]) for row in successful_group if row.get("video_id")
                )
                supporting_channel_ids = sorted(
                    {
                        str(row["channel_id"])
                        for row in successful_group
                        if row.get("channel_id")
                    }
                )
                supporting_channels = len(supporting_channel_ids)
                group_rate = _round(k / n) if n else None
                baseline_rate = (
                    _round(
                        sum(1 for row in out_group if row.get("success") is True)
                        / len(out_group)
                    )
                    if out_group
                    else None
                )
                lift: float | None = None
                if group_rate is not None and baseline_rate is not None:
                    if baseline_rate > 0:
                        lift = _round(group_rate / baseline_rate)
                    elif group_rate > 0:
                        lift = None
                effect_strength: float | None = None
                if group_rate is not None and baseline_rate is not None:
                    if baseline_rate > 0 and lift is not None:
                        effect_strength = max(0.0, min(1.0, (lift - 1.0) / 2.0))
                    elif baseline_rate == 0:
                        effect_strength = 1.0 if group_rate > 0 else 0.0
                    else:
                        effect_strength = max(
                            0.0, min(1.0, group_rate - baseline_rate)
                        )
                support = compute_pattern_support(
                    n,
                    k,
                    supporting_channels,
                    effect_strength=effect_strength,
                )
                candidate_patterns.append(
                    {
                        "feature": feature,
                        "value": value,
                        "n": n,
                        "k": k,
                        "group_rate": group_rate,
                        "baseline_rate": baseline_rate,
                        "lift": lift,
                        "supporting_channels": supporting_channels,
                        "supporting_channel_ids": supporting_channel_ids,
                        "supporting_video_ids": supporting_video_ids,
                        "support": support,
                        "effect_strength": effect_strength,
                    }
                )

        # Stable deterministic ordering: confirmed first by support, then feature.
        candidate_patterns.sort(
            key=lambda item: (
                item["support"].status == "confirmed",
                item["support"].value if item["support"].value is not None else -1.0,
                item["feature"],
                item["value"],
            ),
            reverse=True,
        )
        patterns: list[StatisticalPattern] = []
        pattern_evidence: list[EvidenceReference] = []
        for index, item in enumerate(candidate_patterns, 1):
            feature = str(item["feature"])
            value = str(item["value"])
            feature_value_label = value.replace("_", " ")
            pattern_id = f"{feature}_{_safe_id_part(value, 28)}_{hashlib.sha256(f'{feature}:{value}'.encode('utf-8')).hexdigest()[:8]}"
            support = item["support"]
            confirmed = support.status == "confirmed" and support.value is not None
            status = "confirmed" if confirmed else "insufficient_data"
            pattern_support_value = _round(support.value) if confirmed else None
            group_rate = item["group_rate"]
            baseline_rate = item["baseline_rate"]
            lift = item["lift"]
            n = int(item["n"])
            k = int(item["k"])
            supporting_channels = int(item["supporting_channels"])
            value_payload = {
                "pattern_id": pattern_id,
                "feature": feature,
                "value": value,
                "status": status,
                "n": n,
                "k": k,
                "supporting_channels": supporting_channels,
                "group_rate": group_rate,
                "baseline_rate": baseline_rate,
                "lift": lift,
                "pattern_support": pattern_support_value,
            }
            if value.isdigit():
                value_payload["value_numeric"] = int(value)
            evidence_id = f"pattern_{pattern_id}_metric"
            support_video_evidence_ids = [
                f"video_{video_id}_metadata" for video_id in item["supporting_video_ids"]
            ]
            evidence_ids = [evidence_id] + support_video_evidence_ids
            bindings = [
                {
                    "evidence_id": evidence_id,
                    "field": "n",
                    "value": n,
                    "unit": "count",
                },
                {
                    "evidence_id": evidence_id,
                    "field": "k",
                    "value": k,
                    "unit": "count",
                },
                {
                    "evidence_id": evidence_id,
                    "field": "supporting_channels",
                    "value": supporting_channels,
                    "unit": "count",
                },
            ]
            if value.isdigit():
                bindings.append(
                    {
                        "evidence_id": evidence_id,
                        "field": "value_numeric",
                        "value": int(value),
                        "unit": "count",
                    }
                )
            if group_rate is not None:
                bindings.append(
                    {
                        "evidence_id": evidence_id,
                        "field": "group_rate",
                        "value": group_rate,
                        "unit": "ratio",
                    }
                )
            if baseline_rate is not None:
                bindings.append(
                    {
                        "evidence_id": evidence_id,
                        "field": "baseline_rate",
                        "value": baseline_rate,
                        "unit": "ratio",
                    }
                )
            if lift is not None:
                bindings.append(
                    {
                        "evidence_id": evidence_id,
                        "field": "lift",
                        "value": lift,
                        "unit": "ratio",
                    }
                )
            if pattern_support_value is not None:
                bindings.append(
                    {
                        "evidence_id": evidence_id,
                        "field": "pattern_support",
                        "value": pattern_support_value,
                        "unit": "ratio",
                    }
                )
            if confirmed:
                rate_text = (
                    f" group_rate {group_rate:.6f}" if group_rate is not None else ""
                )
                statement = (
                    f"Metadata pattern ({feature}={feature_value_label}): {k} of {n} "
                    f"evaluated videos are successful with {supporting_channels} "
                    f"supporting channels;{rate_text}."
                )
            else:
                reasons_text = ", ".join(support.reasons) if support.reasons else "insufficient_support"
                statement = (
                    f"Metadata pattern ({feature}={feature_value_label}) is "
                    f"insufficient_data: {k} of {n} evaluated videos are successful "
                    f"with {supporting_channels} supporting channels ({reasons_text})."
                )
            description = (
                f"Observed metadata feature {feature}={value}: {k}/{n} successful "
                f"videos, {supporting_channels} supporting channels, "
                f"pattern support={'NULL' if pattern_support_value is None else pattern_support_value}."
            )
            patterns.append(
                StatisticalPattern(
                    claim_id=f"pattern_claim_{index}",
                    claim_type="statistical_pattern",
                    claim_kind="metadata_pattern",
                    statement=statement,
                    evidence_ids=evidence_ids,
                    bindings=bindings,
                    grounding_status="verified" if confirmed or status == "insufficient_data" else "unverified_claim",
                    grounding_validity=1.0,
                    confidence=pattern_support_value,
                    confidence_qualitative=(
                        "high"
                        if pattern_support_value is not None and pattern_support_value >= 0.75
                        else "medium"
                        if pattern_support_value is not None and pattern_support_value >= 0.5
                        else "low"
                    ),
                    limitations=list(limitations[:3]),
                    pattern_id=pattern_id,
                    feature=feature,  # type: ignore[arg-type]
                    description=description,
                    status=status,
                    n=n,
                    k=k,
                    supporting_channels=supporting_channels,
                    supporting_channel_ids=list(item["supporting_channel_ids"]),
                    supporting_video_ids=list(item["supporting_video_ids"]),
                    group_rate=group_rate,
                    baseline_rate=baseline_rate,
                    lift=lift,
                    pattern_support=pattern_support_value,
                    reasons=list(support.reasons),
                )
            )
            pattern_evidence.append(
                EvidenceReference(
                    evidence_id=evidence_id,
                    evidence_type="pattern_metric",
                    source=f"metadata_intelligence/{pattern_id}",
                    value=value_payload,
                    unit=None,
                    video_ids=list(item["supporting_video_ids"]),
                    snapshot_ids=[],
                    metadata={
                        "feature": feature,
                        "value": value,
                        "n": n,
                        "k": k,
                        "group_rate": group_rate,
                        "baseline_rate": baseline_rate,
                        "lift": lift,
                        "pattern_support": pattern_support_value,
                        "supporting_channels": supporting_channels,
                        "effect_strength": _round(item["effect_strength"]),
                    },
                )
            )

        metadata_summary_value = {
            "title_metrics": title_metrics,
            "video_metrics": video_metrics,
            "channel_metrics": channel_metrics,
            "success": success_info,
            "limitations": limitations,
        }
        summary_reference = EvidenceReference(
            evidence_id="metadata_summary",
            evidence_type="metadata_summary",
            source="metadata_intelligence/summary",
            value={
                "known_title_count": title_metrics["known_count"],
                "missing_title_count": title_metrics["missing_count"],
                "independent_channels": channel_metrics["independent_channels"],
                "successful_videos": success_info["successful_videos"],
                "other_videos": success_info["other_videos"],
                "unknown_success_videos": success_info["unknown_success_videos"],
                "total_videos": success_info["total_videos"],
                "format_distribution": video_metrics["format_distribution"],
                "duration_distribution": video_metrics["duration_distribution"],
                "language_distribution": video_metrics["language_distribution"],
            },
            unit=None,
            video_ids=sorted(str(sample.get("video_id")) for sample in samples),
            snapshot_ids=[],
            metadata={"title_metrics": title_metrics, "video_metrics": video_metrics},
        )
        distributions_reference = EvidenceReference(
            evidence_id="metadata_distributions",
            evidence_type="metadata_distribution",
            source="metadata_intelligence/distributions",
            value={
                "format_distribution": video_metrics["format_distribution"],
                "duration_distribution": video_metrics["duration_distribution"],
                "language_distribution": video_metrics["language_distribution"],
                "category_distribution": video_metrics["category_distribution"],
                "channel_cadence_distribution": video_metrics[
                    "channel_cadence_distribution"
                ],
                "title_angle_distribution": title_metrics["angle_distribution"],
            },
            unit=None,
            video_ids=sorted(str(sample.get("video_id")) for sample in samples),
            snapshot_ids=[],
            metadata={},
        )

        if len(samples) < 5:
            limitations.append(
                "Fewer than five evaluated videos: no confirmed metadata pattern can be reported."
            )
        if channel_metrics["independent_channels"] < 2:
            limitations.append(
                "Fewer than two independent channels: cross-channel category patterns "
                "cannot be confirmed."
            )
        if len(duration_distribution) == 0:
            limitations.append("Duration metadata is unavailable for all samples.")
        if title_metrics["missing_count"]:
            limitations.append(
                f"Titles are unavailable for {title_metrics['missing_count']} of "
                f"{len(samples)} videos."
            )

        unverifiable_attributes = [
            {"attribute": "audience", "reason": "not_measured_from_metadata"},
            {"attribute": "mechanic", "reason": "not_observable_from_metadata"},
            {"attribute": "plot", "reason": "not_available_without_content"},
            {"attribute": "editing", "reason": "not_available_without_content"},
            {"attribute": "visual_mechanics", "reason": "not_available_without_content"},
            {"attribute": "humor", "reason": "not_available_without_content"},
            {"attribute": "script", "reason": "not_available_without_content"},
            {"attribute": "production_process", "reason": "not_available_without_content"},
        ]
        return MetadataIntelligenceResult(
            patterns=patterns,
            evidence=[summary_reference, distributions_reference] + pattern_evidence,
            title_metrics=title_metrics,
            video_metrics=video_metrics,
            channel_metrics=channel_metrics,
            success=success_info,
            limitations=limitations,
            unverifiable_attributes=unverifiable_attributes,
            audience_fit=None,
        )


def analyze_metadata(bundle: EvidenceBundle) -> MetadataIntelligenceResult:
    return MetadataIntelligence().analyze(bundle)

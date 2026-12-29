"""Deterministic text/content signals for metadata and optional transcripts.

These are transparent lexical/structural heuristics, not semantic truth or a
probability of success. Missing transcripts produce no signals at all.
"""
from __future__ import annotations

import re
from collections.abc import Mapping, Sequence

QUESTION_WORDS = re.compile(
    r"\b(who|what|why|how|when|where|which|кто|что|почему|зачем|как|когда|где|какой|какая|какие|каков)\b",
    re.IGNORECASE,
)
CURIOSITY_RE = re.compile(
    r"(\?|\b(secret|truth|hidden|mystery|what if|shocking|unbelievable|revealed)\b|"
    r"секрет|правд|скрыт|тайн|почему|что если|шок|невероят|раскры)",
    re.IGNORECASE,
)
CONFLICT_RE = re.compile(
    r"(\b(vs|versus|but|however|mistake|problem|myth|wrong|against|conflict|confrontation|twist|obstacle)\b|"
    r"против|\bили\b|но\b|ошибк|проблем|миф|обман|конфликт|спор|противореч)",
    re.IGNORECASE,
)
EMOTION_RE = re.compile(
    r"\b(shocking|amazing|insane|unbelievable|fear|warning|terrifying|awesome)\b|"
    r"шок|ужас|восторг|сенсац|трагед|удивит|возму|страх|опасн",
    re.IGNORECASE,
)
HOW_TO_RE = re.compile(r"^(\s*(how to|как\s+))", re.IGNORECASE)
LIST_RE = re.compile(
    r"(\btop\s*\d+|\b\d+\s+(ways|tips|reasons|mistakes|facts|secrets|steps)\b|"
    r"^\s*\d+[\).\s]|топ\s*\d+|^\s*\d+\s+(способ|совет|причин|ошиб|факт|секрет|шаг))",
    re.IGNORECASE,
)
DIRECT_ADDRESS_RE = re.compile(
    r"\b(you|your|ты|вы|ваш|твой|тебя|тебе)\b", re.IGNORECASE
)
SUPERLATIVE_RE = re.compile(
    r"\b(best|worst|biggest|never|always|first|only|ultimate)\b|"
    r"самый|лучший|худший|всегда|никогда|первый|единственн",
    re.IGNORECASE,
)
CTA_RE = re.compile(
    r"\b(subscribe|like|comment|share)\b|подпис|лайк|коммент|подел",
    re.IGNORECASE,
)
TIMESTAMP_RE = re.compile(r"\b\d{1,2}:\d{2}\b")
HASHTAG_RE = re.compile(r"#[^\s#]+")
URL_RE = re.compile(r"https?://\S+", re.IGNORECASE)
RESOLUTION_RE = re.compile(
    r"\b(finally|in the end|at last|result|therefore|resolution)\b|"
    r"в итоге|в конце|наконец|развязк|в результате|поэтому",
    re.IGNORECASE,
)
FIRST_PERSON_RE = re.compile(r"\b(i|me|my|we|our|я|меня|мой|мы|наш)\b", re.IGNORECASE)


def _rate(count: int, total: int) -> float:
    return round(count / total, 6) if total else 0.0


def content_metadata_signals(
    title: str | None,
    description: str | None,
    tags: Sequence[object] | None,
    category_id: str | None,
) -> dict[str, object]:
    signals: dict[str, object] = {}
    if isinstance(title, str):
        text = title.strip()
        signals["title_question_hook"] = bool(
            "?" in text or QUESTION_WORDS.search(text)
        )
        signals["title_curiosity_gap"] = bool(CURIOSITY_RE.search(text))
        signals["title_conflict"] = bool(CONFLICT_RE.search(text))
        signals["title_emotional_trigger"] = bool(EMOTION_RE.search(text))
        signals["title_how_to"] = bool(HOW_TO_RE.search(text))
        signals["title_list_format"] = bool(LIST_RE.search(text))
        signals["title_personal_address"] = bool(DIRECT_ADDRESS_RE.search(text))
        signals["title_superlative"] = bool(SUPERLATIVE_RE.search(text))
    if isinstance(description, str):
        signals["description_has_timestamps"] = bool(TIMESTAMP_RE.search(description))
        signals["description_has_links"] = bool(URL_RE.search(description))
        signals["description_has_hashtags"] = bool(HASHTAG_RE.search(description))
        signals["description_has_cta"] = bool(CTA_RE.search(description))
        signals["description_curiosity_cues"] = bool(CURIOSITY_RE.search(description))
    if tags is not None:
        signals["has_tags"] = len(list(tags)) > 0
    if category_id is not None:
        signals["has_category"] = bool(str(category_id).strip())
    return signals


def _segments_text(segments: object) -> list[Mapping[str, object]]:
    if not isinstance(segments, (list, tuple)):
        return []
    result: list[Mapping[str, object]] = []
    for item in segments:
        if isinstance(item, Mapping):
            result.append(item)
    return result


def transcript_signals(
    text: str,
    segments: object = None,
) -> dict[str, object]:
    """Extract structural/lexical signals from an available transcript only."""

    if not isinstance(text, str) or not text.strip():
        return {}
    cleaned = " ".join(text.split())
    words = re.findall(r"[^\W_]+", cleaned, flags=re.UNICODE)
    word_count = len(words)
    if word_count == 0:
        return {}
    lowered = cleaned.lower()
    first_words = words[: min(25, word_count)]
    opening = " ".join(first_words).lower()
    tail_words = words[max(0, int(word_count * 0.75)) :]
    tail = " ".join(tail_words).lower()
    questions = cleaned.count("?")
    segment_rows = _segments_text(segments)
    timed = False
    hook_words = None
    total_duration = 0.0
    if segment_rows:
        durations: list[float] = []
        for item in segment_rows:
            start = item.get("start")
            end = item.get("end")
            if isinstance(start, (int, float)) and isinstance(end, (int, float)):
                durations.append(max(0.0, float(end) - float(start)))
        if durations and sum(durations) > 0:
            timed = True
            total_duration = sum(durations)
            hook_text_parts: list[str] = []
            for item in segment_rows:
                start = item.get("start")
                if isinstance(start, (int, float)) and float(start) <= 30.0:
                    value = item.get("text")
                    if isinstance(value, str):
                        hook_text_parts.append(value)
            hook_text = " ".join(hook_text_parts)
            hook_words = len(re.findall(r"[^\W_]+", hook_text, flags=re.UNICODE))

    signals: dict[str, object] = {
        "transcript_word_count": word_count,
        "transcript_question_density": round(questions / word_count * 1000.0, 4),
        "transcript_opens_with_question": bool(
            "?" in " ".join(words[:15]) or QUESTION_WORDS.match(" ".join(first_words[:3]))
        ),
        "transcript_hook_curiosity": bool(CURIOSITY_RE.search(opening)),
        "transcript_hook_direct_address": bool(DIRECT_ADDRESS_RE.search(opening)),
        "transcript_has_conflict_markers": bool(CONFLICT_RE.search(cleaned)),
        "transcript_has_emotional_markers": bool(EMOTION_RE.search(cleaned)),
        "transcript_has_resolution_near_end": bool(RESOLUTION_RE.search(tail)),
        "transcript_uses_first_person": bool(FIRST_PERSON_RE.search(cleaned)),
        "transcript_uses_direct_address": bool(DIRECT_ADDRESS_RE.search(cleaned)),
        "transcript_has_cta": bool(CTA_RE.search(cleaned)),
        "transcript_timed": timed,
    }
    if timed and hook_words is not None:
        signals["transcript_hook_words"] = hook_words
        signals["transcript_hook_speech_rate_wpm"] = round(
            hook_words / max(1.0, total_duration / 60.0), 3
        )
    return signals


__all__ = ["content_metadata_signals", "transcript_signals"]

from __future__ import annotations

import hashlib
import re
import unicodedata
from collections.abc import Iterable
from typing import Any

from discovery.ai.contracts import (
    Concept,
    SimilarityMatch,
    SimilarityWarning,
)
from discovery.ai.multi_source import tokenize_text

DEFAULT_ORIGINALITY_THRESHOLD = 0.30
MIN_CORPUS_SIZE = 5
DEFAULT_NGRAM_SIZE = 2


def normalize_for_similarity(value: object) -> str:
    if not isinstance(value, str):
        return ""
    normalized = unicodedata.normalize("NFKC", value).casefold()
    normalized = re.sub(r"\s+", " ", normalized)
    return normalized.strip()


def _token_sequence(text: str) -> list[str]:
    # Reuse Unicode/CJK-aware tokenizer semantics while retaining token order
    # for n-gram construction.
    normalized = normalize_for_similarity(text)
    if not normalized:
        return []
    tokens = re.findall(r"[^\W_]+", normalized, re.UNICODE)
    result: list[str] = []
    cjk_re = re.compile(r"[\u3040-\u30ff\u3400-\u4dbf\u4e00-\u9fff\uac00-\ud7af]")
    for token in tokens:
        if cjk_re.search(token):
            if len(token) == 1:
                result.append(token)
            else:
                result.extend(
                    token[index:index + 2] for index in range(len(token) - 1)
                )
        else:
            result.append(token)
    return result


def ngrams(text: object, n: int = DEFAULT_NGRAM_SIZE) -> set[str]:
    if not isinstance(text, str) or not text.strip():
        return set()
    normalized = normalize_for_similarity(text)
    if not normalized:
        return set()
    tokens = _token_sequence(text)
    if not tokens:
        # Fallback to character n-grams for scripts without word tokens.
        compact = "".join(normalized.split())
        if len(compact) < n:
            return {compact} if compact else set()
        return {compact[index:index + n] for index in range(len(compact) - n + 1)}
    if len(tokens) == 1:
        return set(tokens)
    size = max(1, int(n))
    return {
        " ".join(tokens[index:index + size])
        for index in range(len(tokens) - size + 1)
    }


def ngram_jaccard(left: object, right: object, n: int = DEFAULT_NGRAM_SIZE) -> float:
    a = ngrams(left, n)
    b = ngrams(right, n)
    if not a or not b:
        return 0.0
    return len(a & b) / len(a | b)


def ngram_containment(left: object, right: object, n: int = DEFAULT_NGRAM_SIZE) -> float:
    a = ngrams(left, n)
    b = ngrams(right, n)
    if not a or not b:
        return 0.0
    return len(a & b) / min(len(a), len(b))


def _concept_text(concept: Concept | dict[str, Any] | str) -> str:
    if isinstance(concept, str):
        return concept
    if isinstance(concept, Concept):
        parts = [
            concept.name,
            concept.format_description,
            concept.core_mechanic,
            concept.differentiation or "",
            " ".join(axis.description for axis in concept.differentiation_axes),
        ]
        return " ".join(part for part in parts if part)
    if isinstance(concept, dict):
        parts = [
            concept.get("name"),
            concept.get("format_description"),
            concept.get("core_mechanic"),
            concept.get("differentiation"),
        ]
        axes = concept.get("differentiation_axes") or []
        if isinstance(axes, list):
            for axis in axes:
                if isinstance(axis, dict) and axis.get("description"):
                    parts.append(axis["description"])
        return " ".join(str(part) for part in parts if part)
    return str(concept)


def _source_entries(
    source_titles: Iterable[object],
) -> list[tuple[str, str]]:
    entries: list[tuple[str, str]] = []
    for index, item in enumerate(source_titles):
        if isinstance(item, dict):
            title = item.get("title")
            video_id = item.get("video_id") or item.get("source_id") or f"source_{index}"
        elif isinstance(item, (tuple, list)) and len(item) >= 2:
            video_id, title = item[0], item[1]
        elif isinstance(item, str):
            video_id, title = f"source_{index}", item
        else:
            continue
        if isinstance(title, str) and title.strip():
            entries.append((str(video_id), title))
    return entries


def _existing_entries(
    existing_concepts: Iterable[object], *, exclude_key: str | None = None
) -> list[tuple[str, str]]:
    entries: list[tuple[str, str]] = []
    for index, item in enumerate(existing_concepts):
        if isinstance(item, dict):
            key = item.get("concept_key") or f"concept_{index}"
            if exclude_key is not None and str(key) == exclude_key:
                continue
            text = _concept_text(item)
        elif isinstance(item, Concept):
            key = item.concept_key
            if exclude_key is not None and key == exclude_key:
                continue
            text = _concept_text(item)
        elif isinstance(item, str):
            key = f"concept_{index}"
            text = item
        else:
            continue
        if text.strip():
            entries.append((f"concept:{key}", text))
    return entries


class OriginalityGuard:
    """Textual similarity warning guard (not a legal/originality guarantee)."""

    def __init__(
        self,
        *,
        threshold: float = DEFAULT_ORIGINALITY_THRESHOLD,
        min_corpus_size: int = MIN_CORPUS_SIZE,
        ngram_size: int = DEFAULT_NGRAM_SIZE,
    ) -> None:
        if isinstance(threshold, bool) or not isinstance(threshold, (int, float)):
            raise ValueError("threshold must be a number in [0, 1]")
        if not 0.0 <= float(threshold) <= 1.0:
            raise ValueError("threshold must be in [0, 1]")
        if isinstance(min_corpus_size, bool) or not isinstance(min_corpus_size, int) or min_corpus_size < 1:
            raise ValueError("min_corpus_size must be a positive integer")
        if isinstance(ngram_size, bool) or not isinstance(ngram_size, int) or ngram_size < 1:
            raise ValueError("ngram_size must be a positive integer")
        self.threshold = float(threshold)
        self.min_corpus_size = int(min_corpus_size)
        self.ngram_size = int(ngram_size)

    def check(
        self,
        concept: Concept | dict[str, Any] | str,
        *,
        source_titles: Iterable[object] = (),
        existing_concepts: Iterable[object] = (),
        exclude_concept_key: str | None = None,
    ) -> SimilarityWarning:
        concept_text = _concept_text(concept)
        concept_ngrams = ngrams(concept_text, self.ngram_size)
        title_entries = _source_entries(source_titles)
        concept_entries = _existing_entries(
            existing_concepts, exclude_key=exclude_concept_key
        )
        corpus_entries = title_entries + concept_entries
        corpus_size = len(corpus_entries)
        notes = [
            "This is only a textual similarity warning; it does not guarantee "
            "legal or conceptual originality.",
            "A different title does not prove an original concept, and a similar "
            "title/phrase does not by itself prove copying.",
        ]
        corpus_hash = hashlib.sha256(
            "\x1e".join(
                f"{identifier}\x1f{text}" for identifier, text in sorted(corpus_entries)
            ).encode("utf-8")
        ).hexdigest()
        if corpus_size < self.min_corpus_size:
            notes.append(
                f"insufficient_corpus_size:{corpus_size}<{self.min_corpus_size}"
            )
            warning_hash = hashlib.sha256(
                f"{concept_text}|{corpus_hash}|{self.threshold}".encode("utf-8")
            ).hexdigest()
            return SimilarityWarning(
                flagged=False,
                requires_manual_review=False,
                corpus_size=corpus_size,
                corpus_hash=corpus_hash,
                warning_hash=warning_hash,
                threshold=self.threshold,
                matches=[],
                notes=notes,
            )

        matches: list[SimilarityMatch] = []
        if concept_ngrams:
            for identifier, text in corpus_entries:
                other = ngrams(text, self.ngram_size)
                if not other:
                    continue
                jaccard = len(concept_ngrams & other) / len(concept_ngrams | other)
                containment = len(concept_ngrams & other) / min(
                    len(concept_ngrams), len(other)
                )
                overlap_ratio = max(jaccard, containment)
                if overlap_ratio >= self.threshold:
                    matches.append(
                        SimilarityMatch(
                            source_video_id=identifier,
                            overlap_ratio=round(min(1.0, overlap_ratio), 6),
                            matched_ngrams=sorted(concept_ngrams & other)[:30],
                        )
                    )
        matches.sort(key=lambda item: (-item.overlap_ratio, item.source_video_id))
        matches = matches[:30]
        flagged = bool(matches)
        if flagged:
            notes.append(
                "Similarity threshold reached; manual review of textual overlap "
                "is required."
            )
        warning_hash = hashlib.sha256(
            (
                f"{concept_text}|{corpus_hash}|{self.threshold}|"
                + ",".join(match.source_video_id for match in matches)
            ).encode("utf-8")
        ).hexdigest()
        return SimilarityWarning(
            flagged=flagged,
            requires_manual_review=flagged,
            corpus_size=corpus_size,
            corpus_hash=corpus_hash,
            warning_hash=warning_hash,
            threshold=self.threshold,
            matches=matches,
            notes=notes,
        )

    def check_concept(
        self,
        concept: Concept,
        *,
        source_titles: Iterable[object] = (),
        existing_concepts: Iterable[object] = (),
    ) -> SimilarityWarning:
        return self.check(
            concept,
            source_titles=source_titles,
            existing_concepts=existing_concepts,
            exclude_concept_key=concept.concept_key,
        )


def guard_originality(
    concept: Concept | dict[str, Any] | str,
    *,
    source_titles: Iterable[object] = (),
    existing_concepts: Iterable[object] = (),
    threshold: float = DEFAULT_ORIGINALITY_THRESHOLD,
    min_corpus_size: int = MIN_CORPUS_SIZE,
) -> SimilarityWarning:
    return OriginalityGuard(
        threshold=threshold, min_corpus_size=min_corpus_size
    ).check(
        concept, source_titles=source_titles, existing_concepts=existing_concepts
    )

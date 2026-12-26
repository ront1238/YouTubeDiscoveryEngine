from __future__ import annotations

import hashlib
from collections import Counter, defaultdict
from itertools import combinations

from discovery.trends.config import TrendConfig
from discovery.trends.types import (
    MemberEvidence,
    PairEvidence,
    TrendGroupCandidate,
    TrendVideo,
)


def score_pair(first: TrendVideo, second: TrendVideo, config: TrendConfig) -> PairEvidence:
    """Similarity evidence for two videos from metadata features only.

    A single shared unigram is never sufficient: the title signal needs at least
    ``min_title_signal_units`` (two unigrams or one two-word phrase), or a tag
    signal (two shared tags / one tag plus a shared title term). Category, format,
    language and duration are only supporting bonuses and never create an edge on
    their own.
    """

    shared_unigrams = first.title_features.unigrams & second.title_features.unigrams
    shared_phrases = first.title_features.phrases & second.title_features.phrases
    shared_tags = first.tags & second.tags

    title_units = float(len(shared_unigrams) + 2 * len(shared_phrases))
    title_signal = title_units >= config.min_title_signal_units
    title_term_count = len(shared_unigrams) + len(shared_phrases)
    tag_signal = len(shared_tags) >= config.min_shared_tags_for_signal or (
        len(shared_tags) >= 1 and title_term_count >= 1
    )
    semantic = title_signal or tag_signal
    if title_signal and tag_signal:
        semantic_signal = "title+tags"
    elif title_signal:
        semantic_signal = "title"
    elif tag_signal:
        semantic_signal = "tags"
    else:
        semantic_signal = None

    category_match = bool(
        first.category_id
        and second.category_id
        and first.category_id == second.category_id
    )
    format_match = bool(
        first.format
        and second.format
        and first.format != "unknown"
        and first.format == second.format
    )
    language_match = bool(
        first.language and second.language and first.language == second.language
    )
    duration_match = False
    if (
        first.duration_seconds is not None
        and second.duration_seconds is not None
        and first.duration_seconds > 0
        and second.duration_seconds > 0
    ):
        largest = max(first.duration_seconds, second.duration_seconds)
        duration_match = (
            abs(first.duration_seconds - second.duration_seconds) / largest
            <= config.duration_tolerance_ratio
        )

    score = 0.0
    if shared_unigrams:
        score += config.keyword_weight * len(shared_unigrams)
    if shared_phrases:
        score += config.phrase_weight * len(shared_phrases)
    if shared_tags:
        score += config.tag_weight * len(shared_tags)
    if semantic:
        if category_match:
            score += config.category_bonus
        if format_match:
            score += config.format_bonus
        if language_match:
            score += config.language_bonus
        if duration_match:
            score += config.duration_bonus

    accepted = semantic and score + 1e-9 >= config.min_edge_score
    return PairEvidence(
        accepted=bool(accepted),
        score=round(score, 4),
        shared_unigrams=tuple(sorted(shared_unigrams)),
        shared_phrases=tuple(sorted(shared_phrases)),
        shared_tags=tuple(sorted(shared_tags)),
        title_signal_units=title_units,
        semantic_signal=semantic_signal,
        category_match=category_match,
        format_match=format_match,
        language_match=language_match,
        duration_match=duration_match,
    )


def _pair_signals(evidence: PairEvidence) -> set[str]:
    signals: set[str] = set()
    if evidence.shared_unigrams or evidence.shared_phrases:
        signals.add("title_keywords")
    if evidence.shared_tags:
        signals.add("tags")
    if evidence.category_match:
        signals.add("category")
    if evidence.format_match:
        signals.add("format")
    if evidence.language_match:
        signals.add("language")
    if evidence.duration_match:
        signals.add("duration")
    return signals


def _group_identity(
    members: tuple[TrendVideo, ...], config: TrendConfig
) -> tuple[str, str, tuple[str, ...]]:
    weights: dict[str, float] = defaultdict(float)
    document_counts: Counter[str] = Counter()
    for video in members:
        terms: set[str] = set()
        for phrase in video.title_features.phrases:
            weights[phrase] += config.phrase_weight
            terms.add(phrase)
        for unigram in video.title_features.unigrams:
            weights[unigram] += config.keyword_weight
            terms.add(unigram)
        for tag in video.tags:
            weights[tag] += config.tag_weight
            terms.add(tag)
        for term in terms:
            document_counts[term] += 1

    shared_terms = [term for term, count in document_counts.items() if count >= 2]
    ranked = sorted(shared_terms, key=lambda term: (-weights[term], term))[
        : config.signature_terms
    ]
    if ranked:
        key_source = "|".join(ranked)
        key = hashlib.sha256(key_source.encode("utf-8")).hexdigest()[:32]
        label = " / ".join(ranked[:3])
    else:
        key_source = "|".join(sorted(video.video_id for video in members))
        key = hashlib.sha256(key_source.encode("utf-8")).hexdigest()[:32]
        label = f"Theme {key[:8]}"
    return key, label, tuple(ranked)


def build_groups(
    videos: list[TrendVideo], config: TrendConfig
) -> list[TrendGroupCandidate]:
    """Build connected thematic groups from accepted pairwise metadata edges."""

    count = len(videos)
    if count < config.min_videos_per_trend:
        return []

    # Candidate pairs only need to be checked when they share a keyword/term/tag.
    buckets: dict[tuple[str, str], list[int]] = defaultdict(list)
    for index, video in enumerate(videos):
        for unigram in video.title_features.unigrams:
            buckets[("k", unigram)].append(index)
        for phrase in video.title_features.phrases:
            buckets[("k", phrase)].append(index)
        for tag in video.tags:
            buckets[("t", tag)].append(index)

    candidate_pairs: set[tuple[int, int]] = set()
    for indices in buckets.values():
        if len(indices) < 2:
            continue
        for first, second in combinations(indices, 2):
            candidate_pairs.add((first, second))

    parent = list(range(count))

    def find(node: int) -> int:
        while parent[node] != node:
            parent[node] = parent[parent[node]]
            node = parent[node]
        return node

    def union(first: int, second: int) -> None:
        root_first, root_second = find(first), find(second)
        if root_first != root_second:
            if root_first < root_second:
                parent[root_second] = root_first
            else:
                parent[root_first] = root_second

    accepted_edges: dict[tuple[int, int], PairEvidence] = {}
    for first_index, second_index in sorted(candidate_pairs):
        evidence = score_pair(videos[first_index], videos[second_index], config)
        if evidence.accepted:
            accepted_edges[(first_index, second_index)] = evidence
            union(first_index, second_index)

    components: dict[int, list[int]] = defaultdict(list)
    for index in range(count):
        components[find(index)].append(index)

    components_edges: dict[int, list[tuple[int, int, PairEvidence]]] = defaultdict(list)
    for (first_index, second_index), evidence in accepted_edges.items():
        components_edges[find(first_index)].append((first_index, second_index, evidence))

    groups: list[TrendGroupCandidate] = []
    used_keys: set[str] = set()
    for root, indices in components.items():
        if len(indices) < config.min_videos_per_trend:
            continue
        members = tuple(sorted((videos[index] for index in indices), key=lambda v: v.video_id))
        if len({member.channel_id for member in members}) < config.min_channels_per_trend:
            continue

        key, label, signature = _group_identity(members, config)
        if key in used_keys:
            key = hashlib.sha256(
                f"{key}|" + "|".join(member.video_id for member in members).encode("utf-8")
            ).hexdigest()[:32]
        used_keys.add(key)

        keywords_by_index: dict[int, set[str]] = defaultdict(set)
        tags_by_index: dict[int, set[str]] = defaultdict(set)
        signals_by_index: dict[int, set[str]] = defaultdict(set)
        similarity_by_index: dict[int, float] = defaultdict(float)
        for first_index, second_index, evidence in components_edges[root]:
            for index in (first_index, second_index):
                keywords_by_index[index].update(evidence.shared_phrases)
                keywords_by_index[index].update(evidence.shared_unigrams)
                tags_by_index[index].update(evidence.shared_tags)
                signals_by_index[index].update(_pair_signals(evidence))
                similarity_by_index[index] = max(
                    similarity_by_index[index], evidence.score
                )

        evidence_by_video = {
            videos[index].video_id: MemberEvidence(
                matched_keywords=tuple(
                    sorted(keywords_by_index[index], key=lambda term: (-len(term), term))
                ),
                matched_tags=tuple(sorted(tags_by_index[index])),
                matched_signals=tuple(sorted(signals_by_index[index])),
                similarity_score=round(similarity_by_index[index], 4),
            )
            for index in indices
        }
        groups.append(
            TrendGroupCandidate(
                members=members,
                evidence=evidence_by_video,
                trend_key=key,
                label=label,
                signature_terms=signature,
            )
        )

    groups.sort(key=lambda group: group.trend_key)
    return groups

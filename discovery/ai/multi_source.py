from __future__ import annotations

import hashlib
import re
import unicodedata
from collections import defaultdict
from typing import Any, Iterable

from discovery.ai.contracts import (
    DEFAULT_MULTI_SOURCE_TARGET_CLUSTERS,
    DEFAULT_MULTI_SOURCE_THRESHOLDS,
    MultiSourceCluster,
    MultiSourcePair,
    MultiSourceResult,
    MultiSourceSource,
)

MULTI_SOURCE_JACCARD_THRESHOLD = DEFAULT_MULTI_SOURCE_THRESHOLDS["same_jaccard"]
MULTI_SOURCE_CONTAINMENT_THRESHOLD = DEFAULT_MULTI_SOURCE_THRESHOLDS[
    "same_containment"
]
MULTI_SOURCE_TARGET_CLUSTERS = DEFAULT_MULTI_SOURCE_TARGET_CLUSTERS

_WORD_RE = re.compile(r"[^\W_]+(?:['’\-][^\W_]+)?", re.UNICODE)
_CJK_RE = re.compile(r"[\u3040-\u30ff\u3400-\u4dbf\u4e00-\u9fff\uac00-\ud7af]")


def tokenize_text(text: object) -> set[str]:
    """Unicode-aware token set with CJK character bigrams.

    NFKC normalization and casefolding are applied first. CJK runs are split
    into character bigrams (plus a unigram for single characters) so languages
    without spaces remain comparable.
    """

    if not isinstance(text, str) or not text.strip():
        return set()
    normalized = unicodedata.normalize("NFKC", text).casefold()
    tokens: set[str] = set()
    for match in _WORD_RE.finditer(normalized):
        word = match.group(0).strip("'-")
        if not word:
            continue
        if _CJK_RE.search(word):
            for segment in re.findall(
                r"[\u3040-\u30ff\u3400-\u4dbf\u4e00-\u9fff\uac00-\ud7af]+|[^\u3040-\u30ff\u3400-\u4dbf\u4e00-\u9fff\uac00-\ud7af]+",
                word,
            ):
                if not _CJK_RE.search(segment):
                    cleaned = segment.strip("'-")
                    if cleaned:
                        tokens.add(cleaned)
                    continue
                chars = list(segment)
                if len(chars) == 1:
                    tokens.add(chars[0])
                else:
                    tokens.update(
                        chars[index] + chars[index + 1]
                        for index in range(len(chars) - 1)
                    )
        else:
            tokens.add(word)
    return tokens


def jaccard_similarity(left: Iterable[str], right: Iterable[str]) -> float:
    a = set(left)
    b = set(right)
    if not a and not b:
        return 0.0
    union = a | b
    if not union:
        return 0.0
    return len(a & b) / len(union)


def containment_similarity(left: Iterable[str], right: Iterable[str]) -> float:
    a = set(left)
    b = set(right)
    if not a or not b:
        return 0.0
    return len(a & b) / min(len(a), len(b))


class UnionFind:
    def __init__(self, items: Iterable[str]) -> None:
        self.parent: dict[str, str] = {item: item for item in items}

    def find(self, item: str) -> str:
        root = item
        while self.parent[root] != root:
            root = self.parent[root]
        while self.parent[item] != item:
            parent = self.parent[item]
            self.parent[item] = root
            item = parent
        return root

    def union(self, left: str, right: str) -> bool:
        root_left = self.find(left)
        root_right = self.find(right)
        if root_left == root_right:
            return False
        if root_left < root_right:
            self.parent[root_right] = root_left
        else:
            self.parent[root_left] = root_right
        return True


def _get(pattern: object, name: str, default: object = None) -> object:
    if isinstance(pattern, dict):
        return pattern.get(name, default)
    return getattr(pattern, name, default)


def _pattern_text(pattern: object) -> str:
    parts: list[str] = []
    for field_name in ("feature", "description", "statement", "claim_kind"):
        value = _get(pattern, field_name)
        if isinstance(value, str) and value.strip():
            parts.append(value.replace("_", " "))
    reasons = _get(pattern, "reasons")
    if isinstance(reasons, list):
        parts.extend(str(item) for item in reasons if item)
    return " ".join(parts)


def _channel_info(pattern: object) -> tuple[int, str]:
    raw_ids = _get(pattern, "supporting_channel_ids", None)
    channel_ids: list[str] = []
    if isinstance(raw_ids, (list, tuple, set)):
        channel_ids = sorted({str(item) for item in raw_ids if item})
    if channel_ids:
        digest = hashlib.sha256("\x1f".join(channel_ids).encode("utf-8")).hexdigest()
        return len(channel_ids), digest
    supporting = _get(pattern, "supporting_channels", 0)
    count = int(supporting) if isinstance(supporting, int) and not isinstance(supporting, bool) and supporting > 0 else 0
    digest = hashlib.sha256(
        f"channel_ids_unavailable:count={count}".encode("utf-8")
    ).hexdigest()
    return count, digest


class MultiSourcePatternDiscovery:
    """Deterministic Union-Find clustering of pattern sources at fixed thresholds."""

    def __init__(
        self,
        *,
        jaccard_threshold: float = MULTI_SOURCE_JACCARD_THRESHOLD,
        containment_threshold: float = MULTI_SOURCE_CONTAINMENT_THRESHOLD,
        target_clusters: int = MULTI_SOURCE_TARGET_CLUSTERS,
    ) -> None:
        if abs(jaccard_threshold - MULTI_SOURCE_JACCARD_THRESHOLD) > 1e-9:
            raise ValueError("Stage 6 fixes same_jaccard threshold at 0.30")
        if abs(containment_threshold - MULTI_SOURCE_CONTAINMENT_THRESHOLD) > 1e-9:
            raise ValueError("Stage 6 fixes same_containment threshold at 0.60")
        if target_clusters != MULTI_SOURCE_TARGET_CLUSTERS:
            raise ValueError("Stage 6 fixes the target cluster count at 5")
        self.jaccard_threshold = jaccard_threshold
        self.containment_threshold = containment_threshold
        self.target_clusters = target_clusters

    def discover(self, patterns: Iterable[object]) -> MultiSourceResult:
        # Deduplicate by pattern_id so duplicates cannot inflate source clusters.
        unique_patterns: dict[str, object] = {}
        input_order: list[str] = []
        for pattern in patterns:
            pattern_id = _get(pattern, "pattern_id")
            if not isinstance(pattern_id, str) or not pattern_id:
                continue
            if pattern_id in unique_patterns:
                continue
            unique_patterns[pattern_id] = pattern
            input_order.append(pattern_id)
        if not unique_patterns:
            return MultiSourceResult(
                thresholds=dict(DEFAULT_MULTI_SOURCE_THRESHOLDS),
                sources=[],
                pairwise=[],
                clusters=[],
                distinct_clusters=None,
                multi_source_synthesis=None,
                reason="no_sources",
            )

        ordered_ids = sorted(unique_patterns)
        token_sets = {
            pattern_id: tokenize_text(_pattern_text(unique_patterns[pattern_id]))
            for pattern_id in ordered_ids
        }
        sources: list[MultiSourceSource] = []
        for pattern_id in ordered_ids:
            channel_count, channel_hash = _channel_info(unique_patterns[pattern_id])
            sources.append(
                MultiSourceSource(
                    pattern_id=pattern_id,
                    channel_ids_count=channel_count,
                    channel_set_hash=channel_hash,
                )
            )

        union_find = UnionFind(ordered_ids)
        pairwise: list[MultiSourcePair] = []
        for left_index, left in enumerate(ordered_ids):
            for right in ordered_ids[left_index + 1:]:
                jaccard = jaccard_similarity(token_sets[left], token_sets[right])
                containment = containment_similarity(token_sets[left], token_sets[right])
                merged = (
                    jaccard >= self.jaccard_threshold
                    or containment >= self.containment_threshold
                )
                reasons: list[str] = []
                if jaccard >= self.jaccard_threshold:
                    reasons.append(f"jaccard>={self.jaccard_threshold:.2f}")
                if containment >= self.containment_threshold:
                    reasons.append(
                        f"containment>={self.containment_threshold:.2f}"
                    )
                if merged:
                    union_find.union(left, right)
                pairwise.append(
                    MultiSourcePair(
                        a=left,
                        b=right,
                        jaccard=round(jaccard, 6),
                        containment=round(containment, 6),
                        merged=merged,
                        reason=", ".join(reasons) if reasons else None,
                    )
                )

        components: dict[str, list[str]] = defaultdict(list)
        for pattern_id in ordered_ids:
            components[union_find.find(pattern_id)].append(pattern_id)
        clusters: list[MultiSourceCluster] = []
        for member_ids in sorted(components.values(), key=lambda ids: ids[0]):
            member_ids = sorted(member_ids)
            cluster_digest = hashlib.sha256(
                "\x1f".join(member_ids).encode("utf-8")
            ).hexdigest()[:12]
            # Unique channels across all patterns in this cluster.
            channel_ids: set[str] = set()
            max_declared = 0
            for pattern_id in member_ids:
                pattern = unique_patterns[pattern_id]
                raw_ids = _get(pattern, "supporting_channel_ids", None)
                if isinstance(raw_ids, (list, tuple, set)):
                    channel_ids.update(str(item) for item in raw_ids if item)
                supporting = _get(pattern, "supporting_channels", 0)
                if isinstance(supporting, int) and not isinstance(supporting, bool):
                    max_declared = max(max_declared, supporting)
                elif (
                    isinstance(pattern, dict)
                    and isinstance(pattern.get("channel_ids_count"), int)
                ):
                    max_declared = max(max_declared, int(pattern["channel_ids_count"]))
            channel_count = len(channel_ids) if channel_ids else max_declared
            clusters.append(
                MultiSourceCluster(
                    cluster_id=f"cluster_{cluster_digest}",
                    pattern_ids=member_ids,
                    channel_ids_count=channel_count,
                )
            )
        distinct_clusters = len(clusters)
        synthesis = max(
            0.0,
            min(
                1.0,
                (distinct_clusters - 1)
                / (MULTI_SOURCE_TARGET_CLUSTERS - 1),
            ),
        )
        return MultiSourceResult(
            thresholds=dict(DEFAULT_MULTI_SOURCE_THRESHOLDS),
            sources=sources,
            pairwise=pairwise,
            clusters=clusters,
            distinct_clusters=distinct_clusters,
            multi_source_synthesis=round(synthesis, 6),
            reason=(
                f"{distinct_clusters} independent pattern cluster(s) found from "
                f"{len(sources)} unique source(s); thresholds fixed at "
                "Jaccard 0.30 and containment 0.60."
            ),
        )

    def explain(self, result: MultiSourceResult) -> dict[str, Any]:
        source_map = {source.pattern_id: source for source in result.sources}
        return {
            "distinct_clusters": result.distinct_clusters,
            "multi_source_target_clusters": result.multi_source_target_clusters,
            "multi_source_synthesis": result.multi_source_synthesis,
            "thresholds": dict(result.thresholds),
            "clusters": [
                {
                    "cluster_id": cluster.cluster_id,
                    "pattern_ids": list(cluster.pattern_ids),
                    "channel_ids_count": cluster.channel_ids_count,
                    "sources": [
                        {
                            "pattern_id": pattern_id,
                            "channel_ids_count": source_map[pattern_id].channel_ids_count,
                            "channel_set_hash": source_map[pattern_id].channel_set_hash,
                        }
                        for pattern_id in cluster.pattern_ids
                        if pattern_id in source_map
                    ],
                }
                for cluster in result.clusters
            ],
            "similarities": [
                {
                    "a": pair.a,
                    "b": pair.b,
                    "jaccard": pair.jaccard,
                    "containment": pair.containment,
                    "merged": pair.merged,
                    "reason": pair.reason,
                }
                for pair in result.pairwise
            ],
            "limitations": [
                "Similarity is computed on pattern text tokens including CJK "
                "character bigrams; it is not semantic embedding similarity.",
                "Merging is deterministic Union-Find at fixed Jaccard 0.30 / "
                "containment 0.60 thresholds.",
                "Cluster count reflects source diversity of patterns, not a "
                "probability of success and not proof of originality.",
                "Duplicate source pattern_ids are ignored to prevent artificial "
                "cluster inflation.",
            ],
        }


def discover_multi_source(patterns: Iterable[object]) -> MultiSourceResult:
    discovery = MultiSourcePatternDiscovery()
    return discovery.discover(patterns)


def explain_multi_source(result: MultiSourceResult) -> dict[str, Any]:
    return MultiSourcePatternDiscovery().explain(result)

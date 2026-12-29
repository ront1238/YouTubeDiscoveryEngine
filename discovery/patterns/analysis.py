"""Stage 8.3 deterministic pattern analysis.

This module compares fast-growing videos with matched control videos using
only the factual, point-in-time features assembled by
:class:`discovery.patterns.dataset.PatternDatasetBuilder`.  It never calls AI,
vision, network or Telegram APIs.

The output is intentionally framed as *evidence quality*, not as a probability
of future success or a causal claim:

* observations describe feature distributions in discovery/holdout/all splits;
* hypotheses are versioned by ``hypothesis_key`` and linked to the previous
  version through ``parent_hypothesis_id``;
* evidence rows point to concrete videos, counterexamples document opposite
  cases and alternative explanations;
* validations record exact/Welch tests, cluster-bootstrap intervals,
  Benjamini-Hochberg correction, holdout replication, sensitivity and channel
  independence checks.

All reads are bounded by ``as_of`` through the dataset builder.  A calculation
is reproducible (fixed random seed and degree of freedom for all inputs) and
idempotent for the same ``run_key``.
"""
from __future__ import annotations

import hashlib
import math
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import datetime

from sqlalchemy import func, select

from discovery.database.models import (
    PatternCounterexample,
    PatternEvidence,
    PatternHypothesis,
    PatternObservation,
    PatternRun,
    PatternSnapshot,
    PatternValidation,
)
from discovery.patterns.dataset import (
    BOOLEAN_FEATURES,
    CATEGORICAL_CANDIDATE_FEATURES,
    FEATURE_DEFINITIONS,
    GROUP_CONTROL,
    GROUP_FAST,
    NUMERIC_FEATURES,
    SPLIT_DISCOVERY,
    SPLIT_HOLDOUT,
    DatasetSample,
    PatternAnalysisConfig,
    PatternDataset,
    PatternDatasetBuilder,
    canonical_json,
)
from discovery.patterns.statistics import (
    benjamini_hochberg,
    cluster_bootstrap_ci,
    fisher_exact_two_sided,
    odds_ratio,
    percentile,
    risk_difference,
    welch_t_test,
)
from discovery.timeutils import to_utc, utc_now

ALGORITHM_VERSION = "stage83-pattern-v1"
PATTERN_ALGORITHM_VERSION = ALGORITHM_VERSION
SPLIT_ALL = "all"

HYPOTHESIS_STATUSES = (
    "preliminary",
    "emerging",
    "supported",
    "weakened",
    "rejected",
    "insufficient_data",
)
RUN_STATUSES = ("completed", "partial", "failed", "insufficient_data")

_VISUAL_FEATURES = frozenset(
    {
        "bright_thumbnail",
        "dark_thumbnail",
        "high_contrast_thumbnail",
        "high_saturation_thumbnail",
        "low_saturation_thumbnail",
        "warm_thumbnail",
        "mean_luma",
        "std_luma",
        "mean_saturation",
        "std_saturation",
        "mean_r",
        "mean_g",
        "mean_b",
        "std_r",
        "std_g",
        "std_b",
        "thumbnail_phash",
    }
)
_TOPIC_FEATURES = frozenset(
    {"has_topic_categories", "topic_categories_count", "tags_count"}
)

FEATURE_LABELS: dict[str, str] = {
    "thumbnail_centered_focus": "центрированная композиция превью",
    "thumbnail_rule_of_thirds_focus": "акцент в зоне третей превью",
    "thumbnail_high_edge_density": "насыщенное деталями/контурами превью",
    "thumbnail_high_colorfulness": "высокая цветность превью",
    "thumbnail_person_region": "область, похожая на человека (skin-tone эвристика)",
    "thumbnail_person_centered": "человеко-подобная область по центру (эвристика)",
    "thumbnail_warm_palette": "тёплая палитра превью",
    "thumbnail_cool_palette": "холодная палитра превью",
    "thumbnail_balanced_composition": "сбалансированная композиция превью",
    "colorfulness": "цветность превью",
    "edge_density": "плотность контуров превью",
    "center_salience": "визуальный акцент в центре превью",
    "skin_tone_share": "доля участков, похожих на человека (эвристика)",
    "center_edge_density": "детализация центра превью",
    "left_edge_density": "детализация левой части превью",
    "right_edge_density": "детализация правой части превью",
    "visual_style_cluster": "визуальный стиль превью",
    "dominant_hue_family": "основная цветовая семья превью",
    "channel_avatar_style_cluster": "визуальный стиль аватарки канала",
    "channel_banner_style_cluster": "визуальный стиль шапки канала",
    "channel_avatar_bright": "светлая аватарка канала",
    "channel_avatar_high_contrast": "контрастная аватарка канала",
    "channel_avatar_high_saturation": "насыщенная аватарка канала",
    "channel_avatar_centered_focus": "центрированная аватарка канала",
    "channel_avatar_warm_palette": "тёплая аватарка канала",
    "channel_avatar_colorful": "цветная аватарка канала",
    "channel_avatar_person_region": "аватарка с человекоподобной областью (эвристика)",
    "channel_banner_bright": "светлая шапка канала",
    "channel_banner_high_contrast": "контрастная шапка канала",
    "channel_banner_high_saturation": "насыщенная шапка канала",
    "channel_banner_centered_focus": "центрированная шапка канала",
    "channel_banner_warm_palette": "тёплая шапка канала",
    "channel_banner_colorful": "цветная шапка канала",
    "channel_banner_person_region": "шапка с человекоподобной областью (эвристика)",
    "channel_branding_hue_consistent": "единая цветовая семья аватарки и шапки",
    "title_question_hook": "вопросный заголовок",
    "title_curiosity_gap": "интригующий заголовок",
    "title_conflict": "конфликт/противопоставление в заголовке",
    "title_emotional_trigger": "эмоциональный триггер в заголовке",
    "title_how_to": "заголовок-инструкция how-to",
    "title_list_format": "списочный формат заголовка",
    "title_personal_address": "обращение к зрителю в заголовке",
    "title_superlative": "превосходная степень/абсолют в заголовке",
    "description_has_timestamps": "таймкоды глав в описании",
    "description_has_links": "ссылки в описании",
    "description_has_hashtags": "хэштеги в описании",
    "description_has_cta": "призыв к действию в описании",
    "description_curiosity_cues": "интрига в описании",
    "transcript_opens_with_question": "транскрипт начинается с вопроса",
    "transcript_hook_curiosity": "крючок-интрига в начале транскрипта",
    "transcript_hook_direct_address": "обращение к зрителю в начале транскрипта",
    "transcript_has_conflict_markers": "конфликт/противопоставление в транскрипте",
    "transcript_has_emotional_markers": "эмоциональные маркеры в транскрипте",
    "transcript_has_resolution_near_end": "развязка ближе к концу транскрипта",
    "transcript_uses_first_person": "личное повествование в транскрипте",
    "transcript_uses_direct_address": "обращение к зрителю в транскрипте",
    "transcript_has_cta": "призыв к действию в транскрипте",
    "transcript_question_density": "плотность вопросов в транскрипте",
    "transcript_word_count": "объём транскрипта",
    "transcript_hook_words": "слов в первые 30 секунд",
    "transcript_hook_speech_rate_wpm": "темп речи в первые 30 секунд",
}


@dataclass(frozen=True, slots=True)
class PatternAnalysisResult:
    """Summary of one persisted pattern-analysis run."""

    run_id: int
    run_key: str
    calculated_at: datetime
    as_of: datetime
    algorithm_version: str
    status: str
    input_fingerprint: str
    parameters: dict[str, object]
    dataset_summary: dict[str, object]
    limitations: list[str]
    hypotheses: list[dict[str, object]]
    hypothesis_ids: list[int]
    observation_ids: list[int]
    evidence_ids: list[int]
    counterexample_ids: list[int]
    validation_ids: list[int]
    snapshot_ids: list[int]
    reused_existing: bool = False

    @property
    def pattern_run_id(self) -> int:
        return self.run_id

    @property
    def rows(self) -> list[dict[str, object]]:
        """Alias used by other Stage engines for persisted result rows."""
        return self.hypotheses

    @property
    def hypotheses_count(self) -> int:
        return len(self.hypotheses)

    @property
    def hypothesis_keys(self) -> list[str]:
        return [str(item.get("hypothesis_key")) for item in self.hypotheses]

    @property
    def observations_count(self) -> int:
        return len(self.observation_ids)

    @property
    def evidence_count(self) -> int:
        return len(self.evidence_ids)

    @property
    def counterexamples_count(self) -> int:
        return len(self.counterexample_ids)

    @property
    def validations_count(self) -> int:
        return len(self.validation_ids)

    @property
    def snapshots_count(self) -> int:
        return len(self.snapshot_ids)

    @property
    def run(self) -> dict[str, object]:
        return {
            "id": self.run_id,
            "run_key": self.run_key,
            "calculated_at": self.calculated_at,
            "as_of": self.as_of,
            "algorithm_version": self.algorithm_version,
            "status": self.status,
            "input_fingerprint": self.input_fingerprint,
            "parameters": self.parameters,
            "dataset_summary": self.dataset_summary,
            "limitations": list(self.limitations),
        }

    def as_dict(self) -> dict[str, object]:
        return _json_safe(
            {
                "run_id": self.run_id,
                "run_key": self.run_key,
                "calculated_at": self.calculated_at.isoformat(),
                "as_of": self.as_of.isoformat(),
                "algorithm_version": self.algorithm_version,
                "status": self.status,
                "input_fingerprint": self.input_fingerprint,
                "parameters": self.parameters,
                "dataset_summary": self.dataset_summary,
                "limitations": list(self.limitations),
                "hypotheses": list(self.hypotheses),
                "hypothesis_ids": list(self.hypothesis_ids),
                "observation_ids": list(self.observation_ids),
                "evidence_ids": list(self.evidence_ids),
                "counterexample_ids": list(self.counterexample_ids),
                "validation_ids": list(self.validation_ids),
                "snapshot_ids": list(self.snapshot_ids),
                "reused_existing": self.reused_existing,
            }
        )  # type: ignore[return-value]


@dataclass(slots=True)
class _FeatureSpec:
    key: str
    feature_name: str
    feature_kind: str
    mechanic_type: str
    name: str
    description: str
    definition: dict[str, object]
    phash_value: str | None = None


def _round(value: object, digits: int = 6) -> float | None:
    if value is None or isinstance(value, bool):
        return None
    if not isinstance(value, (int, float)):
        return None
    number = float(value)
    if not math.isfinite(number):
        return None
    return round(number, digits)


def _clamp(value: float, low: float = 0.0, high: float = 1.0) -> float:
    return max(low, min(high, float(value)))


def _finite_number(value: object) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    number = float(value)
    return number if math.isfinite(number) else None


def _json_safe(value: object) -> object:
    if isinstance(value, datetime):
        return to_utc(value).isoformat()
    if isinstance(value, Mapping):
        return {str(key): _json_safe(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_json_safe(item) for item in value]
    return value


def _iso(value: datetime | None) -> str | None:
    return to_utc(value).isoformat() if value is not None else None


def _mechanic_type(feature_name: str) -> str:
    if feature_name.startswith("channel_"):
        return "channel_branding"
    if feature_name.startswith("transcript_"):
        return "transcript_structure"
    if feature_name.startswith("title_") or feature_name.startswith("description_"):
        return "content_text"
    if feature_name == "thumbnail_phash":
        return "thumbnail_similarity"
    if feature_name in _VISUAL_FEATURES or feature_name in {
        "colorfulness", "edge_density", "center_salience", "skin_tone_share",
        "center_edge_density", "left_edge_density", "right_edge_density",
        "visual_style_cluster", "dominant_hue_family",
        "thumbnail_centered_focus", "thumbnail_rule_of_thirds_focus",
        "thumbnail_high_edge_density", "thumbnail_high_colorfulness",
        "thumbnail_person_region", "thumbnail_person_centered",
        "thumbnail_warm_palette", "thumbnail_cool_palette",
        "thumbnail_balanced_composition",
    }:
        return "thumbnail_visual"
    if feature_name.startswith("title_") or feature_name.startswith("description_"):
        return "content_text"
    if feature_name in _TOPIC_FEATURES:
        return "metadata_topic"
    return "metadata_feature"


def _make_spec(
    feature_name: str,
    feature_kind: str,
    *,
    phash_value: str | None = None,
    key: str | None = None,
) -> _FeatureSpec:
    meta = FEATURE_DEFINITIONS.get(feature_name, {})
    definition: dict[str, object] = {
        "feature_name": feature_name,
        "feature_kind": feature_kind,
        "definition": meta.get("definition"),
        "comparison": "fast_growing_vs_matched_control",
    }
    if "threshold" in meta:
        definition["threshold"] = meta["threshold"]
    if phash_value is not None:
        if feature_name == "thumbnail_phash":
            definition["phash_value"] = phash_value
        else:
            definition["category_value"] = phash_value
    if key is None:
        if phash_value is not None:
            key = f"feature_association:{feature_name}:{phash_value}"
        else:
            key = f"feature_association:{feature_name}"
    label = FEATURE_LABELS.get(feature_name)
    if phash_value is not None and feature_name == "thumbnail_phash":
        name = f"Совпадение perceptual hash {phash_value[:12]} у быстрорастущих видео"
        description = (
            "Наблюдаемая связь точного 64-битного dHash миниатюры с быстрым ростом; "
            "это не оценка виральности и не причинно-следственный вывод."
        )
        mechanic = "thumbnail_similarity"
    elif phash_value is not None:
        label = label or feature_name.replace("_", " ")
        name = f"{label}: вариант «{phash_value[:64]}» у быстрорастущих видео"
        description = (
            f"Сравнение распространённости варианта визуального/содержательного признака "
            f"«{feature_name}» между быстрорастущими и контрольными видео; "
            "наблюдаемая статистическая ассоциация, не причинно-следственный вывод."
        )
        mechanic = _mechanic_type(feature_name)
    elif feature_kind == "numeric":
        name = (
            f"{label}: различие значения у быстрорастущих видео"
            if label
            else f"Различие числового признака «{feature_name}» у быстрорастущих видео"
        )
        description = (
            f"Сравнение распределения признака {feature_name} "
            f"({meta.get('definition')}) между быстрыми и контрольными видео; "
            "наблюдаемая статистическая ассоциация, не прогноз успеха."
        )
        mechanic = _mechanic_type(feature_name)
    else:
        name = (
            f"{label}: связь с быстрым ростом"
            if label
            else f"Признак «{feature_name}» чаще встречается у быстрорастущих видео"
        )
        description = (
            f"Сравнение доли видео с признаком {feature_name} "
            f"({meta.get('definition')}) между быстрыми и контрольными видео; "
            "наблюдаемая статистическая ассоциация, не причинно-следственный вывод."
        )
        mechanic = _mechanic_type(feature_name)
    return _FeatureSpec(
        key=key,
        feature_name=feature_name,
        feature_kind=feature_kind,
        mechanic_type=mechanic,
        name=name,
        description=description,
        definition=definition,
        phash_value=phash_value,
    )


def _spec_from_definition(key: str, definition: Mapping[str, object]) -> _FeatureSpec | None:
    feature_name = definition.get("feature_name")
    if not isinstance(feature_name, str) or not feature_name:
        return None
    kind = definition.get("feature_kind")
    if not isinstance(kind, str):
        meta = FEATURE_DEFINITIONS.get(feature_name)
        if not isinstance(meta, Mapping):
            return None
        kind = str(meta.get("kind") or "boolean")
    phash_value = definition.get("phash_value")
    if not isinstance(phash_value, str) or not phash_value:
        phash_value = definition.get("category_value")
    if not isinstance(phash_value, str) or not phash_value:
        phash_value = None
    if kind not in {"boolean", "numeric", "categorical"}:
        return None
    return _make_spec(
        feature_name,
        kind,
        phash_value=phash_value,
        key=key,
    )


def _standard_specs() -> list[_FeatureSpec]:
    specs: list[_FeatureSpec] = []
    for name in BOOLEAN_FEATURES:
        specs.append(_make_spec(name, "boolean"))
    for name in NUMERIC_FEATURES:
        specs.append(_make_spec(name, "numeric"))
    return specs


def _sample_feature_value(sample: DatasetSample, spec: _FeatureSpec) -> float | None:
    value = sample.features.get(spec.feature_name)
    if spec.feature_kind == "numeric":
        return _finite_number(value)
    if spec.feature_kind == "categorical":
        if not isinstance(value, str) or not value:
            return None
        if spec.phash_value is None:
            return None
        return 1.0 if value == spec.phash_value else 0.0
    # boolean
    if isinstance(value, bool):
        return 1.0 if value else 0.0
    number = _finite_number(value)
    if number is None:
        return None
    if number in (0.0, 1.0):
        return number
    return 1.0 if number != 0.0 else 0.0


def _records(
    samples: list[DatasetSample], spec: _FeatureSpec
) -> list[dict[str, object]]:
    records: list[dict[str, object]] = []
    for sample in samples:
        value = _sample_feature_value(sample, spec)
        if value is None:
            continue
        records.append(
            {
                "video_id": sample.video_id,
                "channel_id": sample.channel_id,
                "value": float(value),
                "sample": sample,
            }
        )
    return records


def _core_statistics(
    success_records: list[dict[str, object]],
    control_records: list[dict[str, object]],
    spec: _FeatureSpec,
) -> dict[str, object]:
    success_n = len(success_records)
    control_n = len(control_records)
    success_channels = len({str(item["channel_id"]) for item in success_records})
    control_channels = len({str(item["channel_id"]) for item in control_records})
    if spec.feature_kind == "numeric":
        success_values = [float(item["value"]) for item in success_records]
        control_values = [float(item["value"]) for item in control_records]
        welch = welch_t_test(success_values, control_values)
        mean_success = _round(welch.get("mean_success"))
        mean_control = _round(welch.get("mean_control"))
        difference = _round(welch.get("mean_difference"))
        effect_size = _round(welch.get("cohen_d"))
        p_value = _round(welch.get("p_value"))
        zero_variance_separation = False
        if (
            effect_size is None
            and difference is not None
            and abs(difference) > 1e-12
            and p_value == 0.0
        ):
            # Zero within-group variance makes Cohen's d undefined, but the
            # groups are perfectly separated. Record a bounded finite effect
            # instead of dropping a valid numeric observation.
            effect_size = 2.0 if difference > 0 else -2.0
            zero_variance_separation = True
        success_support = success_n
        control_support = control_n
        success_prevalence = mean_success
        control_prevalence = mean_control
        detail = {
            "t": _round(welch.get("t")),
            "df": _round(welch.get("df")),
            "mean_success": mean_success,
            "mean_control": mean_control,
            "method": welch.get("method"),
        }
        if zero_variance_separation:
            detail["effect_size_fallback"] = "zero_variance_perfect_separation"
    else:
        success_support = sum(1 for item in success_records if float(item["value"]) > 0.5)
        control_support = sum(1 for item in control_records if float(item["value"]) > 0.5)
        success_prevalence = (
            _round(success_support / success_n) if success_n else None
        )
        control_prevalence = (
            _round(control_support / control_n) if control_n else None
        )
        difference = _round(
            risk_difference(
                success_support, success_n, control_support, control_n
            )
        )
        effect_size = _round(
            odds_ratio(success_support, success_n, control_support, control_n)
        )
        p_value = _round(
            fisher_exact_two_sided(
                success_support,
                success_n - success_support,
                control_support,
                control_n - control_support,
            )
        )
        detail = {
            "table": [
                [success_support, success_n - success_support],
                [control_support, control_n - control_support],
            ],
            "method": "fisher_exact_two_sided",
        }
    return {
        "success_n": success_n,
        "success_channels": success_channels,
        "success_support": success_support,
        "success_prevalence": success_prevalence,
        "control_n": control_n,
        "control_channels": control_channels,
        "control_support": control_support,
        "control_prevalence": control_prevalence,
        "prevalence_difference": difference,
        "effect_size": effect_size,
        "p_value": p_value,
        "_success_records": success_records,
        "_control_records": control_records,
        "_detail": detail,
    }


def _feature_magnitude(stats: Mapping[str, object], spec: _FeatureSpec) -> float | None:
    if spec.feature_kind == "numeric":
        effect = _finite_number(stats.get("effect_size"))
        return abs(effect) if effect is not None else None
    difference = _finite_number(stats.get("prevalence_difference"))
    return abs(difference) if difference is not None else None


def _feature_direction(stats: Mapping[str, object]) -> str:
    difference = _finite_number(stats.get("prevalence_difference"))
    if difference is None or abs(difference) <= 1e-12:
        return "none"
    return "positive" if difference > 0 else "negative"


def _feature_threshold(spec: _FeatureSpec, cfg: PatternAnalysisConfig) -> float:
    if spec.feature_kind == "numeric":
        return float(cfg.min_numeric_effect)
    return float(cfg.min_prevalence_difference)


def _evaluate_split(
    samples: list[DatasetSample],
    spec: _FeatureSpec,
    cfg: PatternAnalysisConfig,
    *,
    bootstrap: bool = True,
) -> dict[str, object]:
    success_records = _records(
        [item for item in samples if item.group == GROUP_FAST], spec
    )
    control_records = _records(
        [item for item in samples if item.group == GROUP_CONTROL], spec
    )
    stats = _core_statistics(success_records, control_records, spec)
    if bootstrap:
        if spec.feature_kind == "numeric":

            def statistic(
                sampled_success: list[Mapping[str, object]],
                sampled_control: list[Mapping[str, object]],
            ) -> float | None:
                if not sampled_success or not sampled_control:
                    return None
                return sum(float(item["value"]) for item in sampled_success) / len(
                    sampled_success
                ) - sum(float(item["value"]) for item in sampled_control) / len(
                    sampled_control
                )

        else:

            def statistic(
                sampled_success: list[Mapping[str, object]],
                sampled_control: list[Mapping[str, object]],
            ) -> float | None:
                if not sampled_success or not sampled_control:
                    return None
                success_support = sum(
                    1 for item in sampled_success if float(item["value"]) > 0.5
                )
                control_support = sum(
                    1 for item in sampled_control if float(item["value"]) > 0.5
                )
                return risk_difference(
                    success_support,
                    len(sampled_success),
                    control_support,
                    len(sampled_control),
                )

        ci = cluster_bootstrap_ci(
            success_records,
            control_records,
            statistic,
            iterations=cfg.bootstrap_iterations,
            seed=cfg.random_seed,
        )
    else:
        ci = {"ci_low": None, "ci_high": None, "iterations": 0}
    stats["ci_low"] = _round(ci.get("ci_low"))
    stats["ci_high"] = _round(ci.get("ci_high"))
    stats["bootstrap_iterations"] = int(ci.get("iterations") or 0)
    stats["bootstrap_mean"] = _round(ci.get("bootstrap_mean"))
    stats["direction"] = _feature_direction(stats)
    stats["magnitude"] = _feature_magnitude(stats, spec)
    stats["robustness"] = {
        "direction": stats["direction"],
        "method": stats["_detail"].get("method"),
        "bootstrap_iterations": stats["bootstrap_iterations"],
        "bootstrap_mean": stats["bootstrap_mean"],
        "test_detail": stats["_detail"],
    }
    stats["data_quality"] = {
        "success_n": int(stats["success_n"]),
        "control_n": int(stats["control_n"]),
        "success_channels": int(stats["success_channels"]),
        "control_channels": int(stats["control_channels"]),
        "bootstrap_iterations": stats["bootstrap_iterations"],
    }
    return stats


def _observation_payload(
    stats: Mapping[str, object] | None,
    spec: _FeatureSpec,
    *,
    split: str,
    adjusted_p_value: float | None = None,
    cfg: PatternAnalysisConfig | None = None,
) -> dict[str, object]:
    if stats is None:
        return {
            "feature_name": spec.feature_name,
            "feature_kind": spec.feature_kind,
            "split": split,
            "success_n": 0,
            "success_channels": 0,
            "success_support": 0,
            "success_prevalence": None,
            "control_n": 0,
            "control_channels": 0,
            "control_support": 0,
            "control_prevalence": None,
            "prevalence_difference": None,
            "effect_size": None,
            "ci_low": None,
            "ci_high": None,
            "p_value": None,
            "adjusted_p_value": adjusted_p_value,
            "robustness": None,
            "data_quality": None,
        }
    robustness = dict(stats.get("robustness") or {})  # type: ignore[arg-type]
    if cfg is not None:
        robustness["alpha"] = cfg.alpha
    return {
        "feature_name": spec.feature_name,
        "feature_kind": spec.feature_kind,
        "split": split,
        "success_n": int(stats.get("success_n") or 0),
        "success_channels": int(stats.get("success_channels") or 0),
        "success_support": int(stats.get("success_support") or 0),
        "success_prevalence": _round(stats.get("success_prevalence")),
        "control_n": int(stats.get("control_n") or 0),
        "control_channels": int(stats.get("control_channels") or 0),
        "control_support": int(stats.get("control_support") or 0),
        "control_prevalence": _round(stats.get("control_prevalence")),
        "prevalence_difference": _round(stats.get("prevalence_difference")),
        "effect_size": _round(stats.get("effect_size")),
        "ci_low": _round(stats.get("ci_low")),
        "ci_high": _round(stats.get("ci_high")),
        "p_value": _round(stats.get("p_value")),
        "adjusted_p_value": _round(adjusted_p_value),
        "robustness": robustness,
        "data_quality": dict(stats.get("data_quality") or {}),  # type: ignore[arg-type]
    }


def _channel_independence(
    success_records: list[dict[str, object]],
    cfg: PatternAnalysisConfig,
) -> dict[str, object]:
    """Inspect channel concentration among fast-growing supporting videos."""

    counts: dict[str, int] = {}
    for item in success_records:
        channel_id = str(item["channel_id"])
        counts[channel_id] = counts.get(channel_id, 0) + 1
    total = sum(counts.values())
    if not counts or total == 0:
        return {
            "top_channel": None,
            "top_channel_count": 0,
            "top_channel_share": None,
            "supporting_channels": 0,
            "dominant_channel": False,
            "channel_independent": False,
        }
    top_channel, top_count = sorted(
        counts.items(), key=lambda item: (-item[1], item[0])
    )[0]
    share = top_count / total
    dominant = total >= 2 and share > 0.5
    return {
        "top_channel": top_channel,
        "top_channel_count": top_count,
        "top_channel_share": _round(share),
        "supporting_channels": len(counts),
        "dominant_channel": dominant,
        "channel_independent": len(counts) >= cfg.min_support_channels and not dominant,
    }


def _feature_observation(
    sample: DatasetSample,
    spec: _FeatureSpec,
    numeric_threshold: float | None,
    positive_direction: bool,
) -> tuple[bool, float | None, bool, bool]:
    """Return ``(available, value, supports_direction, has_feature)``.

    ``has_feature`` reflects literal presence for boolean/categorical features
    and the direction-supporting side for numeric features (where the schema
    has no separate "above threshold" column).
    """

    value = _sample_feature_value(sample, spec)
    if value is None:
        return False, None, False, False
    if spec.feature_kind == "numeric":
        if numeric_threshold is None:
            return True, value, True, True
        supports = (
            value >= numeric_threshold
            if positive_direction
            else value <= numeric_threshold
        )
        return True, value, supports, supports
    present = value > 0.5
    supports = present if positive_direction else not present
    return True, value, supports, present


def _numeric_median(stats: Mapping[str, object]) -> float | None:
    values = [
        float(item["value"])
        for item in list(stats.get("_success_records") or [])  # type: ignore[arg-type]
        + list(stats.get("_control_records") or [])  # type: ignore[arg-type]
    ]
    if not values:
        return None
    return percentile(sorted(values), 0.5)


def _supporting_records(
    stats: Mapping[str, object],
    spec: _FeatureSpec,
) -> list[dict[str, object]]:
    """Return fast-growing records that support the observed direction.

    Numeric features are anchored to the pooled discovery median on the
    direction-supporting side. Boolean/categorical features use literal
    presence for positive associations and literal absence for negative ones.
    """

    direction = str(stats.get("direction") or _feature_direction(stats))
    positive_direction = direction != "negative"
    numeric_threshold = (
        _numeric_median(stats) if spec.feature_kind == "numeric" else None
    )
    success_records = list(stats.get("_success_records") or [])  # type: ignore[arg-type]
    return [
        item
        for item in success_records
        if _feature_observation(
            item["sample"],  # type: ignore[arg-type]
            spec,
            numeric_threshold,
            positive_direction,
        )[2]
    ]


def _plan_hypothesis(
    spec: _FeatureSpec,
    *,
    dataset: PatternDataset,
    cfg: PatternAnalysisConfig,
    discovery: dict[str, object] | None,
    holdout: dict[str, object] | None,
    all_stats: dict[str, object] | None,
    adjusted_p_value: float | None,
    stale_reason: str | None = None,
    previous_direction: str | None = None,
) -> dict[str, object]:
    definition = dict(spec.definition)
    if stale_reason is not None and discovery is None:
        definition["direction"] = previous_direction or "none"
        limitations = [
            "insufficient_current_data",
            "observational_association_not_causation",
            "confidence_is_evidence_quality_not_success_probability",
        ]
        return {
            "spec": spec,
            "definition": definition,
            "status": "insufficient_data",
            "validation_status": "insufficient_data",
            "data_confidence": 0.0,
            "evidence_confidence": 0.0,
            "association_strength": 0.0,
            "replication_confidence": None,
            "sample_videos": 0,
            "sample_channels": 0,
            "supporting_videos": 0,
            "supporting_channels": 0,
            "control_videos": 0,
            "control_channels": 0,
            "niche_count": 0,
            "language_count": 0,
            "is_cross_niche": False,
            "evidence_tier": "insufficient_data",
            "early_signal": False,
            "early_signal_reasons": [],
            "limitations": limitations,
            "observed_facts": {
                "feature_name": spec.feature_name,
                "feature_kind": spec.feature_kind,
                "status_reason": "feature_no_longer_has_sufficient_data",
            },
            "association": None,
            "observations": [],
            "evidence": [],
            "counterexamples": [],
            "validations": [],
            "snapshot_summary": {
                "feature_name": spec.feature_name,
                "status": "insufficient_data",
                "validation_status": "insufficient_data",
            },
        }

    if discovery is None:
        # Normally unreachable because stale specs without stats take the
        # branch above; keep a safe fallback for defensive robustness.
        return _plan_hypothesis(
            spec,
            dataset=dataset,
            cfg=cfg,
            discovery=None,
            holdout=None,
            all_stats=None,
            adjusted_p_value=None,
            stale_reason=stale_reason or "missing_stats",
            previous_direction=previous_direction,
        )

    discovery_samples = dataset.samples_for(split=SPLIT_DISCOVERY)
    holdout_samples = dataset.samples_for(split=SPLIT_HOLDOUT)
    all_samples = dataset.samples
    success_samples = [s for s in discovery_samples if s.group == GROUP_FAST]
    control_samples = [s for s in discovery_samples if s.group == GROUP_CONTROL]

    direction = str(discovery["direction"])
    definition["direction"] = direction
    threshold = _feature_threshold(spec, cfg)

    numeric_threshold = (
        _numeric_median(discovery) if spec.feature_kind == "numeric" else None
    )
    positive_direction = direction != "negative"

    supporting_records = _supporting_records(discovery, spec)
    channel_info = _channel_independence(supporting_records, cfg)

    success_n = int(discovery["success_n"])
    control_n = int(discovery["control_n"])
    success_channels = int(discovery["success_channels"])
    control_channels = int(discovery["control_channels"])
    success_support = int(discovery["success_support"])
    control_support = int(discovery["control_support"])
    supporting_videos = len(supporting_records)
    supporting_channels = int(channel_info["supporting_channels"])
    supporting_samples_for_scope = [
        item["sample"] for item in supporting_records if isinstance(item.get("sample"), DatasetSample)
    ]
    niche_count = len(
        {
            sample.topic_bucket
            for sample in supporting_samples_for_scope
            if sample.topic_bucket and sample.topic_bucket != "unknown"
        }
    )
    language_count = len(
        {
            sample.language
            for sample in supporting_samples_for_scope
            if sample.language and sample.language != "unknown"
        }
    )
    is_cross_niche = bool(niche_count >= int(cfg.min_niche_count))

    # Holdout replication is evaluated only within the holdout split and
    # requires at least two videos per group (or a stricter configured group
    # minimum). A single video per group cannot establish replication.
    holdout_min_videos = max(2, int(cfg.min_group_videos))
    holdout_success_n = (
        int(holdout.get("success_n") or 0) if holdout is not None else 0
    )
    holdout_control_n = (
        int(holdout.get("control_n") or 0) if holdout is not None else 0
    )
    holdout_available = bool(
        holdout is not None
        and holdout_success_n >= holdout_min_videos
        and holdout_control_n >= holdout_min_videos
    )
    holdout_pass = False
    holdout_opposite = False
    if holdout_available and holdout is not None:
        holdout_direction = str(holdout.get("direction") or _feature_direction(holdout))
        holdout_magnitude = _feature_magnitude(holdout, spec)
        holdout_p = _finite_number(holdout.get("p_value"))
        holdout_same = direction != "none" and holdout_direction == direction
        holdout_opposite = (
            direction != "none"
            and holdout_direction not in {"none", direction}
        )
        holdout_magnitude_ok = (
            holdout_magnitude is not None and holdout_magnitude >= threshold * 0.5
        )
        holdout_significant = holdout_p is not None and holdout_p <= cfg.holdout_alpha
        holdout_strong = (
            holdout_magnitude is not None and holdout_magnitude >= threshold
        )
        holdout_pass = bool(
            holdout_same
            and holdout_magnitude_ok
            and (holdout_significant or holdout_strong)
        )

    p_value = _finite_number(discovery.get("p_value"))
    q_value = adjusted_p_value
    nominal_significant = p_value is not None and p_value <= cfg.alpha
    adjusted_significant = q_value is not None and q_value <= cfg.alpha
    channel_independent = bool(channel_info["channel_independent"])
    dominant_channel = bool(channel_info["dominant_channel"])

    if stale_reason is not None:
        # A previously tracked hypothesis that no longer passes current
        # candidate thresholds gets a new version instead of disappearing.
        if (
            success_n < cfg.min_group_videos
            or control_n < cfg.min_group_videos
            or success_channels < cfg.min_group_channels
            or control_channels < cfg.min_group_channels
        ):
            status = "insufficient_data"
            validation_status = "insufficient_data"
        else:
            magnitude = _feature_magnitude(discovery, spec)
            below = magnitude is None or magnitude < threshold
            if direction == "none":
                status = "rejected"
                validation_status = "rejected_below_threshold"
            elif previous_direction and previous_direction != "none" and direction != previous_direction:
                status = "rejected"
                validation_status = "direction_reversed"
            elif below:
                status = "weakened"
                validation_status = "weakened_below_threshold"
            else:
                # Still above threshold but not selected (e.g. max candidate
                # cap); preserve a weakened/preliminary version.
                status = "weakened"
                validation_status = "not_selected_in_current_run"
    elif adjusted_significant:
        if holdout_available:
            if holdout_pass and channel_independent:
                status = "supported"
                validation_status = "holdout_supported"
            elif holdout_pass and not channel_independent:
                status = "emerging"
                validation_status = "channel_dependent" if dominant_channel else "limited_channels"
            elif holdout_opposite:
                status = "rejected"
                validation_status = "holdout_rejected"
            else:
                status = "weakened"
                validation_status = "holdout_weakened"
        else:
            if channel_independent:
                status = "emerging"
                validation_status = "discovery_only"
            elif dominant_channel:
                status = "preliminary"
                validation_status = "channel_dependent"
            else:
                status = "preliminary"
                validation_status = "limited_channels"
    elif nominal_significant:
        if holdout_available and holdout_opposite:
            status = "rejected"
            validation_status = "holdout_rejected"
        elif holdout_available and not holdout_pass:
            status = "weakened"
            validation_status = "holdout_weakened"
        else:
            status = "emerging"
            validation_status = "discovery_only"
    else:
        if holdout_available and holdout_opposite:
            status = "rejected"
            validation_status = "holdout_rejected"
        elif holdout_available and not holdout_pass:
            status = "weakened"
            validation_status = "holdout_weakened"
        else:
            status = "preliminary"
            validation_status = "not_validated"

    if status == "supported":
        evidence_tier = "confirmed_association"
    elif status == "emerging":
        evidence_tier = "observed_pattern"
    elif status == "preliminary":
        evidence_tier = "preliminary_hypothesis"
    else:
        evidence_tier = status

    # Early signal is explicitly a monitoring hint, never a success forecast.
    effect_norm = _clamp(
        abs(_finite_number(discovery.get("prevalence_difference")) or 0.0)
        if spec.feature_kind != "numeric"
        else abs(_finite_number(discovery.get("effect_size")) or 0.0) / 2.0
    )
    early_reasons: list[str] = []
    if status in {"preliminary", "emerging"}:
        p_ok = p_value is not None and p_value <= cfg.early_max_p_value
        effect_ok = effect_norm >= cfg.early_min_prevalence_difference
        channels_ok = (
            success_channels >= cfg.early_min_channels
            and control_channels >= cfg.early_min_channels
            and supporting_channels >= cfg.early_min_channels
        )
        if p_ok and effect_ok and channels_ok:
            early_signal = True
            early_reasons.append("early_thresholds_met")
            if q_value is None or q_value > cfg.alpha:
                early_reasons.append("multiple_testing_not_passed")
            if not holdout_available:
                early_reasons.append("holdout_not_available")
            elif not holdout_pass:
                early_reasons.append("holdout_not_confirmed")
            if supporting_channels < cfg.min_support_channels:
                early_reasons.append("limited_supporting_channels")
            if dominant_channel:
                early_reasons.append("dominant_channel")
        else:
            early_signal = False
    else:
        early_signal = False

    data_confidence = _clamp(
        sum(sample.data_confidence for sample in discovery_samples)
        / max(1, len(discovery_samples))
    )
    channel_factor = _clamp(
        supporting_channels / max(1, cfg.min_support_channels)
    )
    p_factor = (
        _clamp(1.0 - (p_value or 0.0) / 0.25) if p_value is not None else 0.0
    )
    evidence_confidence = _clamp(
        0.30 * data_confidence
        + 0.30 * effect_norm
        + 0.20 * channel_factor
        + 0.20 * p_factor
    )
    association_strength = _clamp(effect_norm)

    replication_confidence: float | None
    if holdout_available and holdout is not None:
        holdout_effect_norm = _clamp(
            abs(_finite_number(holdout.get("prevalence_difference")) or 0.0)
            if spec.feature_kind != "numeric"
            else abs(_finite_number(holdout.get("effect_size")) or 0.0) / 2.0
        )
        holdout_p = _finite_number(holdout.get("p_value"))
        holdout_p_factor = (
            _clamp(1.0 - holdout_p / 0.25) if holdout_p is not None else 0.0
        )
        consistency = 1.0 if holdout_pass else 0.0
        replication_confidence = _clamp(
            0.45 * holdout_effect_norm
            + 0.25 * holdout_p_factor
            + 0.30 * consistency
        )
        if holdout_opposite:
            replication_confidence = min(replication_confidence, 0.1)
    else:
        replication_confidence = None

    # Observations for discovery, holdout (when the split has data) and all.
    observations = [
        _observation_payload(
            discovery,
            spec,
            split=SPLIT_DISCOVERY,
            adjusted_p_value=adjusted_p_value,
            cfg=cfg,
        )
    ]
    holdout_present = bool(
        holdout is not None
        and (
            int(holdout.get("success_n") or 0)
            + int(holdout.get("control_n") or 0)
        )
        > 0
    )
    if holdout_present:
        observations.append(
            _observation_payload(
                holdout,
                spec,
                split=SPLIT_HOLDOUT,
                adjusted_p_value=None,
                cfg=cfg,
            )
        )
    observations.append(
        _observation_payload(
            all_stats,
            spec,
            split=SPLIT_ALL,
            adjusted_p_value=None,
            cfg=cfg,
        )
    )

    # Evidence rows: concrete video examples, capped in total while retaining
    # supporting/contradicting diversity across groups.
    evidence: list[dict[str, object]] = []
    buckets: dict[tuple[str, str, bool], list[tuple[DatasetSample, float, bool]]] = {}
    for sample in discovery_samples:
        available, value, supports, has_feature = _feature_observation(
            sample, spec, numeric_threshold, positive_direction
        )
        if not available or value is None:
            continue
        if sample.group == GROUP_FAST:
            role = "supporting" if supports else "contradicting"
            group_name = GROUP_FAST
        else:
            role = "contradicting" if supports else "supporting"
            group_name = GROUP_CONTROL
        buckets.setdefault((role, group_name, has_feature), []).append(
            (sample, value, supports)
        )
    bucket_priority = {
        ("supporting", GROUP_FAST): 0,
        ("contradicting", GROUP_CONTROL): 1,
        ("contradicting", GROUP_FAST): 2,
        ("supporting", GROUP_CONTROL): 3,
    }
    ordered_buckets = sorted(
        buckets.items(),
        key=lambda item: (
            bucket_priority.get((item[0][0], item[0][1]), 9),
            0 if item[0][2] else 1,
        ),
    )
    prepared = [
        (
            (role, group_name, has_feature),
            sorted(items, key=lambda item: item[0].video_id),
        )
        for (role, group_name, has_feature), items in ordered_buckets
    ]
    positions = [0] * len(prepared)
    while len(evidence) < cfg.max_evidence_items:
        progressed = False
        for index, ((role, group_name, has_feature), items) in enumerate(prepared):
            if len(evidence) >= cfg.max_evidence_items:
                break
            if positions[index] >= len(items):
                continue
            sample, value, supports = items[positions[index]]
            positions[index] += 1
            progressed = True
            if group_name == GROUP_FAST and supports:
                explanation = (
                    f"Быстрорастущее видео соответствует наблюдаемому направлению "
                    f"признака {spec.feature_name}."
                )
            elif group_name == GROUP_FAST:
                explanation = (
                    f"Быстрорастущее видео не соответствует наблюдаемому направлению "
                    f"признака {spec.feature_name}."
                )
            elif supports:
                explanation = (
                    f"Контрольное видео соответствует наблюдаемому для быстрого роста "
                    f"значению признака {spec.feature_name} (контрпример)."
                )
            else:
                explanation = (
                    f"Контрольное видео не соответствует наблюдаемому для быстрого "
                    f"роста значению признака {spec.feature_name}."
                )
            evidence.append(
                {
                    "video_id": sample.video_id,
                    "channel_id": sample.channel_id,
                    "role": role,
                    "group_name": group_name,
                    "feature_name": spec.feature_name,
                    "has_feature": bool(has_feature),
                    "explanation": explanation,
                    "details": {
                        "feature_value": _round(value),
                        "supports_direction": bool(supports),
                        "split": SPLIT_DISCOVERY,
                        "stratum_key": sample.stratum_key,
                        "views_per_day": _round(sample.views_per_day),
                        "data_confidence": _round(sample.data_confidence),
                    },
                }
            )
        if not progressed:
            break

    # Counterexamples and alternative explanations.
    counterexamples: list[dict[str, object]] = []
    control_with_feature = [
        (sample, value)
        for sample in control_samples
        for available, value, _supports, has_feature in [
            _feature_observation(
                sample, spec, numeric_threshold, positive_direction
            )
        ]
        if available and value is not None and has_feature
    ]
    success_without_feature = [
        (sample, value)
        for sample in success_samples
        for available, value, _supports, has_feature in [
            _feature_observation(
                sample, spec, numeric_threshold, positive_direction
            )
        ]
        if available and value is not None and not has_feature
    ]
    control_ce_rows = [
        {
            "video_id": sample.video_id,
            "channel_id": sample.channel_id,
            "category": "control_with_feature",
            "reason": (
                f"Контрольное видео фактически имеет признак {spec.feature_name}, "
                "но не входит в быстрорастущую группу."
            ),
            "metrics": {
                "feature_value": _round(value),
                "views_per_day": _round(sample.views_per_day),
                "split": SPLIT_DISCOVERY,
            },
        }
        for sample, value in sorted(
            control_with_feature, key=lambda pair: pair[0].video_id
        )
    ]
    success_ce_rows = [
        {
            "video_id": sample.video_id,
            "channel_id": sample.channel_id,
            "category": "success_without_feature",
            "reason": (
                f"Быстрорастущее видео фактически не имеет признака "
                f"{spec.feature_name}, что показывает неабсолютность ассоциации."
            ),
            "metrics": {
                "feature_value": _round(value),
                "views_per_day": _round(sample.views_per_day),
                "split": SPLIT_DISCOVERY,
            },
        }
        for sample, value in sorted(
            success_without_feature, key=lambda pair: pair[0].video_id
        )
    ]
    video_ce_rows: list[dict[str, object]] = []
    for index in range(max(len(control_ce_rows), len(success_ce_rows))):
        if index < len(control_ce_rows):
            video_ce_rows.append(control_ce_rows[index])
        if index < len(success_ce_rows):
            video_ce_rows.append(success_ce_rows[index])

    dominant_ce_row: dict[str, object] | None = None
    if dominant_channel and channel_info["top_channel"] is not None:
        dominant_ce_row = {
            "video_id": None,
            "channel_id": channel_info["top_channel"],
            "category": "dominant_channel",
            "reason": (
                "Большинство поддерживающих видео принадлежат одному каналу; "
                "независимость каналов не подтверждена."
            ),
            "metrics": {
                "top_channel_count": channel_info["top_channel_count"],
                "top_channel_share": channel_info["top_channel_share"],
                "supporting_channels": channel_info["supporting_channels"],
            },
        }

    def _concentration_counterexample(
        items: list[DatasetSample], attribute: str, category: str
    ) -> dict[str, object] | None:
        if len(items) < 2:
            return None
        counts: dict[str, int] = {}
        for sample in items:
            key = str(getattr(sample, attribute))
            counts[key] = counts.get(key, 0) + 1
        top_key, top_count = sorted(
            counts.items(), key=lambda pair: (-pair[1], pair[0])
        )[0]
        share = top_count / len(items)
        if share < 0.6:
            return None
        return {
            "video_id": None,
            "channel_id": None,
            "category": category,
            "reason": (
                f"Поддерживающие видео концентрируются в одном значении {attribute} "
                f"({top_key}); возможна зависимость вывода от этой группы."
            ),
            "metrics": {
                attribute: top_key,
                "share": _round(share),
                "count": top_count,
                "supporting_videos": len(items),
                "distinct_values": len(counts),
            },
        }

    supporting_side_samples = [
        item["sample"]  # type: ignore[misc]
        for item in supporting_records
    ]
    if not supporting_side_samples:
        supporting_side_samples = [
            sample
            for sample in success_samples
            if _feature_observation(
                sample, spec, numeric_threshold, positive_direction
            )[2]
        ]
    topic_counter = _concentration_counterexample(
        supporting_side_samples, "topic_bucket", "topic_dependence"
    )
    period_counter = _concentration_counterexample(
        supporting_side_samples, "period_bucket", "period_dependence"
    )

    # Generic alternative explanation is always prioritized for transparency.
    generic_alternative = {
        "video_id": None,
        "channel_id": None,
        "category": "alternative_explanation",
        "reason": (
            "Наблюдаемая ассоциация не доказывает причинно-следственную связь; "
            "возможны неучтённые конфаундеры, сезонность и различия качества данных."
        ),
        "metrics": {
            "holdout_available": holdout_available,
            "data_confidence": _round(data_confidence),
        },
    }
    missing_channel_metrics = sum(
        1 for sample in discovery_samples if "missing_channel_metrics" in (
            sample.quality.get("reasons") or []
        )
    )
    estimated_formats = sum(
        1 for sample in discovery_samples if sample.quality.get("format_is_estimate")
    )
    extra_alternative_rows: list[dict[str, object]] = []
    if missing_channel_metrics > 0:
        extra_alternative_rows.append(
            {
                "video_id": None,
                "channel_id": None,
                "category": "alternative_explanation",
                "reason": (
                    "Для части видео отсутствуют исторические метрики канала; "
                    "сопоставление по размеру канала может быть неполным."
                ),
                "metrics": {
                    "videos_without_channel_metrics": missing_channel_metrics,
                    "discovery_videos": len(discovery_samples),
                },
            }
        )
    if estimated_formats * 2 >= max(1, len(discovery_samples)):
        extra_alternative_rows.append(
            {
                "video_id": None,
                "channel_id": None,
                "category": "alternative_explanation",
                "reason": (
                    "Формат большинства видео является оценочным; возможна остаточная "
                    "неоднородность форматов внутри страт."
                ),
                "metrics": {
                    "estimated_format_videos": estimated_formats,
                    "discovery_videos": len(discovery_samples),
                },
            }
        )

    # Respect max_counterexamples as a total cap while keeping the generic
    # alternative explanation and supporting/contradicting videos diverse.
    prioritized_counterexamples: list[dict[str, object]] = [generic_alternative]
    if dominant_ce_row is not None:
        prioritized_counterexamples.append(dominant_ce_row)
    prioritized_counterexamples.extend(video_ce_rows)
    for optional_row in (topic_counter, period_counter):
        if optional_row is not None:
            prioritized_counterexamples.append(optional_row)
    prioritized_counterexamples.extend(extra_alternative_rows)
    counterexamples = prioritized_counterexamples[: cfg.max_counterexamples]

    # Validations (all methods allowed by the Stage 8.3 schema).
    validations: list[dict[str, object]] = []
    all_control_strata = {
        sample.stratum_key
        for sample in dataset.samples
        if sample.group == GROUP_CONTROL
    }
    matched_successes = sum(
        1 for sample in success_samples if sample.stratum_key in all_control_strata
    )
    matched_control_map = sum(
        1 for sample in success_samples if dataset.matched_controls.get(sample.video_id)
    )
    validations.append(
        {
            "method": "matched_controls",
            "split": SPLIT_DISCOVERY,
            "passed": bool(
                success_samples
                and matched_successes == len(success_samples)
                and matched_control_map == len(success_samples)
            ),
            "statistic_name": "matched_successes",
            "statistic_value": float(matched_successes),
            "p_value": None,
            "adjusted_p_value": None,
            "ci_low": None,
            "ci_high": None,
            "details": {
                "success_n": len(success_samples),
                "matched_successes": matched_successes,
                "matched_control_map": matched_control_map,
                "matched_control_strata": len(all_control_strata),
            },
        }
    )
    test_method = "welch_t" if spec.feature_kind == "numeric" else "exact_test"
    validations.append(
        {
            "method": test_method,
            "split": SPLIT_DISCOVERY,
            "passed": bool(nominal_significant),
            "statistic_name": (
                "cohen_d" if spec.feature_kind == "numeric" else "odds_ratio"
            ),
            "statistic_value": _round(discovery.get("effect_size")),
            "p_value": _round(p_value),
            "adjusted_p_value": None,
            "ci_low": None,
            "ci_high": None,
            "details": {
                "alpha": cfg.alpha,
                "test": discovery["_detail"],
            },
        }
    )
    ci_low = _finite_number(discovery.get("ci_low"))
    ci_high = _finite_number(discovery.get("ci_high"))
    ci_excludes_zero = bool(
        ci_low is not None
        and ci_high is not None
        and (ci_low > 0 or ci_high < 0)
    )
    validations.append(
        {
            "method": "bootstrap",
            "split": SPLIT_DISCOVERY,
            "passed": ci_excludes_zero,
            "statistic_name": (
                "mean_difference"
                if spec.feature_kind == "numeric"
                else "risk_difference"
            ),
            "statistic_value": _round(discovery.get("prevalence_difference")),
            "p_value": None,
            "adjusted_p_value": None,
            "ci_low": _round(ci_low),
            "ci_high": _round(ci_high),
            "details": {
                "iterations": int(discovery.get("bootstrap_iterations") or 0),
                "confidence": 0.95,
                "cluster_key": "channel_id",
                "seed": cfg.random_seed,
            },
        }
    )
    validations.append(
        {
            "method": "multiple_testing",
            "split": SPLIT_DISCOVERY,
            "passed": bool(adjusted_significant),
            "statistic_name": "benjamini_hochberg_q_value",
            "statistic_value": _round(q_value),
            "p_value": _round(p_value),
            "adjusted_p_value": _round(q_value),
            "ci_low": None,
            "ci_high": None,
            "details": {
                "alpha": cfg.alpha,
                "method": "benjamini_hochberg",
            },
        }
    )
    if holdout_available and holdout is not None:
        validations.append(
            {
                "method": "holdout",
                "split": SPLIT_HOLDOUT,
                "passed": bool(holdout_pass),
                "statistic_name": (
                    "mean_difference"
                    if spec.feature_kind == "numeric"
                    else "risk_difference"
                ),
                "statistic_value": _round(holdout.get("prevalence_difference")),
                "p_value": _round(holdout.get("p_value")),
                "adjusted_p_value": None,
                "ci_low": _round(holdout.get("ci_low")),
                "ci_high": _round(holdout.get("ci_high")),
                "details": {
                    "holdout_alpha": cfg.holdout_alpha,
                    "success_n": int(holdout.get("success_n") or 0),
                    "control_n": int(holdout.get("control_n") or 0),
                    "direction": holdout.get("direction"),
                    "direction_matches": bool(
                        direction != "none" and holdout.get("direction") == direction
                    ),
                },
            }
        )
    else:
        has_holdout_samples = bool(
            holdout is not None
            and holdout_success_n + holdout_control_n > 0
        )
        validations.append(
            {
                "method": "holdout",
                "split": SPLIT_HOLDOUT,
                "passed": None,
                "statistic_name": None,
                "statistic_value": None,
                "p_value": None,
                "adjusted_p_value": None,
                "ci_low": None,
                "ci_high": None,
                "details": {
                    "reason": (
                        "insufficient_holdout_sample"
                        if has_holdout_samples
                        else "holdout_split_unavailable"
                    ),
                    "success_n": holdout_success_n,
                    "control_n": holdout_control_n,
                    "min_group_videos": holdout_min_videos,
                },
            }
        )

    # Sensitivity: exclude the single most influential channel and re-check
    # whether the direction and a meaningful part of the effect survive.
    sensitivity_passed = False
    sensitivity_details: dict[str, object] = {
        "excluded_channel": channel_info.get("top_channel"),
    }
    top_channel = channel_info.get("top_channel")
    if top_channel is not None:
        reduced_success = [
            sample
            for sample in success_samples
            if sample.channel_id != top_channel
        ]
        if reduced_success and control_samples:
            reduced_stats = _evaluate_split(
                reduced_success + control_samples, spec, cfg, bootstrap=False
            )
            reduced_direction = _feature_direction(reduced_stats)
            reduced_magnitude = _feature_magnitude(reduced_stats, spec)
            sensitivity_passed = bool(
                reduced_direction != "none"
                and reduced_direction == direction
                and reduced_magnitude is not None
                and reduced_magnitude >= threshold * 0.5
            )
            sensitivity_details.update(
                {
                    "reduced_success_n": int(reduced_stats.get("success_n") or 0),
                    "reduced_prevalence_difference": _round(
                        reduced_stats.get("prevalence_difference")
                    ),
                    "reduced_effect_size": _round(reduced_stats.get("effect_size")),
                    "reduced_direction": reduced_direction,
                }
            )
        else:
            sensitivity_details["reason"] = "no_remaining_success_channels"
    else:
        sensitivity_details["reason"] = "no_channel_information"
    validations.append(
        {
            "method": "sensitivity",
            "split": SPLIT_DISCOVERY,
            "passed": bool(sensitivity_passed),
            "statistic_name": "leave_top_channel_out_effect",
            "statistic_value": sensitivity_details.get("reduced_effect_size"),
            "p_value": None,
            "adjusted_p_value": None,
            "ci_low": None,
            "ci_high": None,
            "details": sensitivity_details,
        }
    )
    validations.append(
        {
            "method": "channel_independence",
            "split": SPLIT_DISCOVERY,
            "passed": bool(channel_independent),
            "statistic_name": "supporting_channels",
            "statistic_value": float(supporting_channels),
            "p_value": None,
            "adjusted_p_value": None,
            "ci_low": None,
            "ci_high": None,
            "details": {
                "min_support_channels": cfg.min_support_channels,
                "top_channel": channel_info.get("top_channel"),
                "top_channel_share": channel_info.get("top_channel_share"),
                "dominant_channel": dominant_channel,
            },
        }
    )
    validations.append(
        {
            "method": "early_signal",
            "split": SPLIT_DISCOVERY,
            "passed": bool(early_signal),
            "statistic_name": "early_signal_flag",
            "statistic_value": 1.0 if early_signal else 0.0,
            "p_value": _round(p_value),
            "adjusted_p_value": _round(q_value),
            "ci_low": None,
            "ci_high": None,
            "details": {
                "reasons": list(early_reasons),
                "early_min_channels": cfg.early_min_channels,
                "early_min_prevalence_difference": cfg.early_min_prevalence_difference,
                "early_max_p_value": cfg.early_max_p_value,
            },
        }
    )

    limitations: list[str] = [
        "observational_association_not_causation",
        "confidence_is_evidence_quality_not_success_probability",
    ]
    if not holdout_available:
        limitations.append("no_holdout_validation")
    elif not holdout_pass:
        limitations.append("holdout_not_confirmed")
    if supporting_channels < cfg.min_support_channels:
        limitations.append("limited_independent_channels")
    if dominant_channel:
        limitations.append("dominant_channel")
    if topic_counter is not None:
        limitations.append("topic_concentration")
    if period_counter is not None:
        limitations.append("period_concentration")
    if missing_channel_metrics > 0:
        limitations.append("missing_channel_metrics")
    if estimated_formats * 2 >= max(1, len(discovery_samples)):
        limitations.append("estimated_format")
    if not is_cross_niche:
        limitations.append("single_niche_only")
    if language_count < 2:
        limitations.append("single_language_only")
    if supporting_videos <= 1:
        limitations.append("single_supporting_video")

    observed_facts: dict[str, object] = {
        "dataset_as_of": _iso(dataset.as_of),
        "feature_name": spec.feature_name,
        "feature_kind": spec.feature_kind,
        "split": SPLIT_DISCOVERY,
        "success_n": success_n,
        "control_n": control_n,
        "success_support": success_support,
        "control_support": control_support,
        "success_prevalence": _round(discovery.get("success_prevalence")),
        "control_prevalence": _round(discovery.get("control_prevalence")),
        "prevalence_difference": _round(discovery.get("prevalence_difference")),
        "effect_size": _round(discovery.get("effect_size")),
        "p_value": _round(p_value),
        "adjusted_p_value": _round(q_value),
        "sample_videos": success_n,
        "sample_channels": success_channels,
        "supporting_videos": supporting_videos,
        "supporting_channels": supporting_channels,
        "niche_count": niche_count,
        "language_count": language_count,
        "is_cross_niche": is_cross_niche,
        "evidence_tier": evidence_tier,
        "control_videos": control_n,
        "control_channels": control_channels,
        "holdout_available": holdout_available,
        "holdout_confirmed": holdout_pass if holdout_available else None,
        "holdout_success_n": holdout_success_n,
        "holdout_control_n": holdout_control_n,
        "early_signal": early_signal,
    }
    association = {
        "direction": direction,
        "metric": (
            "mean_difference"
            if spec.feature_kind == "numeric"
            else "risk_difference"
        ),
        "effect_size_metric": (
            "cohen_d" if spec.feature_kind == "numeric" else "odds_ratio"
        ),
        "prevalence_difference": _round(discovery.get("prevalence_difference")),
        "effect_size": _round(discovery.get("effect_size")),
        "ci_low": _round(discovery.get("ci_low")),
        "ci_high": _round(discovery.get("ci_high")),
        "p_value": _round(p_value),
        "adjusted_p_value": _round(q_value),
        "alpha": cfg.alpha,
        "holdout_alpha": cfg.holdout_alpha,
        "holdout_available": holdout_available,
        "holdout_confirmed": holdout_pass if holdout_available else None,
        "channel_independent": channel_independent,
        "niche_count": niche_count,
        "language_count": language_count,
        "is_cross_niche": is_cross_niche,
        "scope": "cross_niche" if is_cross_niche else "niche_specific",
    }
    snapshot_summary = {
        "feature_name": spec.feature_name,
        "feature_kind": spec.feature_kind,
        "mechanic_type": spec.mechanic_type,
        "status": status,
        "validation_status": validation_status,
        "direction": direction,
        "supporting_videos": supporting_videos,
        "supporting_channels": supporting_channels,
        "niche_count": niche_count,
        "language_count": language_count,
        "is_cross_niche": is_cross_niche,
        "evidence_tier": evidence_tier,
        "sample_videos": success_n,
        "control_videos": control_n,
        "adjusted_p_value": _round(q_value),
        "holdout_confirmed": holdout_pass if holdout_available else None,
        "early_signal": early_signal,
    }
    return {
        "spec": spec,
        "definition": definition,
        "status": status,
        "validation_status": validation_status,
        "evidence_tier": evidence_tier,
        "data_confidence": _round(data_confidence),
        "evidence_confidence": _round(evidence_confidence),
        "association_strength": _round(association_strength),
        "replication_confidence": (
            _round(replication_confidence)
            if replication_confidence is not None
            else None
        ),
        "sample_videos": success_n,
        "sample_channels": success_channels,
        "supporting_videos": supporting_videos,
        "supporting_channels": supporting_channels,
        "control_videos": control_n,
        "control_channels": control_channels,
        "niche_count": niche_count,
        "language_count": language_count,
        "is_cross_niche": is_cross_niche,
        "early_signal": bool(early_signal),
        "early_signal_reasons": early_reasons,
        "limitations": limitations,
        "observed_facts": observed_facts,
        "association": association,
        "observations": observations,
        "evidence": evidence,
        "counterexamples": counterexamples,
        "validations": validations,
        "snapshot_summary": snapshot_summary,
    }


def _row_dict(instance: object) -> dict[str, object]:
    table = getattr(type(instance), "__table__")
    return {
        column.name: getattr(instance, column.name)
        for column in table.columns
    }


def _hypothesis_dict(row: PatternHypothesis) -> dict[str, object]:
    return _row_dict(row)


class PatternAnalysisEngine:
    """Builds the as-of dataset, detects associations and persists a run."""

    def __init__(
        self,
        database,
        config=None,
        *,
        analysis_config: PatternAnalysisConfig | None = None,
        clock: Callable[[], datetime] = utc_now,
    ) -> None:
        # Accept either a Database or a Repository instance for convenience.
        self.repository = database if hasattr(database, "db") else None
        if not hasattr(database, "session") and hasattr(database, "db"):
            database = database.db
        if not hasattr(database, "session"):
            raise TypeError("database must provide a .session() context manager")
        self.db = database
        self._clock = clock
        stage8_config = None
        if config is not None and hasattr(config, "pattern_max_videos"):
            stage8_config = config
        self.stage8_config = stage8_config
        if analysis_config is not None:
            self.analysis_config = analysis_config
        elif isinstance(config, PatternAnalysisConfig):
            self.analysis_config = config
        elif stage8_config is not None:
            self.analysis_config = PatternAnalysisConfig.from_stage8_config(
                stage8_config
            )
        else:
            self.analysis_config = PatternAnalysisConfig()
        self.dataset_builder = PatternDatasetBuilder(
            self.db,
            stage8_config,
            analysis_config=self.analysis_config,
            clock=clock,
        )

    def _now(self) -> datetime:
        return to_utc(self._clock())

    # ------------------------------------------------------------------ queries

    def get_run(self, run_id: int) -> dict[str, object] | None:
        with self.db.session() as session:
            row = session.get(PatternRun, int(run_id))
            return None if row is None else _row_dict(row)

    def get_run_by_key(self, run_key: str) -> dict[str, object] | None:
        with self.db.session() as session:
            row = session.scalars(
                select(PatternRun).where(PatternRun.run_key == run_key).limit(1)
            ).first()
            return None if row is None else _row_dict(row)

    def list_runs(self, limit: int = 10) -> list[dict[str, object]]:
        with self.db.session() as session:
            rows = session.scalars(
                select(PatternRun).order_by(PatternRun.id.desc()).limit(int(limit))
            ).all()
            return [_row_dict(row) for row in rows]

    def get_latest_completed_run(self) -> dict[str, object] | None:
        """Return the newest ``completed`` run without loading older history."""

        with self.db.session() as session:
            row = session.scalars(
                select(PatternRun)
                .where(PatternRun.status == "completed")
                .order_by(PatternRun.id.desc())
                .limit(1)
            ).first()
            return None if row is None else _row_dict(row)

    def list_hypotheses(
        self,
        *,
        run_id: int | None = None,
        hypothesis_key: str | None = None,
    ) -> list[dict[str, object]]:
        with self.db.session() as session:
            statement = select(PatternHypothesis)
            if run_id is not None:
                statement = statement.where(
                    PatternHypothesis.pattern_run_id == int(run_id)
                )
            if hypothesis_key is not None:
                statement = statement.where(
                    PatternHypothesis.hypothesis_key == hypothesis_key
                )
            statement = statement.order_by(
                PatternHypothesis.hypothesis_key.asc(),
                PatternHypothesis.version.desc(),
                PatternHypothesis.id.desc(),
            )
            rows = session.scalars(statement).all()
            return [_hypothesis_dict(row) for row in rows]

    def hypothesis_history(self, hypothesis_key: str) -> list[dict[str, object]]:
        with self.db.session() as session:
            rows = session.scalars(
                select(PatternHypothesis)
                .where(PatternHypothesis.hypothesis_key == hypothesis_key)
                .order_by(
                    PatternHypothesis.version.asc(),
                    PatternHypothesis.id.asc(),
                )
            ).all()
            return [_hypothesis_dict(row) for row in rows]

    def get_hypothesis_history(
        self, hypothesis_key: str
    ) -> list[dict[str, object]]:
        return self.hypothesis_history(hypothesis_key)

    def get_hypothesis(self, hypothesis_id: int) -> dict[str, object] | None:
        with self.db.session() as session:
            row = session.get(PatternHypothesis, int(hypothesis_id))
            return None if row is None else _hypothesis_dict(row)

    def _list_run_rows(
        self,
        model,
        *,
        run_id: int | None = None,
        hypothesis_id: int | None = None,
    ) -> list[dict[str, object]]:
        with self.db.session() as session:
            statement = select(model)
            if run_id is not None:
                statement = statement.where(model.pattern_run_id == int(run_id))
            if hypothesis_id is not None:
                statement = statement.where(
                    model.hypothesis_id == int(hypothesis_id)
                )
            rows = session.scalars(statement.order_by(model.id.asc())).all()
            return [_row_dict(row) for row in rows]

    def list_observations(
        self, *, run_id: int | None = None, hypothesis_id: int | None = None
    ) -> list[dict[str, object]]:
        return self._list_run_rows(
            PatternObservation, run_id=run_id, hypothesis_id=hypothesis_id
        )

    def list_evidence(
        self, *, run_id: int | None = None, hypothesis_id: int | None = None
    ) -> list[dict[str, object]]:
        return self._list_run_rows(
            PatternEvidence, run_id=run_id, hypothesis_id=hypothesis_id
        )

    def list_counterexamples(
        self, *, run_id: int | None = None, hypothesis_id: int | None = None
    ) -> list[dict[str, object]]:
        return self._list_run_rows(
            PatternCounterexample, run_id=run_id, hypothesis_id=hypothesis_id
        )

    def list_validations(
        self, *, run_id: int | None = None, hypothesis_id: int | None = None
    ) -> list[dict[str, object]]:
        return self._list_run_rows(
            PatternValidation, run_id=run_id, hypothesis_id=hypothesis_id
        )

    def list_snapshots(
        self, *, run_id: int | None = None, hypothesis_id: int | None = None
    ) -> list[dict[str, object]]:
        with self.db.session() as session:
            statement = select(PatternSnapshot)
            if run_id is not None:
                statement = statement.where(
                    PatternSnapshot.pattern_run_id == int(run_id)
                )
            if hypothesis_id is not None:
                statement = statement.where(
                    PatternSnapshot.hypothesis_id == int(hypothesis_id)
                )
            rows = session.scalars(statement.order_by(PatternSnapshot.id.asc())).all()
            return [_row_dict(row) for row in rows]

    # ---------------------------------------------------------------- analysis

    def analyze(
        self,
        as_of: datetime | None = None,
        config: PatternAnalysisConfig | None = None,
    ) -> PatternAnalysisResult:
        if config is None:
            cfg = self.analysis_config
        elif isinstance(config, PatternAnalysisConfig):
            cfg = config
        elif hasattr(config, "pattern_max_videos"):
            cfg = PatternAnalysisConfig.from_stage8_config(config)
        else:
            raise TypeError(
                "config must be PatternAnalysisConfig or Stage8Config"
            )
        started = time.monotonic()
        dataset = self.dataset_builder.build(as_of=as_of, config=cfg)
        calculated_at = self._now()
        parameters = cfg.parameters()
        run_key = hashlib.sha256(
            canonical_json(
                {
                    "as_of": dataset.as_of.isoformat(),
                    "input_fingerprint": dataset.input_fingerprint,
                    "algorithm_version": cfg.algorithm_version,
                    "parameters": parameters,
                }
            )
        ).hexdigest()

        # A repeated call with identical inputs/parameters reuses the run.
        with self.db.session() as session:
            existing = session.scalars(
                select(PatternRun)
                .where(PatternRun.run_key == run_key)
                .limit(1)
            ).first()
            if existing is not None:
                return self._result_from_existing(
                    session, existing, reused_existing=True
                )

        limitations: list[str] = list(dataset.limitations)
        time_exceeded = False

        def _elapsed() -> float:
            return time.monotonic() - started

        discovery_samples = dataset.samples_for(split=SPLIT_DISCOVERY)
        holdout_samples = dataset.samples_for(split=SPLIT_HOLDOUT)
        fast_discovery = [
            sample for sample in discovery_samples if sample.group == GROUP_FAST
        ]
        control_discovery = [
            sample for sample in discovery_samples if sample.group == GROUP_CONTROL
        ]
        fast_channels = {sample.channel_id for sample in fast_discovery}
        control_channels = {sample.channel_id for sample in control_discovery}
        data_ready = bool(
            len(fast_discovery) >= cfg.min_group_videos
            and len(control_discovery) >= cfg.min_group_videos
            and len(fast_channels) >= cfg.min_group_channels
            and len(control_channels) >= cfg.min_group_channels
        )

        if not data_ready:
            if len(fast_discovery) < cfg.min_group_videos:
                limitations.append("insufficient_fast_growing_videos")
            if len(control_discovery) < cfg.min_group_videos:
                limitations.append("insufficient_control_videos")
            if len(fast_channels) < cfg.min_group_channels:
                limitations.append("insufficient_fast_growing_channels")
            if len(control_channels) < cfg.min_group_channels:
                limitations.append("insufficient_control_channels")
            if not limitations:
                limitations.append("insufficient_data")
            return self._persist_run(
                dataset=dataset,
                cfg=cfg,
                run_key=run_key,
                calculated_at=calculated_at,
                status="insufficient_data",
                parameters=parameters,
                limitations=limitations,
                plans=[],
                extra_summary={
                    "analysis_stage": "dataset_eligibility",
                    "tested_features": 0,
                    "qualified_features": 0,
                    "selected_features": 0,
                },
            )

        if _elapsed() > cfg.max_analysis_seconds:
            time_exceeded = True
            limitations.append("max_analysis_seconds_exceeded")

        # Latest prior hypothesis versions visible at this cutoff are used for
        # lineage and stale-hypothesis updates. Runs with a later as_of are
        # deliberately ignored so a historical calculation cannot learn from
        # future results.
        previous_latest: dict[str, dict[str, object]] = {}
        with self.db.session() as session:
            rows = session.scalars(
                select(PatternHypothesis)
                .join(
                    PatternRun,
                    PatternRun.id == PatternHypothesis.pattern_run_id,
                )
                .where(PatternRun.as_of <= dataset.as_of)
                .order_by(
                    PatternHypothesis.hypothesis_key.asc(),
                    PatternHypothesis.version.desc(),
                    PatternHypothesis.id.desc(),
                )
            ).all()
            for row in rows:
                if row.hypothesis_key in previous_latest:
                    continue
                definition = row.definition if isinstance(row.definition, Mapping) else {}
                previous_latest[row.hypothesis_key] = {
                    "id": int(row.id),
                    "version": int(row.version),
                    "status": row.status,
                    "definition": dict(definition),
                }

        # Candidate feature definitions: all standard factual features plus the
        # most frequent (discovery-only) categorical values for perceptual hash,
        # visual style clusters, palette families and channel branding styles.
        specs: list[_FeatureSpec] = _standard_specs()
        known_spec_keys = {spec.key for spec in specs}
        for categorical_feature in CATEGORICAL_CANDIDATE_FEATURES:
            discovery_counts: dict[str, int] = {}
            for sample in discovery_samples:
                value = sample.features.get(categorical_feature)
                if isinstance(value, str) and value:
                    discovery_counts[value] = discovery_counts.get(value, 0) + 1
            ordered_values = sorted(
                discovery_counts.items(),
                key=lambda item: (-item[1], item[0]),
            )[: cfg.max_phash_candidates]
            for value, count in ordered_values:
                if count < 2:
                    continue
                spec = _make_spec(
                    categorical_feature, "categorical", phash_value=value
                )
                if spec.key in known_spec_keys:
                    continue
                specs.append(spec)
                known_spec_keys.add(spec.key)
        # Recreate previously tracked definitions that are no longer in the
        # standard/candidate list, so their lineage can be updated.
        for key, prior in sorted(previous_latest.items()):
            if key in known_spec_keys:
                continue
            definition = prior.get("definition")
            if not isinstance(definition, Mapping):
                continue
            spec = _spec_from_definition(key, definition)
            if spec is not None:
                specs.append(spec)
                known_spec_keys.add(spec.key)

        tested_specs: list[_FeatureSpec] = []
        discovery_stats: dict[str, dict[str, object]] = {}
        any_valid_feature_data = False
        truncated_by_time = False

        for spec in specs:
            if _elapsed() > cfg.max_analysis_seconds:
                time_exceeded = True
                truncated_by_time = True
                if "max_analysis_seconds_exceeded" not in limitations:
                    limitations.append("max_analysis_seconds_exceeded")
                break
            # Candidate selection uses the discovery split only; holdout is
            # reserved for replication checks after selection.
            discovery_stats_current = _evaluate_split(
                discovery_samples, spec, cfg, bootstrap=True
            )
            discovery_stats[spec.key] = discovery_stats_current
            tested_specs.append(spec)
            if (
                int(discovery_stats_current["success_n"]) >= cfg.min_group_videos
                and int(discovery_stats_current["control_n"]) >= cfg.min_group_videos
                and int(discovery_stats_current["success_channels"])
                >= cfg.min_group_channels
                and int(discovery_stats_current["control_channels"])
                >= cfg.min_group_channels
            ):
                any_valid_feature_data = True

        p_values = [
            _finite_number(discovery_stats[spec.key].get("p_value"))
            for spec in tested_specs
        ]
        adjusted_values = benjamini_hochberg(p_values)
        adjusted_by_key: dict[str, float | None] = {}
        for spec, adjusted in zip(tested_specs, adjusted_values):
            adjusted_by_key[spec.key] = adjusted

        qualified: list[_FeatureSpec] = []
        for spec in tested_specs:
            stats = discovery_stats[spec.key]
            success_n = int(stats.get("success_n") or 0)
            control_n = int(stats.get("control_n") or 0)
            success_channels = int(stats.get("success_channels") or 0)
            control_channels = int(stats.get("control_channels") or 0)
            if (
                success_n < cfg.min_group_videos
                or control_n < cfg.min_group_videos
                or success_channels < cfg.min_group_channels
                or control_channels < cfg.min_group_channels
            ):
                continue
            magnitude = _feature_magnitude(stats, spec)
            if magnitude is None or magnitude < _feature_threshold(spec, cfg):
                continue
            # Both association directions are meaningful; the direction is
            # recorded in definition/observed_facts/association.
            # Candidate supporting evidence must span at least the early
            # channel minimum; full channel independence is assessed later
            # against min_support_channels.
            if spec.feature_kind != "numeric":
                positive_direction = str(stats.get("direction")) != "negative"
                success_records = list(stats.get("_success_records") or [])  # type: ignore[arg-type]
                support_channels = len(
                    {
                        str(item["channel_id"])
                        for item in success_records
                        if _feature_observation(
                            item["sample"],  # type: ignore[arg-type]
                            spec,
                            None,
                            positive_direction,
                        )[2]
                    }
                )
                if support_channels < cfg.early_min_channels:
                    continue
            qualified.append(spec)

        qualified.sort(
            key=lambda spec: (
                -(
                    _feature_magnitude(discovery_stats[spec.key], spec)
                    if _feature_magnitude(discovery_stats[spec.key], spec) is not None
                    else 0.0
                ),
                spec.key,
            )
        )
        if len(qualified) > cfg.max_candidates:
            limitations.append(
                f"max_candidates_limit:{cfg.max_candidates}_of_{len(qualified)}"
            )
            selected = qualified[: cfg.max_candidates]
            truncated_keys = {spec.key for spec in qualified[cfg.max_candidates :]}
        else:
            selected = list(qualified)
            truncated_keys = set()
        if not any_valid_feature_data and not time_exceeded and not previous_latest:
            limitations.append("no_feature_with_sufficient_data")
            return self._persist_run(
                dataset=dataset,
                cfg=cfg,
                run_key=run_key,
                calculated_at=calculated_at,
                status="insufficient_data",
                parameters=parameters,
                limitations=limitations,
                plans=[],
                extra_summary={
                    "analysis_stage": "feature_evaluation",
                    "tested_features": len(tested_specs),
                    "qualified_features": 0,
                    "selected_features": 0,
                },
            )
        if (
            not time_exceeded
            and not selected
            and not truncated_keys
            and not any_valid_feature_data
        ):
            limitations.append("no_feature_with_sufficient_data")

        selected_keys = {spec.key for spec in selected}
        plans: list[dict[str, object]] = []
        holdout_stats_cache: dict[str, dict[str, object]] = {}

        def _holdout_for(spec: _FeatureSpec) -> dict[str, object] | None:
            if spec.key in holdout_stats_cache:
                cached = holdout_stats_cache[spec.key]
                return cached if cached else None
            if not holdout_samples:
                holdout_stats_cache[spec.key] = {}
                return None
            stats = _evaluate_split(
                holdout_samples, spec, cfg, bootstrap=True
            )
            holdout_stats_cache[spec.key] = stats
            return stats

        def _all_stats_for(spec: _FeatureSpec) -> dict[str, object]:
            return _evaluate_split(dataset.samples, spec, cfg, bootstrap=True)

        # Selected candidate hypotheses.
        for spec in selected:
            if _elapsed() > cfg.max_analysis_seconds:
                time_exceeded = True
                if "max_analysis_seconds_exceeded" not in limitations:
                    limitations.append("max_analysis_seconds_exceeded")
                break
            discovery = discovery_stats[spec.key]
            if spec.key in holdout_stats_cache and holdout_stats_cache[spec.key]:
                holdout = holdout_stats_cache[spec.key]
            else:
                holdout = _holdout_for(spec)
            all_stats = _all_stats_for(spec)
            plans.append(
                _plan_hypothesis(
                    spec,
                    dataset=dataset,
                    cfg=cfg,
                    discovery=discovery,
                    holdout=holdout,
                    all_stats=all_stats,
                    adjusted_p_value=adjusted_by_key.get(spec.key),
                )
            )

        # Previously tracked hypotheses that did not qualify now get a new
        # version with weakened/rejected/insufficient_data status.
        if not time_exceeded:
            for spec in specs:
                key = spec.key
                if key in selected_keys or key in truncated_keys:
                    continue
                prior = previous_latest.get(key)
                if prior is None:
                    continue
                discovery = discovery_stats.get(key)
                holdout = _holdout_for(spec) if discovery is not None else None
                all_stats = _all_stats_for(spec) if discovery is not None else None
                prior_definition = (
                    prior.get("definition")
                    if isinstance(prior.get("definition"), Mapping)
                    else {}
                )
                plans.append(
                    _plan_hypothesis(
                        spec,
                        dataset=dataset,
                        cfg=cfg,
                        discovery=discovery,
                        holdout=holdout,
                        all_stats=all_stats,
                        adjusted_p_value=adjusted_by_key.get(key),
                        stale_reason="not_selected",
                        previous_direction=(
                            str(prior_definition.get("direction"))
                            if prior_definition.get("direction") is not None
                            else None
                        ),
                    )
                )

        if not time_exceeded and not selected and not plans and not truncated_keys:
            limitations.append("no_candidates_met_thresholds")
        if time_exceeded:
            status = "partial"
        else:
            status = "completed"

        return self._persist_run(
            dataset=dataset,
            cfg=cfg,
            run_key=run_key,
            calculated_at=calculated_at,
            status=status,
            parameters=parameters,
            limitations=limitations,
            plans=plans,
            extra_summary={
                "analysis_stage": "association_detection",
                "tested_features": len(tested_specs),
                "qualified_features": len(qualified),
                "selected_features": len(selected),
                "truncated_features": len(truncated_keys),
                "time_exceeded": time_exceeded,
                "truncated_by_time": truncated_by_time,
            },
        )

    # Convenience aliases used by other engines/CLI callers.
    def run(
        self,
        as_of: datetime | None = None,
        config: PatternAnalysisConfig | None = None,
    ) -> PatternAnalysisResult:
        return self.analyze(as_of=as_of, config=config)

    def calculate(
        self,
        as_of: datetime | None = None,
        config: PatternAnalysisConfig | None = None,
    ) -> PatternAnalysisResult:
        return self.analyze(as_of=as_of, config=config)

    def detect_patterns(
        self,
        as_of: datetime | None = None,
        config: PatternAnalysisConfig | None = None,
    ) -> PatternAnalysisResult:
        return self.analyze(as_of=as_of, config=config)

    # -------------------------------------------------------------- persistence

    def _result_from_existing(
        self,
        session,
        run: PatternRun,
        *,
        reused_existing: bool,
    ) -> PatternAnalysisResult:
        hypotheses = session.scalars(
            select(PatternHypothesis)
            .where(PatternHypothesis.pattern_run_id == int(run.id))
            .order_by(PatternHypothesis.id.asc())
        ).all()
        observations = session.scalars(
            select(PatternObservation.id)
            .where(PatternObservation.pattern_run_id == int(run.id))
            .order_by(PatternObservation.id.asc())
        ).all()
        evidence = session.scalars(
            select(PatternEvidence.id)
            .where(PatternEvidence.pattern_run_id == int(run.id))
            .order_by(PatternEvidence.id.asc())
        ).all()
        counterexamples = session.scalars(
            select(PatternCounterexample.id)
            .where(PatternCounterexample.pattern_run_id == int(run.id))
            .order_by(PatternCounterexample.id.asc())
        ).all()
        validations = session.scalars(
            select(PatternValidation.id)
            .where(PatternValidation.pattern_run_id == int(run.id))
            .order_by(PatternValidation.id.asc())
        ).all()
        snapshots = session.scalars(
            select(PatternSnapshot.id)
            .where(PatternSnapshot.pattern_run_id == int(run.id))
            .order_by(PatternSnapshot.id.asc())
        ).all()
        return PatternAnalysisResult(
            run_id=int(run.id),
            run_key=str(run.run_key),
            calculated_at=to_utc(run.calculated_at),
            as_of=to_utc(run.as_of),
            algorithm_version=str(run.algorithm_version),
            status=str(run.status),
            input_fingerprint=str(run.input_fingerprint),
            parameters=dict(run.parameters or {}),
            dataset_summary=dict(run.dataset_summary or {}),
            limitations=list(run.limitations or []),
            hypotheses=[_hypothesis_dict(row) for row in hypotheses],
            hypothesis_ids=[int(row.id) for row in hypotheses],
            observation_ids=[int(value) for value in observations],
            evidence_ids=[int(value) for value in evidence],
            counterexample_ids=[int(value) for value in counterexamples],
            validation_ids=[int(value) for value in validations],
            snapshot_ids=[int(value) for value in snapshots],
            reused_existing=reused_existing,
        )

    def _persist_run(
        self,
        *,
        dataset: PatternDataset,
        cfg: PatternAnalysisConfig,
        run_key: str,
        calculated_at: datetime,
        status: str,
        parameters: dict[str, object],
        limitations: list[str],
        plans: list[dict[str, object]],
        extra_summary: dict[str, object],
    ) -> PatternAnalysisResult:
        dataset_summary = dict(dataset.summary())
        dataset_summary.update(extra_summary)
        with self.db.session() as session:
            existing = session.scalars(
                select(PatternRun)
                .where(PatternRun.run_key == run_key)
                .limit(1)
            ).first()
            if existing is not None:
                return self._result_from_existing(
                    session, existing, reused_existing=True
                )

            run = PatternRun(
                run_key=run_key,
                calculated_at=calculated_at,
                as_of=dataset.as_of,
                algorithm_version=cfg.algorithm_version,
                input_fingerprint=dataset.input_fingerprint,
                parameters=parameters,
                status=status,
                dataset_summary=dataset_summary,
                limitations=limitations,
                created_at=calculated_at,
            )
            session.add(run)
            session.flush()
            run_id = int(run.id)

            # Re-read latest as_of-visible hypotheses in this transaction for
            # lineage. Version numbers are globally monotonic per key so
            # out-of-order historical runs cannot collide on version.
            latest_prior: dict[str, int] = {}
            prior_rows = session.scalars(
                select(PatternHypothesis)
                .join(
                    PatternRun,
                    PatternRun.id == PatternHypothesis.pattern_run_id,
                )
                .where(
                    PatternRun.id != run_id,
                    PatternRun.as_of <= dataset.as_of,
                )
                .order_by(
                    PatternHypothesis.hypothesis_key.asc(),
                    PatternHypothesis.version.desc(),
                    PatternHypothesis.id.desc(),
                )
            ).all()
            for row in prior_rows:
                if row.hypothesis_key in latest_prior:
                    continue
                latest_prior[row.hypothesis_key] = int(row.id)
            global_max_versions: dict[str, int] = {
                str(key): int(version or 0)
                for key, version in session.execute(
                    select(
                        PatternHypothesis.hypothesis_key,
                        func.max(PatternHypothesis.version),
                    ).group_by(PatternHypothesis.hypothesis_key)
                ).all()
            }

            observation_ids: list[int] = []
            evidence_ids: list[int] = []
            counterexample_ids: list[int] = []
            validation_ids: list[int] = []
            snapshot_ids: list[int] = []
            hypothesis_ids: list[int] = []
            persisted_hypotheses: list[PatternHypothesis] = []

            for plan in plans:
                spec: _FeatureSpec = plan["spec"]  # type: ignore[assignment]
                parent_id = latest_prior.get(spec.key)
                version = int(global_max_versions.get(spec.key, 0)) + 1
                hypothesis = PatternHypothesis(
                    hypothesis_key=spec.key,
                    version=version,
                    parent_hypothesis_id=parent_id,
                    pattern_run_id=run_id,
                    name=spec.name,
                    mechanic_type=spec.mechanic_type,
                    description=spec.description,
                    definition=plan["definition"],
                    observed_facts=plan["observed_facts"],
                    association=plan["association"],
                    status=plan["status"],
                    validation_status=plan["validation_status"],
                    data_confidence=plan["data_confidence"],
                    evidence_confidence=plan["evidence_confidence"],
                    association_strength=plan["association_strength"],
                    replication_confidence=plan["replication_confidence"],
                    sample_videos=int(plan["sample_videos"]),
                    sample_channels=int(plan["sample_channels"]),
                    supporting_videos=int(plan["supporting_videos"]),
                    supporting_channels=int(plan["supporting_channels"]),
                    control_videos=int(plan["control_videos"]),
                    control_channels=int(plan["control_channels"]),
                    niche_count=int(plan.get("niche_count") or 0),
                    language_count=int(plan.get("language_count") or 0),
                    is_cross_niche=bool(plan.get("is_cross_niche", False)),
                    evidence_tier=plan.get("evidence_tier"),
                    early_signal=bool(plan["early_signal"]),
                    early_signal_reasons=list(plan["early_signal_reasons"] or []),
                    limitations=list(plan["limitations"] or []),
                    created_at=calculated_at,
                )
                session.add(hypothesis)
                session.flush()
                hypothesis_id = int(hypothesis.id)
                hypothesis_ids.append(hypothesis_id)
                persisted_hypotheses.append(hypothesis)
                latest_prior[spec.key] = hypothesis_id
                global_max_versions[spec.key] = version

                for observation in plan["observations"]:
                    row = PatternObservation(
                        hypothesis_id=hypothesis_id,
                        pattern_run_id=run_id,
                        feature_name=observation["feature_name"],
                        feature_kind=observation["feature_kind"],
                        split=observation["split"],
                        success_n=int(observation["success_n"]),
                        success_channels=int(observation["success_channels"]),
                        success_support=int(observation["success_support"]),
                        success_prevalence=observation["success_prevalence"],
                        control_n=int(observation["control_n"]),
                        control_channels=int(observation["control_channels"]),
                        control_support=int(observation["control_support"]),
                        control_prevalence=observation["control_prevalence"],
                        prevalence_difference=observation["prevalence_difference"],
                        effect_size=observation["effect_size"],
                        ci_low=observation["ci_low"],
                        ci_high=observation["ci_high"],
                        p_value=observation["p_value"],
                        adjusted_p_value=observation["adjusted_p_value"],
                        robustness=observation["robustness"],
                        data_quality=observation["data_quality"],
                        created_at=calculated_at,
                    )
                    session.add(row)
                    session.flush()
                    observation_ids.append(int(row.id))

                for evidence in plan["evidence"]:
                    row = PatternEvidence(
                        hypothesis_id=hypothesis_id,
                        pattern_run_id=run_id,
                        video_id=evidence["video_id"],
                        channel_id=evidence["channel_id"],
                        role=evidence["role"],
                        group_name=evidence["group_name"],
                        feature_name=evidence["feature_name"],
                        has_feature=bool(evidence["has_feature"]),
                        explanation=evidence["explanation"],
                        details=evidence["details"],
                        created_at=calculated_at,
                    )
                    session.add(row)
                    session.flush()
                    evidence_ids.append(int(row.id))

                for counterexample in plan["counterexamples"]:
                    row = PatternCounterexample(
                        hypothesis_id=hypothesis_id,
                        pattern_run_id=run_id,
                        video_id=counterexample.get("video_id"),
                        channel_id=counterexample.get("channel_id"),
                        category=counterexample["category"],
                        reason=counterexample["reason"],
                        metrics=counterexample.get("metrics"),
                        created_at=calculated_at,
                    )
                    session.add(row)
                    session.flush()
                    counterexample_ids.append(int(row.id))

                for validation in plan["validations"]:
                    row = PatternValidation(
                        hypothesis_id=hypothesis_id,
                        pattern_run_id=run_id,
                        method=validation["method"],
                        split=validation["split"],
                        passed=validation.get("passed"),
                        statistic_name=validation.get("statistic_name"),
                        statistic_value=validation.get("statistic_value"),
                        p_value=validation.get("p_value"),
                        adjusted_p_value=validation.get("adjusted_p_value"),
                        ci_low=validation.get("ci_low"),
                        ci_high=validation.get("ci_high"),
                        details=validation.get("details"),
                        created_at=calculated_at,
                    )
                    session.add(row)
                    session.flush()
                    validation_ids.append(int(row.id))

                snapshot = PatternSnapshot(
                    pattern_run_id=run_id,
                    hypothesis_id=hypothesis_id,
                    hypothesis_key=spec.key,
                    as_of=dataset.as_of,
                    status=plan["status"],
                    data_confidence=plan["data_confidence"],
                    evidence_confidence=plan["evidence_confidence"],
                    summary=plan["snapshot_summary"],
                    created_at=calculated_at,
                )
                session.add(snapshot)
                session.flush()
                snapshot_ids.append(int(snapshot.id))

            session.flush()
            return PatternAnalysisResult(
                run_id=run_id,
                run_key=run_key,
                calculated_at=calculated_at,
                as_of=dataset.as_of,
                algorithm_version=cfg.algorithm_version,
                status=status,
                input_fingerprint=dataset.input_fingerprint,
                parameters=parameters,
                dataset_summary=dataset_summary,
                limitations=list(limitations),
                hypotheses=[_hypothesis_dict(row) for row in persisted_hypotheses],
                hypothesis_ids=hypothesis_ids,
                observation_ids=observation_ids,
                evidence_ids=evidence_ids,
                counterexample_ids=counterexample_ids,
                validation_ids=validation_ids,
                snapshot_ids=snapshot_ids,
                reused_existing=False,
            )


# Compatibility aliases: callers in later Stage 8.3 blocks may use any of the
# natural names for the engine.
PatternAnalyzer = PatternAnalysisEngine
PatternDetector = PatternAnalysisEngine
PatternDetectionEngine = PatternAnalysisEngine
PatternEngine = PatternAnalysisEngine
ViralPatternAnalyzer = PatternAnalysisEngine
PatternAnalysisService = PatternAnalysisEngine


def analyze_patterns(
    database,
    as_of: datetime | None = None,
    config: PatternAnalysisConfig | None = None,
    *,
    stage8_config=None,
    clock: Callable[[], datetime] = utc_now,
) -> PatternAnalysisResult:
    analysis_config = (
        config
        if config is not None
        and (
            isinstance(config, PatternAnalysisConfig)
            or hasattr(config, "pattern_max_videos")
        )
        else None
    )
    effective_stage8 = stage8_config
    if effective_stage8 is None and config is not None and hasattr(
        config, "pattern_max_videos"
    ):
        effective_stage8 = config
    engine = PatternAnalysisEngine(
        database,
        effective_stage8,
        analysis_config=(
            analysis_config
            if isinstance(analysis_config, PatternAnalysisConfig)
            else None
        ),
        clock=clock,
    )
    return engine.analyze(
        as_of=as_of,
        config=(
            analysis_config
            if isinstance(analysis_config, PatternAnalysisConfig)
            else None
        ),
    )


def run_pattern_analysis(
    database,
    as_of: datetime | None = None,
    config: PatternAnalysisConfig | None = None,
    *,
    stage8_config=None,
    clock: Callable[[], datetime] = utc_now,
) -> PatternAnalysisResult:
    return analyze_patterns(
        database,
        as_of=as_of,
        config=config,
        stage8_config=stage8_config,
        clock=clock,
    )


def detect_patterns(
    database,
    as_of: datetime | None = None,
    config: PatternAnalysisConfig | None = None,
    *,
    stage8_config=None,
    clock: Callable[[], datetime] = utc_now,
) -> PatternAnalysisResult:
    return analyze_patterns(
        database,
        as_of=as_of,
        config=config,
        stage8_config=stage8_config,
        clock=clock,
    )


calculate_patterns = analyze_patterns
analyze = analyze_patterns


__all__ = [
    "ALGORITHM_VERSION",
    "HYPOTHESIS_STATUSES",
    "PATTERN_ALGORITHM_VERSION",
    "PatternAnalysisConfig",
    "PatternAnalysisEngine",
    "PatternAnalysisResult",
    "PatternAnalysisService",
    "PatternAnalyzer",
    "PatternDataset",
    "PatternDatasetBuilder",
    "PatternDetectionEngine",
    "PatternDetector",
    "PatternEngine",
    "RUN_STATUSES",
    "SPLIT_ALL",
    "ViralPatternAnalyzer",
    "analyze",
    "analyze_patterns",
    "calculate_patterns",
    "detect_patterns",
    "run_pattern_analysis",
]

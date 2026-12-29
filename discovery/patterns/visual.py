"""Deterministic, local visual descriptors for thumbnails and channel branding.

Only Pillow is used. The descriptors are factual measurements of the image
(layout, palette, edge density, colourfulness and a broad skin-tone heuristic).
The skin-tone signal is a coarse proxy for a person-like region, not face
recognition, identity recognition or a claim about content quality.
"""
from __future__ import annotations

import colorsys
import math
from collections.abc import Mapping

from PIL import Image


def _round(value: float, digits: int = 6) -> float:
    if not math.isfinite(value):
        return 0.0
    return round(float(value), digits)


def _clamp01(value: float) -> float:
    return max(0.0, min(1.0, float(value)))


def _bucket(value: float, low: float, high: float, names=("low", "mid", "high")) -> str:
    if value < low:
        return names[0]
    if value > high:
        return names[2]
    return names[1]


def _is_skin_pixel(r: int, g: int, b: int) -> bool:
    """Broad RGB skin-tone heuristic (deliberately conservative)."""

    maximum = max(r, g, b)
    minimum = min(r, g, b)
    return (
        r > 95
        and g > 40
        and b > 20
        and (maximum - minimum) > 15
        and abs(r - g) > 15
        and r > g
        and r > b
    )


def analyze_image(image: Image.Image) -> dict[str, object]:
    """Return factual visual descriptors for one decoded image."""

    rgb = image.convert("RGB")
    original_width, original_height = rgb.size
    # Work on a bounded small grid; deterministic and cheap for local use.
    work = rgb.copy()
    work.thumbnail((64, 64), Image.Resampling.BILINEAR)
    width, height = work.size
    if width < 3 or height < 3:
        width, height = max(3, width), max(3, height)
        work = work.resize((width, height), Image.Resampling.BILINEAR)
    flattened = getattr(work, "get_flattened_data", None)
    pixels = list(flattened()) if callable(flattened) else list(work.getdata())

    luma_values: list[float] = []
    sat_values: list[float] = []
    skin_pixels = 0
    skin_zones = {"left": 0, "center": 0, "right": 0}
    zone_counts = {"left": 0, "center": 0, "right": 0}
    hue_bins: list[float] = [0.0] * 12
    sats: list[float] = []
    rg_vals: list[float] = []
    yb_vals: list[float] = []
    warm_weight = 0.0
    cool_weight = 0.0

    for index, (r, g, b) in enumerate(pixels):
        y = 0.299 * r + 0.587 * g + 0.114 * b
        mx = max(r, g, b)
        mn = min(r, g, b)
        sat = 0.0 if mx == 0 else (mx - mn) / float(mx)
        luma_values.append(y)
        sat_values.append(sat * 255.0)
        sats.append((r, g, b))
        rg_vals.append(float(r) - float(g))
        yb_vals.append(0.5 * (float(r) + float(g)) - float(b))
        x = index % width
        zone = "left" if x < width / 3 else "center" if x < 2 * width / 3 else "right"
        zone_counts[zone] += 1
        if _is_skin_pixel(r, g, b):
            skin_pixels += 1
            skin_zones[zone] += 1
        if (mx - mn) >= 25:
            hue, _, _ = colorsys.rgb_to_hsv(r / 255.0, g / 255.0, b / 255.0)
            hue_bins[min(11, int(hue * 12))] += 1.0
            if r - b >= 18:
                warm_weight += 1.0
            elif b - r >= 18:
                cool_weight += 1.0

    count = max(1, len(pixels))
    mean_luma = sum(luma_values) / count
    var_luma = sum((item - mean_luma) ** 2 for item in luma_values) / count
    std_luma = math.sqrt(var_luma)
    mean_sat = sum(sat_values) / count
    mean_r = sum(item[0] for item in sats) / count
    mean_g = sum(item[1] for item in sats) / count
    mean_b = sum(item[2] for item in sats) / count
    std_r = math.sqrt(sum((item[0] - mean_r) ** 2 for item in sats) / count)
    std_g = math.sqrt(sum((item[1] - mean_g) ** 2 for item in sats) / count)
    std_b = math.sqrt(sum((item[2] - mean_b) ** 2 for item in sats) / count)
    mean_rg = sum(rg_vals) / count
    mean_yb = sum(yb_vals) / count
    std_rg = math.sqrt(sum((item - mean_rg) ** 2 for item in rg_vals) / count)
    std_yb = math.sqrt(sum((item - mean_yb) ** 2 for item in yb_vals) / count)
    colorfulness = (
        math.sqrt(std_rg ** 2 + std_yb ** 2)
        + 0.3 * math.sqrt(mean_rg ** 2 + mean_yb ** 2)
    )

    # Edge density on luma with 3x3 region aggregates.
    edge_threshold = 26.0
    edge_pixels = 0
    edge_zones = {
        "left": [0, 0],
        "right": [0, 0],
        "top": [0, 0],
        "bottom": [0, 0],
        "center": [0, 0],
    }
    for y in range(height - 1):
        row = y * width
        next_row = (y + 1) * width
        for x in range(width - 1):
            current = luma_values[row + x]
            dx = abs(current - luma_values[row + x + 1])
            dy = abs(current - luma_values[next_row + x])
            if max(dx, dy) >= edge_threshold:
                edge_pixels += 1
                if x < width / 3:
                    edge_zones["left"][0] += 1
                elif x >= 2 * width / 3:
                    edge_zones["right"][0] += 1
                if y < height / 3:
                    edge_zones["top"][0] += 1
                elif y >= 2 * height / 3:
                    edge_zones["bottom"][0] += 1
                if width / 3 <= x < 2 * width / 3 and height / 3 <= y < 2 * height / 3:
                    edge_zones["center"][0] += 1
            # denominators per region are approximated by fine grid shares
    edge_denominator = max(1, (width - 1) * (height - 1))
    edge_density = edge_pixels / edge_denominator
    third_area = max(1, (width // 3) * (height - 1))
    center_area = max(1, (width - width // 3 - width // 3) * (height - height // 3 - height // 3))
    left_edge = min(1.0, edge_zones["left"][0] / third_area)
    right_edge = min(1.0, edge_zones["right"][0] / third_area)
    top_area = max(1, (height // 3) * (width - 1))
    bottom_area = max(1, (height // 3) * (width - 1))
    top_edge = min(1.0, edge_zones["top"][0] / top_area)
    bottom_edge = min(1.0, edge_zones["bottom"][0] / bottom_area)
    center_edge = min(1.0, edge_zones["center"][0] / center_area)

    # Salience-based focus zone using edge + saturation/luma deviation.
    grid_w, grid_h = 3, 3
    cell_edges = [[0.0] * grid_w for _ in range(grid_h)]
    cell_pixels = [[0] * grid_w for _ in range(grid_h)]
    cell_sat = [[0.0] * grid_w for _ in range(grid_h)]
    for index, (r, g, b) in enumerate(pixels):
        x = index % width
        y = index // width
        gx = min(grid_w - 1, int(x * grid_w / width))
        gy = min(grid_h - 1, int(y * grid_h / height))
        cell_pixels[gy][gx] += 1
        cell_sat[gy][gx] += sat_values[index]
        if x < width - 1 and y < height - 1:
            current = luma_values[index]
            dx = abs(current - luma_values[index + 1])
            dy = abs(current - luma_values[index + width])
            cell_edges[gy][gx] += max(dx, dy)
    cell_score: list[list[float]] = [[0.0] * grid_w for _ in range(grid_h)]
    for gy in range(grid_h):
        for gx in range(grid_w):
            n = max(1, cell_pixels[gy][gx])
            edge_norm = _clamp01(cell_edges[gy][gx] / n / 60.0)
            sat_norm = _clamp01(cell_sat[gy][gx] / n / 255.0)
            cell_score[gy][gx] = 0.65 * edge_norm + 0.35 * sat_norm
    center_score = cell_score[1][1]
    thirds_score = max(
        cell_score[0][0], cell_score[0][2], cell_score[2][0], cell_score[2][2]
    )
    border_values = [
        cell_score[0][0], cell_score[0][1], cell_score[0][2],
        cell_score[1][0], cell_score[1][2],
        cell_score[2][0], cell_score[2][1], cell_score[2][2],
    ]
    border_mean = sum(border_values) / len(border_values)
    if center_score >= max(thirds_score, border_mean) * 1.15:
        focus_zone = "center"
    elif thirds_score >= max(center_score, border_mean) * 1.15:
        focus_zone = "rule_of_thirds"
    else:
        focus_zone = "balanced"

    total_hue_weight = sum(hue_bins)
    if total_hue_weight < max(1.0, count * 0.08):
        hue_family = "neutral"
    else:
        dominant_bin = max(range(12), key=lambda idx: (hue_bins[idx], -idx))
        if dominant_bin in {11, 0}:
            hue_family = "red"
        elif dominant_bin in {1}:
            hue_family = "orange"
        elif dominant_bin in {2, 3}:
            hue_family = "yellow_green"
        elif dominant_bin in {4, 5}:
            hue_family = "green"
        elif dominant_bin in {6, 7}:
            hue_family = "cyan_blue"
        elif dominant_bin in {8, 9}:
            hue_family = "blue_purple"
        else:
            hue_family = "magenta_pink"

    skin_share = skin_pixels / count
    skin_zone = None
    if skin_share >= 0.05:
        skin_zone = max(skin_zones, key=lambda key: skin_zones[key])
    luma_label = "dark" if mean_luma <= 64 else "bright" if mean_luma >= 160 else "mid"
    saturation_label = (
        "low" if mean_sat <= 64 else "high" if mean_sat >= 150 else "medium"
    )
    contrast_label = (
        "low" if std_luma <= 25 else "high" if std_luma >= 55 else "medium"
    )
    edge_label = (
        "sparse" if edge_density <= 0.08 else "dense" if edge_density >= 0.22 else "medium"
    )
    person_label = f"person_{skin_zone}" if skin_zone else "no_person_signal"
    style_cluster = "|".join(
        (
            hue_family,
            luma_label,
            saturation_label,
            contrast_label,
            focus_zone,
            edge_label,
        )
    )

    return {
        "visual_schema_version": "visual-style-v1",
        "width": original_width,
        "height": original_height,
        "aspect_ratio": _round(original_width / max(1, original_height)),
        "colorfulness": _round(colorfulness, 4),
        "edge_density": _round(edge_density, 6),
        "left_edge_density": _round(left_edge, 6),
        "right_edge_density": _round(right_edge, 6),
        "top_edge_density": _round(top_edge, 6),
        "bottom_edge_density": _round(bottom_edge, 6),
        "center_edge_density": _round(center_edge, 6),
        "center_salience": _round(center_score, 6),
        "thirds_salience": _round(thirds_score, 6),
        "border_salience": _round(border_mean, 6),
        "composition_focus": focus_zone,
        "dominant_hue_family": hue_family,
        "warm_share": _round(warm_weight / total_hue_weight, 4) if total_hue_weight else 0.0,
        "cool_share": _round(cool_weight / total_hue_weight, 4) if total_hue_weight else 0.0,
        "skin_tone_share": _round(skin_share, 6),
        "skin_zone": skin_zone,
        "person_region_signal": skin_zone is not None,
        "visual_style_cluster": style_cluster,
        "luma_label": luma_label,
        "saturation_label": saturation_label,
        "contrast_label": contrast_label,
        "edge_label": edge_label,
        "person_region_label": person_label,
    }


def _style_cluster_from_result(result: Mapping[str, object]) -> str | None:
    value = result.get("visual_style_cluster")
    if isinstance(value, str) and value:
        return value
    return None


def derive_channel_features(result: Mapping[str, object], kind: str) -> dict[str, object]:
    """Translate raw image descriptors into pattern-analysis features."""

    prefix = f"channel_{kind}_"
    brightness = str(result.get("luma_label") or "")
    contrast = str(result.get("contrast_label") or "")
    saturation = str(result.get("saturation_label") or "")
    composition = str(result.get("composition_focus") or "")
    hue = str(result.get("dominant_hue_family") or "")
    colorfulness = result.get("colorfulness")
    skin = result.get("skin_tone_share")
    features: dict[str, object] = {}
    cluster = _style_cluster_from_result(result)
    if cluster:
        features[f"{prefix}style_cluster"] = cluster
    features[f"{prefix}bright"] = brightness == "bright"
    features[f"{prefix}high_contrast"] = contrast == "high"
    features[f"{prefix}high_saturation"] = saturation == "high"
    features[f"{prefix}centered_focus"] = composition == "center"
    features[f"{prefix}warm_palette"] = hue in {
        "red", "orange", "yellow_green", "magenta_pink"
    }
    if isinstance(colorfulness, (int, float)) and not isinstance(colorfulness, bool):
        features[f"{prefix}colorful"] = float(colorfulness) >= 40.0
    if isinstance(skin, (int, float)) and not isinstance(skin, bool):
        features[f"{prefix}person_region"] = float(skin) >= 0.05
    return features


__all__ = ["analyze_image", "derive_channel_features"]

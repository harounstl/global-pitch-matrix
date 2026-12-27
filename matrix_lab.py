from __future__ import annotations

import csv
import io
from dataclasses import dataclass

REQUIRED_COLUMNS = [
    "game_id",
    "game_date",
    "league_name",
    "country",
    "home_team",
    "away_team",
    "ft_line",
    "ft_pick",
    "ft_conf",
    "matrix_index",
    "prob_1",
    "prob_x",
    "prob_2",
    "status_short",
]


@dataclass
class LabWeights:
    matrix_weight: float = 0.45
    spread_weight: float = 0.35
    draw_penalty: float = 0.20
    exclude_countries: tuple[str, ...] = ("Ivory-Coast",)
    min_score: float = 0.0


def _to_float(value: str | None, default: float = 0.0) -> float:
    if value is None or value == "":
        return default
    try:
        return float(value)
    except ValueError:
        return default


def analyze_csv_bytes(csv_bytes: bytes, weights: LabWeights | None = None) -> dict:
    cfg = weights or LabWeights()
    excluded = {c.strip().lower() for c in cfg.exclude_countries}

    reader = csv.DictReader(io.StringIO(csv_bytes.decode("utf-8-sig")))
    fieldnames = reader.fieldnames or []
    missing_columns = [col for col in REQUIRED_COLUMNS if col not in fieldnames]

    rows: list[dict] = []
    skipped_countries = 0
    ft_conf_values: list[float] = []

    for raw in reader:
        country = (raw.get("country") or "").strip()
        if country.lower() in excluded:
            skipped_countries += 1
            continue

        matrix_idx = _to_float(raw.get("matrix_index"))
        p1 = _to_float(raw.get("prob_1"))
        px = _to_float(raw.get("prob_x"))
        p2 = _to_float(raw.get("prob_2"))
        ft_conf = _to_float(raw.get("ft_conf"))
        ft_conf_values.append(ft_conf)

        decisive_spread = abs(p1 - p2)
        lab_score = round(
            (matrix_idx * cfg.matrix_weight)
            + (decisive_spread * cfg.spread_weight)
            - (px * cfg.draw_penalty),
            2,
        )

        rows.append(
            {
                "game_id": raw.get("game_id", ""),
                "game_date": raw.get("game_date", ""),
                "country": country,
                "league_name": raw.get("league_name", ""),
                "fixture": f"{raw.get('home_team', '')} vs {raw.get('away_team', '')}",
                "status_short": raw.get("status_short", ""),
                "ft_line": raw.get("ft_line", ""),
                "ft_pick": raw.get("ft_pick", ""),
                "ft_conf": ft_conf,
                "matrix_index": matrix_idx,
                "prob_1": p1,
                "prob_x": px,
                "prob_2": p2,
                "lab_score": lab_score,
                "passes_threshold": lab_score >= cfg.min_score,
            }
        )

    rows.sort(key=lambda r: r["lab_score"], reverse=True)
    qualified = [r for r in rows if r["passes_threshold"]]
    flat_confidence_warning = (
        len(set(ft_conf_values)) <= 1 if ft_conf_values else False
    )

    return {
        "missing_columns": missing_columns,
        "flat_confidence_warning": flat_confidence_warning,
        "total_parsed": len(rows) + skipped_countries,
        "skipped_by_region": skipped_countries,
        "evaluated": len(rows),
        "qualified_count": len(qualified),
        "rows": rows,
    }

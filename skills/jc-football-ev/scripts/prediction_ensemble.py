#!/usr/bin/env python3
"""Auditable probability ensemble with source-lineage double-count guards."""

from __future__ import annotations

import math
import re
from collections import defaultdict
from typing import Any, Iterable

from fetch_model_ratings import match_key
from football_models import (
    btts,
    handicap_one_x_two,
    lambdas_from_elo,
    one_x_two,
    over_under,
    score_matrix,
    spread_cover,
    total_goals_distribution,
)


BUCKET_CAPS = {
    "structural": 0.55,
    "bookmaker": 0.35,
    "prediction_market": 0.25,
    "verified_context": 0.10,
}


def _number(value: Any) -> float | None:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if math.isfinite(number) else None


def normalize_1x2(mapping: dict[str, Any]) -> dict[str, float] | None:
    values = {
        "home": _number(mapping.get("home", mapping.get("p_home", mapping.get("p_a_win")))),
        "draw": _number(mapping.get("draw", mapping.get("p_draw"))),
        "away": _number(mapping.get("away", mapping.get("p_away", mapping.get("p_b_win")))),
    }
    if any(value is None or value < 0 for value in values.values()):
        return None
    total = sum(value for value in values.values() if value is not None)
    if total <= 0:
        return None
    return {key: float(value) / total for key, value in values.items()}


def source(
    *,
    name: str,
    probabilities: dict[str, Any],
    bucket: str,
    lineage_id: str,
    reliability: float = 0.5,
    venue: str | None = None,
    uses_market_data: bool = False,
    information_family: str | None = None,
    confidence_intervals: dict[str, Any] | None = None,
    provenance: dict[str, Any] | None = None,
) -> dict[str, Any] | None:
    normalized = normalize_1x2(probabilities)
    if normalized is None:
        return None
    lineage_id = str(lineage_id or "").strip()
    if not lineage_id:
        return None
    intervals = None
    if isinstance(confidence_intervals, dict):
        candidate: dict[str, list[float]] = {}
        for key in ("home", "draw", "away"):
            value = confidence_intervals.get(key)
            if not isinstance(value, (list, tuple)) or len(value) != 2:
                candidate = {}
                break
            low, high = _number(value[0]), _number(value[1])
            if low is None or high is None or not 0 <= low <= high <= 1:
                candidate = {}
                break
            candidate[key] = [low, high]
        intervals = candidate or None
    return {
        "name": name,
        "probabilities": normalized,
        "bucket": bucket,
        "lineage_id": lineage_id,
        "information_family": str(
            information_family
            or ("market_consensus" if uses_market_data else bucket)
        ),
        "reliability": min(1.0, max(0.05, float(reliability))),
        "venue": venue,
        "uses_market_data": bool(uses_market_data),
        "confidence_intervals": intervals,
        "provenance": provenance or {},
    }


def _derived_venues(row: dict[str, Any]) -> set[str]:
    result = {str(row["venue"]).lower()} if row.get("venue") else set()
    provenance = row.get("provenance") if isinstance(row.get("provenance"), dict) else {}
    for key in ("venues", "derived_from_venues", "source_venues"):
        values = provenance.get(key)
        if isinstance(values, str):
            values = [values]
        if isinstance(values, list):
            result.update(str(value).lower() for value in values if value)
    return result


def _canonical_lineage(row: dict[str, Any]) -> str:
    provenance = row.get("provenance") if isinstance(row.get("provenance"), dict) else {}
    text = " ".join(
        str(value or "")
        for value in (
            row.get("name"),
            row.get("lineage_id"),
            provenance.get("source"),
            provenance.get("provider"),
            provenance.get("model_id"),
        )
    ).lower()
    if any(term in text for term in ("steodose", "pele", "kuleuven")):
        return "structural:steodose_composite"
    if row.get("uses_market_data"):
        venues = sorted(_derived_venues(row))
        return "market:" + ("+".join(venues) if venues else "unknown")
    return str(row.get("lineage_id") or "").strip()


def _canonical_information_family(row: dict[str, Any]) -> str:
    if row.get("uses_market_data"):
        return "market_consensus"
    lineage = _canonical_lineage(row)
    if lineage == "structural:steodose_composite":
        return "structural_ratings"
    return str(row.get("information_family") or row.get("bucket") or "unknown")


def ensemble_1x2(
    raw_sources: Iterable[dict[str, Any]],
    *,
    exclude_venue: str | None = None,
) -> dict[str, Any]:
    accepted, excluded = [], []
    for row in raw_sources:
        normalized = normalize_1x2(row.get("probabilities") or {})
        reason = None
        if normalized is None:
            reason = "INVALID_PROBABILITY_VECTOR"
        elif exclude_venue and exclude_venue.lower() in _derived_venues(row):
            reason = "LEAVE_ONE_VENUE_OUT"
        elif exclude_venue and row.get("uses_market_data") and not _derived_venues(row):
            reason = "MARKET_VENUE_UNKNOWN"
        elif not str(row.get("lineage_id") or "").strip():
            reason = "LINEAGE_MISSING"
        if reason:
            excluded.append({"name": row.get("name"), "reason": reason})
            continue
        copied = dict(row)
        copied["probabilities"] = normalized
        copied["lineage_id"] = _canonical_lineage(copied)
        copied["information_family"] = _canonical_information_family(copied)
        accepted.append(copied)

    by_lineage: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for row in accepted:
        by_lineage[str(row.get("lineage_id") or row.get("name"))].append(row)
    lineages = []
    for lineage_id, rows in sorted(by_lineage.items()):
        weights = [float(row.get("reliability") or 0.5) for row in rows]
        total = sum(weights)
        probabilities = {
            key: sum(row["probabilities"][key] * weight for row, weight in zip(rows, weights)) / total
            for key in ("home", "draw", "away")
        }
        information_families = {
            str(row.get("information_family") or "unknown") for row in rows
        }
        intervals = None
        if all(isinstance(row.get("confidence_intervals"), dict) for row in rows):
            intervals = {
                key: [
                    sum(row["confidence_intervals"][key][bound] * weight for row, weight in zip(rows, weights)) / total
                    for bound in (0, 1)
                ]
                for key in ("home", "draw", "away")
            }
        lineages.append({
            "lineage_id": lineage_id,
            "names": [str(row.get("name")) for row in rows],
            "bucket": str(rows[0].get("bucket") or "structural"),
            "information_family": (
                next(iter(information_families))
                if len(information_families) == 1
                else "conflicted_lineage"
            ),
            "probabilities": probabilities,
            "confidence_intervals": intervals,
            "weight": max(weights),
            "collapsed_duplicate_count": max(0, len(rows) - 1),
        })

    by_bucket: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for row in lineages:
        by_bucket[row["information_family"]].append(row)
    buckets = []
    for information_family, rows in sorted(by_bucket.items()):
        total = sum(row["weight"] for row in rows)
        probabilities = {
            key: sum(row["probabilities"][key] * row["weight"] for row in rows) / total
            for key in ("home", "draw", "away")
        }
        family_intervals = None
        if all(isinstance(row.get("confidence_intervals"), dict) for row in rows):
            family_intervals = {
                key: [
                    sum(row["confidence_intervals"][key][bound] * row["weight"] for row in rows) / total
                    for bound in (0, 1)
                ]
                for key in ("home", "draw", "away")
            }
        bucket = str(rows[0]["bucket"])
        buckets.append({
            "bucket": bucket,
            "information_family": information_family,
            "probabilities": probabilities,
            "confidence_intervals": family_intervals,
            "raw_weight": total,
            "applied_weight": min(total, BUCKET_CAPS.get(bucket, 0.20)),
            "lineages": [row["lineage_id"] for row in rows],
        })
    if not buckets:
        return {
            "available": False,
            "probabilities": None,
            "confidence_intervals": None,
            "independent_lineage_count": 0,
            "independent_information_family_count": 0,
            "information_families": [],
            "sources": [],
            "excluded_sources": excluded,
            "double_count_guard": "lineage_then_bucket_collapse",
        }
    weight_total = sum(row["applied_weight"] for row in buckets)
    probabilities = {
        key: sum(row["probabilities"][key] * row["applied_weight"] for row in buckets) / weight_total
        for key in ("home", "draw", "away")
    }
    probability_total = sum(probabilities.values())
    probabilities = {key: value / probability_total for key, value in probabilities.items()}
    confidence_intervals = None
    if all(isinstance(row.get("confidence_intervals"), dict) for row in buckets):
        confidence_intervals = {}
        for key in ("home", "draw", "away"):
            confidence_intervals[key] = [
                max(
                    0.0,
                    sum(
                        row["confidence_intervals"][key][0] * row["applied_weight"]
                        for row in buckets
                    ) / weight_total,
                ),
                min(
                    1.0,
                    sum(
                        row["confidence_intervals"][key][1] * row["applied_weight"]
                        for row in buckets
                    ) / weight_total,
                ),
            ]
    return {
        "available": True,
        "probabilities": probabilities,
        "confidence_intervals": confidence_intervals,
        "uncertainty_method": "propagated_source_intervals" if confidence_intervals else None,
        "independent_lineage_count": len(lineages),
        "independent_information_family_count": len(buckets),
        "information_families": [row["information_family"] for row in buckets],
        "sources": lineages,
        "bucket_weights": buckets,
        "excluded_sources": excluded,
        "double_count_guard": (
            "same lineage collapsed; market-derived evidence merged as one information "
            "family; candidate venue excluded"
        ),
    }


def _candidate_rows(payload: dict[str, Any] | None) -> list[dict[str, Any]]:
    if not payload:
        return []
    for key in ("events", "matches", "predictions", "match_predictions", "rows", "data"):
        value = payload.get(key)
        if isinstance(value, list):
            return [row for row in value if isinstance(row, dict)]
    return [payload]


def _normal(value: Any) -> str:
    return re.sub(r"[^a-z0-9]+", "", str(value or "").lower())


def _title_teams(value: Any) -> tuple[str, str]:
    parts = re.split(
        r"\s+(?:vs\.?|v)\s+|\s+-\s+",
        str(value or ""),
        maxsplit=1,
        flags=re.I,
    )
    return (parts[0].strip(), parts[1].strip()) if len(parts) == 2 else ("", "")


def _row_teams(row: dict[str, Any]) -> tuple[str, str]:
    left = str(row.get("home") or row.get("team_a") or "")
    right = str(row.get("away") or row.get("team_b") or "")
    if left and right:
        return left, right
    return _title_teams(row.get("title") or row.get("match"))


def _event_teams(event: dict[str, Any]) -> tuple[str, str]:
    left = str(event.get("home") or "")
    right = str(event.get("away") or "")
    if left and right:
        return left, right
    return _title_teams(event.get("title") or event.get("name"))


def _swap_probabilities(mapping: dict[str, Any]) -> dict[str, Any]:
    normalized = normalize_1x2(mapping)
    if normalized is None:
        return dict(mapping)
    return {
        "home": normalized["away"],
        "draw": normalized["draw"],
        "away": normalized["home"],
    }


def _oriented_model_row(
    row: dict[str, Any],
    event: dict[str, Any],
) -> dict[str, Any] | None:
    event_home, event_away = _event_teams(event)
    row_home, row_away = _row_teams(row)
    reverse = False
    if event_home and event_away and row_home and row_away:
        same = (
            match_key(event_home) == match_key(row_home)
            and match_key(event_away) == match_key(row_away)
        )
        reverse = (
            match_key(event_home) == match_key(row_away)
            and match_key(event_away) == match_key(row_home)
        )
        if not same and not reverse:
            return None
    copied = dict(row)
    copied["home"] = event_home or row_home
    copied["away"] = event_away or row_away
    own = normalize_1x2(row.get("probabilities") or row)
    if own:
        copied["probabilities"] = _swap_probabilities(own) if reverse else own
        copied["p_home"] = copied["probabilities"]["home"]
        copied["p_draw"] = copied["probabilities"]["draw"]
        copied["p_away"] = copied["probabilities"]["away"]
    explicit = row.get("sources")
    if not isinstance(explicit, list):
        explicit = row.get("models")
    if isinstance(explicit, list):
        copied_sources = []
        for item in explicit:
            if not isinstance(item, dict):
                continue
            source_row = dict(item)
            probabilities = normalize_1x2(
                source_row.get("probabilities") or source_row
            )
            if probabilities:
                source_row["probabilities"] = (
                    _swap_probabilities(probabilities) if reverse else probabilities
                )
            copied_sources.append(source_row)
        copied["sources"] = copied_sources
    if reverse:
        lam_home = _number(row.get("lambda_home", row.get("lam_home")))
        lam_away = _number(row.get("lambda_away", row.get("lam_away")))
        if lam_home is not None and lam_away is not None:
            copied["lambda_home"], copied["lambda_away"] = lam_away, lam_home
        copied["orientation_adapter"] = "source_away_home_swapped_to_event_home_away"
    else:
        copied["orientation_adapter"] = "source_order_matches_event_order"
    return copied


def match_model_row(payload: dict[str, Any] | None, event: dict[str, Any]) -> dict[str, Any] | None:
    rows = _candidate_rows(payload)
    event_id = _normal(event.get("id") or event.get("event_id"))
    title = _normal(event.get("title") or event.get("name"))
    for row in rows:
        row_id = _normal(row.get("event_id") or row.get("match_id") or row.get("id"))
        row_title = _normal(row.get("title") or row.get("match"))
        if event_id and row_id == event_id:
            oriented = _oriented_model_row(row, event)
            if oriented:
                return oriented
        if title and row_title == title:
            oriented = _oriented_model_row(row, event)
            if oriented:
                return oriented
    event_home, event_away = _event_teams(event)
    if event_home and event_away:
        for row in rows:
            oriented = _oriented_model_row(row, event)
            if oriented:
                row_home, row_away = _row_teams(row)
                if row_home and row_away:
                    return oriented
    if len(rows) == 1 and not any(_event_teams(event)):
        return _oriented_model_row(rows[0], event)
    return None


def sources_from_model_row(row: dict[str, Any] | None) -> list[dict[str, Any]]:
    if not row:
        return []
    result = []
    explicit = row.get("sources")
    if not isinstance(explicit, list):
        explicit = row.get("models")
    if isinstance(explicit, list):
        for index, item in enumerate(explicit):
            if not isinstance(item, dict):
                continue
            built = source(
                name=str(item.get("name") or f"source_{index}"),
                probabilities=item.get("probabilities") or item,
                bucket=str(item.get("bucket") or "structural"),
                lineage_id=str(item.get("lineage_id") or item.get("name") or f"source_{index}"),
                reliability=float(item.get("reliability") or 0.5),
                venue=item.get("venue"),
                uses_market_data=bool(item.get("uses_market_data")),
                information_family=str(
                    item.get("information_family")
                    or row.get("information_family")
                    or ""
                ) or None,
                confidence_intervals=(
                    item.get("confidence_intervals")
                    if isinstance(item.get("confidence_intervals"), dict)
                    else None
                ),
                provenance=item.get("provenance") if isinstance(item.get("provenance"), dict) else {},
            )
            if built:
                result.append(built)
    own = normalize_1x2(row.get("probabilities") or row)
    if own and not result:
        built = source(
            name=str(row.get("model_name") or row.get("source") or "independent_model"),
            probabilities=own,
            bucket=str(row.get("bucket") or "structural"),
            lineage_id=str(row.get("lineage_id") or row.get("model_name") or "independent_model"),
            reliability=float(row.get("reliability") or 0.6),
            uses_market_data=bool(row.get("uses_market_data")),
            information_family=str(
                row.get("information_family") or "structural_ratings"
            ),
            confidence_intervals=(
                row.get("confidence_intervals")
                if isinstance(row.get("confidence_intervals"), dict)
                else None
            ),
            provenance={
                "model_version": row.get("model_version"),
                "model_id": row.get("model_id"),
                "source": row.get("source"),
            },
        )
        if built:
            result.append(built)
    return result


def score_context(row: dict[str, Any] | None, structural_ensemble: dict[str, Any]) -> dict[str, Any]:
    row = row or {}
    score_row = row.get("score_model") if isinstance(row.get("score_model"), dict) else row
    lam_home = _number(score_row.get("lambda_home", score_row.get("lam_home")))
    lam_away = _number(score_row.get("lambda_away", score_row.get("lam_away")))
    origin = None
    if (
        lam_home is not None
        and lam_away is not None
        and not score_row.get("lambda_uses_market_data")
        and not score_row.get("uses_market_data")
    ):
        origin = "explicit_independent_lambda"
    elif (
        score_row.get("home_elo") is not None
        and score_row.get("away_elo") is not None
        and score_row.get("total_goals") is not None
        and score_row.get("parameters_fitted") is True
    ):
        fitted = lambdas_from_elo(
            float(score_row["home_elo"]),
            float(score_row["away_elo"]),
            float(score_row.get("home_adv") or 0.0),
            float(score_row["total_goals"]),
            model="independent",
            rho=0.0,
        )
        lam_home, lam_away, origin = (
            fitted["lam_home"],
            fitted["lam_away"],
            "fitted_elo_strength_model",
        )
    if lam_home is None or lam_away is None:
        return {
            "available": False,
            "reason_code": "INDEPENDENT_SCORE_MODEL_MISSING",
            "prohibited_fallbacks": [
                "fixed_total_goals",
                "fixed_dixon_coles_rho",
                "fit_score_matrix_from_1x2_only",
            ],
        }
    model = str(score_row.get("model") or score_row.get("distribution") or "independent")
    rho = _number(score_row.get("rho"))
    lambda3 = _number(score_row.get("lambda3"))
    if model == "dixon-coles" and (
        rho is None or score_row.get("rho_fitted") is not True
    ):
        return {"available": False, "reason_code": "DIXON_COLES_RHO_NOT_FITTED"}
    if model == "bivariate" and (
        lambda3 is None or score_row.get("lambda3_fitted") is not True
    ):
        return {"available": False, "reason_code": "BIVARIATE_LAMBDA3_NOT_FITTED"}
    if model not in {"independent", "dixon-coles", "bivariate"}:
        return {"available": False, "reason_code": "UNSUPPORTED_SCORE_DISTRIBUTION"}
    matrix = score_matrix(
        lam_home,
        lam_away,
        model=model,
        rho=rho or 0.0,
        lambda3=lambda3 or 0.0,
    )
    first_half_share = _number(score_row.get("first_half_share"))
    first_half_fitted = (
        first_half_share is not None
        and 0 < first_half_share < 1
        and score_row.get("first_half_share_fitted") is True
    )
    return {
        "available": True,
        "model": model,
        "rho": rho if model == "dixon-coles" else None,
        "lambda3": lambda3 if model == "bivariate" else None,
        "lambda_home": lam_home,
        "lambda_away": lam_away,
        "origin": origin,
        "matrix": matrix,
        "one_x_two": one_x_two(matrix),
        "first_half_share": first_half_share if first_half_fitted else None,
        "first_half_share_fitted": first_half_fitted,
        "uncertainty_quantified": bool(score_row.get("confidence_intervals")),
    }


def _result(home: int, away: int) -> str:
    return "home" if home > away else "draw" if home == away else "away"


def half_full_probabilities(
    lam_home: float,
    lam_away: float,
    first_half_share: float,
) -> dict[str, float]:
    if not 0 < first_half_share < 1:
        raise ValueError("first_half_share must be fitted within (0, 1)")
    first = score_matrix(lam_home * first_half_share, lam_away * first_half_share, max_goals=7)
    second = score_matrix(
        lam_home * (1 - first_half_share),
        lam_away * (1 - first_half_share),
        max_goals=7,
    )
    output = {f"{left}_{right}": 0.0 for left in ("home", "draw", "away") for right in ("home", "draw", "away")}
    for h1, row1 in enumerate(first):
        for a1, p1 in enumerate(row1):
            half = _result(h1, a1)
            for h2, row2 in enumerate(second):
                for a2, p2 in enumerate(row2):
                    output[f"{half}_{_result(h1 + h2, a1 + a2)}"] += p1 * p2
    return output


def probability_for_slot(
    family_id: str,
    key: str,
    ensemble: dict[str, Any],
    score: dict[str, Any],
    direct: dict[str, Any] | None = None,
    line: float | int | str | None = None,
) -> tuple[float | None, str | None]:
    # ``direct`` is retained only for backwards-compatible callers. Arbitrary
    # market_probabilities are intentionally ignored: every fair probability
    # must come through a registered lineage or a validated score matrix.
    _ = direct
    probabilities = ensemble.get("probabilities") if ensemble.get("available") else None
    if family_id in {"moneyline", "sporttery_spf"} and probabilities:
        side, answer = (key.rsplit("_", 1) if family_id == "moneyline" else (key, "yes"))
        value = probabilities.get(side)
        return ((1.0 - value) if answer == "no" else value), "leave_one_venue_out_1x2_ensemble"
    if not score.get("available"):
        return None, None
    matrix = score["matrix"]
    if family_id == "exact_score":
        score_key, answer = key.rsplit("_", 1)
        if score_key == "other":
            value = 1.0 - sum(matrix[h][a] for h in range(4) for a in range(4))
        else:
            h, a = (int(value) for value in score_key.split("_"))
            value = matrix[h][a]
        return (1.0 - value if answer == "no" else value), "dixon_coles_score_matrix"
    if family_id == "sporttery_exact_score":
        raw = key.replace("_", ":")
        if raw in {"home:other", "draw:other", "away:other"}:
            side = raw.split(":")[0]
            listed = {
                option.replace("_", ":") for option in (
                    "1_0", "2_0", "2_1", "3_0", "3_1", "3_2", "4_0", "4_1", "4_2", "5_0", "5_1", "5_2",
                    "0_0", "1_1", "2_2", "3_3",
                    "0_1", "0_2", "1_2", "0_3", "1_3", "2_3", "0_4", "1_4", "2_4", "0_5", "1_5", "2_5",
                )
            }
            value = sum(
                probability for h, row in enumerate(matrix) for a, probability in enumerate(row)
                if _result(h, a) == side and f"{h}:{a}" not in listed
            )
        else:
            h, a = (int(value) for value in key.split("_"))
            value = matrix[h][a]
        return value, "dixon_coles_score_matrix"
    if family_id == "total":
        side, line = key.split("_", 1)
        return over_under(matrix, float(line))[side], "dixon_coles_total_goals"
    if family_id == "sporttery_total_goals":
        distribution = total_goals_distribution(matrix)
        value = sum(p for goals, p in distribution.items() if goals >= 7) if key == "7+" else distribution.get(int(key), 0.0)
        return value, "dixon_coles_total_goals"
    if family_id == "btts":
        return btts(matrix)[key], "dixon_coles_btts"
    if family_id == "sporttery_rqspf":
        handicap = _number(line)
        if handicap is None or not float(handicap).is_integer():
            return None, None
        return (
            handicap_one_x_two(matrix, handicap)[key],
            "score_matrix_rqspf_integer_handicap",
        )
    if family_id == "spread":
        side, line = key.split("_", 1)
        return spread_cover(matrix, side, float(line))["win"], "score_matrix_spread_cover"
    if family_id == "halftime_moneyline":
        share = score.get("first_half_share")
        if not score.get("first_half_share_fitted") or share is None:
            return None, None
        half = one_x_two(
            score_matrix(
                score["lambda_home"] * share,
                score["lambda_away"] * share,
                max_goals=7,
            )
        )
        side, answer = key.rsplit("_", 1)
        return (
            1 - half[side] if answer == "no" else half[side],
            "fitted_first_half_score_matrix",
        )
    if family_id == "sporttery_half_full":
        share = score.get("first_half_share")
        if not score.get("first_half_share_fitted") or share is None:
            return None, None
        return (
            half_full_probabilities(
                score["lambda_home"], score["lambda_away"], share
            )[key],
            "fitted_half_full_score_matrix",
        )
    if family_id == "first_to_score":
        if score.get("model") != "independent":
            return None, None
        total = score["lambda_home"] + score["lambda_away"]
        no_goal = math.exp(-total)
        values = {
            "home": score["lambda_home"] / total * (1 - no_goal),
            "away": score["lambda_away"] / total * (1 - no_goal),
            "no_goal": no_goal,
        }
        return values[key], "independent_poisson_first_arrival"
    return None, None

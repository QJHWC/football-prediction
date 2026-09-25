#!/usr/bin/env python3
"""Load and expand the SKILL-backed football purchase-option registry."""

from __future__ import annotations

import json
from copy import deepcopy
from pathlib import Path
from typing import Any


SKILL_ROOT = Path(__file__).resolve().parents[1]
DEFAULT_REGISTRY = SKILL_ROOT / "templates" / "prediction_market_registry.json"
DEFAULT_MODEL_REGISTRY = SKILL_ROOT / "templates" / "prediction_model_registry.yaml"
RESULT_ZH = {"home": "主胜", "draw": "平", "away": "客胜"}
SIDE_ZH = {
    "home": "主队",
    "away": "客队",
    "draw": "平局",
    "yes": "是",
    "no": "否",
    "over": "大",
    "under": "小",
    "no_goal": "全场无进球",
}
SPORTTERY_SCORES = (
    "1:0", "2:0", "2:1", "3:0", "3:1", "3:2", "4:0", "4:1",
    "4:2", "5:0", "5:1", "5:2", "home_other",
    "0:0", "1:1", "2:2", "3:3", "draw_other",
    "0:1", "0:2", "1:2", "0:3", "1:3", "2:3", "0:4", "1:4",
    "2:4", "0:5", "1:5", "2:5", "away_other",
)


class RegistryError(ValueError):
    """Raised when the checked-in registry is internally inconsistent."""


def load_registry(path: Path | str = DEFAULT_REGISTRY) -> dict[str, Any]:
    payload = json.loads(Path(path).read_text(encoding="utf-8"))
    validate_registry(payload)
    return payload


def _explicit_option(family: dict[str, Any], value: str) -> dict[str, Any]:
    family_id = str(family["id"])
    if family_id in {"sporttery_spf", "sporttery_rqspf"}:
        name = RESULT_ZH[value]
    elif family_id == "sporttery_total_goals":
        name = f"总进球{value}"
    elif family_id == "sporttery_half_full":
        left, right = value.split("_", 1)
        name = f"{RESULT_ZH[left]}/{RESULT_ZH[right]}"
    elif family_id == "team_to_advance":
        name = f"{SIDE_ZH[value]}晋级"
    elif family_id == "btts":
        name = f"双方进球-{SIDE_ZH[value]}"
    elif family_id == "first_to_score":
        name = SIDE_ZH[value] if value == "no_goal" else f"{SIDE_ZH[value]}先得分"
    else:
        name = value
    line: float | int | str | None = None
    if family_id == "sporttery_rqspf":
        line = "live_handicap_required"
    return {
        "key": value,
        "name_zh": name,
        "line": line,
        "settlement_range": family["settlement_scope"],
    }


def _expand_options(family: dict[str, Any]) -> list[dict[str, Any]]:
    spec = family["options"]
    kind = spec["type"]
    if kind == "explicit":
        return [_explicit_option(family, str(value)) for value in spec["values"]]
    if kind == "binary_sides":
        rows = []
        for side in spec["sides"]:
            for answer in ("yes", "no"):
                complement = ""
                if family["id"] == "moneyline" and answer == "no":
                    complement = {
                        "home": "（平或客胜）",
                        "draw": "（主胜或客胜）",
                        "away": "（主胜或平）",
                    }[side]
                rows.append(
                    {
                        "key": f"{side}_{answer}",
                        "name_zh": f"{RESULT_ZH[side]}-{SIDE_ZH[answer]}{complement}",
                        "line": None,
                        "settlement_range": family["settlement_scope"],
                    }
                )
        return rows
    if kind == "score_grid_binary":
        scores = [
            f"{home}:{away}"
            for home in range(int(spec["home_min"]), int(spec["home_max"]) + 1)
            for away in range(int(spec["away_min"]), int(spec["away_max"]) + 1)
        ]
        if spec.get("include_other"):
            scores.append("other")
        return [
            {
                "key": f"{score.replace(':', '_')}_{answer}",
                "name_zh": f"{'其他比分' if score == 'other' else score}-{SIDE_ZH[answer]}",
                "line": score,
                "settlement_range": family["settlement_scope"],
            }
            for score in scores
            for answer in ("yes", "no")
        ]
    if kind == "half_lines":
        start = float(spec["start"])
        end = float(spec["end"])
        step = float(spec["step"])
        lines: list[float] = []
        current = start
        while current <= end + 1e-9:
            lines.append(round(current, 2))
            current += step
        return [
            {
                "key": f"{side}_{line:g}",
                "name_zh": f"{SIDE_ZH[side]}{line:g}",
                "line": line,
                "settlement_range": family["settlement_scope"],
            }
            for line in lines
            for side in spec["sides"]
        ]
    if kind == "negative_half_spreads":
        start = float(spec["start"])
        end = float(spec["end"])
        step = float(spec["step"])
        lines: list[float] = []
        current = start
        while current >= end - 1e-9:
            lines.append(round(current, 2))
            current += step
        return [
            {
                "key": f"{side}_{line:g}",
                "name_zh": f"{SIDE_ZH[side]}{line:g}",
                "line": line,
                "settlement_range": family["settlement_scope"],
            }
            for line in lines
            for side in spec["sides"]
        ]
    if kind == "fixed_line":
        line = float(spec["line"])
        return [
            {
                "key": f"{side}_{line:g}",
                "name_zh": f"{SIDE_ZH[side]}{line:g}",
                "line": line,
                "settlement_range": family["settlement_scope"],
            }
            for side in spec["sides"]
        ]
    if kind == "sporttery_score_31":
        other_zh = {"home_other": "胜其他", "draw_other": "平其他", "away_other": "负其他"}
        return [
            {
                "key": score.replace(":", "_"),
                "name_zh": other_zh.get(score, score),
                "line": score,
                "settlement_range": family["settlement_scope"],
            }
            for score in SPORTTERY_SCORES
        ]
    if kind == "placeholder":
        value = str(spec["value"])
        return [{
            "key": value,
            "name_zh": family["label_zh"],
            "line": None,
            "settlement_range": family["settlement_scope"],
        }]
    raise RegistryError(f"unknown option generator: {kind}")


def expanded_families(registry: dict[str, Any] | None = None) -> list[dict[str, Any]]:
    registry = registry or load_registry()
    expanded = []
    for raw_family in registry["families"]:
        family = deepcopy(raw_family)
        family["expanded_options"] = _expand_options(family)
        expanded.append(family)
    return expanded


def validate_registry(registry: dict[str, Any]) -> None:
    if registry.get("schema_version") != "jc-football-market-registry/v1":
        raise RegistryError("unsupported registry schema")
    families = registry.get("families")
    if not isinstance(families, list) or not families:
        raise RegistryError("families must be a non-empty list")
    ids: set[str] = set()
    for family in families:
        family_id = str(family.get("id") or "")
        if not family_id or family_id in ids:
            raise RegistryError(f"duplicate or empty family id: {family_id!r}")
        ids.add(family_id)
        options = _expand_options(family)
        option_keys = [str(row["key"]) for row in options]
        if len(option_keys) != len(set(option_keys)):
            raise RegistryError(f"duplicate option key in {family_id}")
        expected = family.get("expected_count")
        if expected is not None and len(options) != int(expected):
            raise RegistryError(
                f"{family_id}: expected {expected} options, expanded {len(options)}"
            )
        if not family.get("source_evidence"):
            raise RegistryError(f"{family_id}: missing source evidence")
    declared = registry.get("canonical_baselines") or {}
    calculated = registry_baseline_counts(registry, validate=False)
    for venue, expected in declared.items():
        if calculated.get(str(venue), 0) != int(expected):
            raise RegistryError(
                f"{venue}: canonical baseline declared {expected}, expanded "
                f"{calculated.get(str(venue), 0)}"
            )


def registry_baseline_counts(
    registry: dict[str, Any] | None = None,
    *,
    validate: bool = True,
) -> dict[str, int]:
    """Count only canonical purchasable slots.

    Families with ``expected_count: null`` are dynamic/audit placeholders and
    never inflate the 83 Binance / 54 Sporttery baseline.
    """
    registry = registry or load_registry()
    if validate:
        # ``load_registry`` already validates; explicit payloads are validated here.
        validate_registry(registry)
    counts: dict[str, int] = {}
    for family in registry.get("families") or []:
        if family.get("expected_count") is None:
            continue
        venue = str(family.get("venue") or "")
        counts[venue] = counts.get(venue, 0) + len(_expand_options(family))
    return counts


def canonical_slot_keys(
    registry: dict[str, Any] | None = None,
) -> set[tuple[str, str, str]]:
    registry = registry or load_registry()
    result: set[tuple[str, str, str]] = set()
    for family in expanded_families(registry):
        if family.get("expected_count") is None:
            continue
        for option in family["expanded_options"]:
            result.add((str(family["venue"]), str(family["id"]), str(option["key"])))
    return result


def dynamic_option_inventory(
    actual_rows: list[dict[str, Any]],
    registry: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Separate canonical coverage, real tokens, and dynamically discovered slots."""
    canonical = canonical_slot_keys(registry)
    seen_slots: set[tuple[str, str, str]] = set()
    token_ids: set[str] = set()
    for row in actual_rows:
        key = (
            str(row.get("venue") or ""),
            str(row.get("family_id") or row.get("market_type") or ""),
            str(row.get("slot_key") or row.get("coverage_key") or "").split("/", 1)[-1],
        )
        seen_slots.add(key)
        token = row.get("token_id")
        if token:
            token_ids.add(str(token))
    represented = canonical.intersection(seen_slots)
    dynamic = seen_slots - canonical
    return {
        "canonical_slot_count": len(canonical),
        "represented_canonical_slot_count": len(represented),
        "real_token_count": len(token_ids),
        "dynamic_slot_count": len(dynamic),
        "dynamic_slots": [
            {"venue": venue, "family_id": family, "slot_key": slot}
            for venue, family, slot in sorted(dynamic)
        ],
    }


def load_model_registry(path: Path | str = DEFAULT_MODEL_REGISTRY) -> dict[str, Any]:
    """Load the model registry.

    The checked-in ``.yaml`` uses the JSON subset of YAML so production remains
    stdlib-only and parsing is deterministic.
    """
    payload = json.loads(Path(path).read_text(encoding="utf-8"))
    if payload.get("schema_version") != "jc-prediction-model-registry/v1":
        raise RegistryError("unsupported model registry schema")
    models = payload.get("models")
    if not isinstance(models, list) or not models:
        raise RegistryError("model registry models must be non-empty")
    required = {
        "model_id", "version", "target", "required_inputs", "lineage",
        "train_cutoff", "calibrator", "status", "champion_metrics",
        "data_coverage",
    }
    seen: set[tuple[str, str]] = set()
    for model in models:
        missing = required - set(model)
        if missing:
            raise RegistryError(
                f"model {model.get('model_id')}: missing fields {sorted(missing)}"
            )
        identity = (str(model["model_id"]), str(model["version"]))
        if identity in seen:
            raise RegistryError(f"duplicate model registry identity: {identity}")
        seen.add(identity)
        if model["status"] not in {
            "experimental", "challenger", "champion", "benchmark", "retired"
        }:
            raise RegistryError(f"{identity}: invalid status {model['status']}")
        coverage = model["data_coverage"]
        if not isinstance(coverage, (int, float)) or not 0 <= float(coverage) <= 1:
            raise RegistryError(f"{identity}: invalid data_coverage")
        if model["status"] == "champion" and not model["champion_metrics"]:
            raise RegistryError(f"{identity}: champion missing out-of-time metrics")
    return payload


def model_registry_entry(
    model_id: str | None,
    version: str | None = None,
    registry: dict[str, Any] | None = None,
) -> dict[str, Any] | None:
    registry = registry or load_model_registry()
    candidates = [
        row for row in registry["models"]
        if str(row["model_id"]) == str(model_id or "")
    ]
    if version is not None:
        candidates = [
            row for row in candidates if str(row["version"]) == str(version)
        ]
    return dict(candidates[-1]) if candidates else None


def binance_expected_families(
    registry: dict[str, Any] | None = None,
) -> tuple[tuple[str, str, int], ...]:
    """Compatibility view for the nine 83-button Binance taxonomy families."""
    families = expanded_families(registry)
    return tuple(
        (row["id"], row["label_zh"], len(row["expanded_options"]))
        for row in families
        if row["venue"] == "binance" and row["expected_count"] is not None
    )


def registry_coverage_hash(registry: dict[str, Any] | None = None) -> str:
    import hashlib

    registry = registry or load_registry()
    canonical = json.dumps(registry, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return "sha256:" + hashlib.sha256(canonical.encode("utf-8")).hexdigest()


if __name__ == "__main__":
    loaded = load_registry()
    print(json.dumps({
        "schema_version": loaded["schema_version"],
        "coverage_hash": registry_coverage_hash(loaded),
        "families": [
            {"id": family["id"], "count": len(family["expanded_options"])}
            for family in expanded_families(loaded)
        ],
    }, ensure_ascii=False, indent=2))

#!/usr/bin/env python3
"""Rank original shop plans for discussion, separately from the buy-value gate."""

from __future__ import annotations

import argparse
import copy
import hashlib
import itertools
import math
from collections import defaultdict
from datetime import date, datetime, timezone
from pathlib import Path

import sporttery_local as local
from sporttery_names import display_order, series_identity


def history_summary(ledger, business_date):
    if ledger.get("trust") != "user_confirmed":
        raise ValueError("history requires explicit user_confirmed provenance")
    if ledger.get("payout_definition") != "gross_including_stake":
        raise ValueError("confirm whether poster returns include principal first")
    cutoff = date.fromisoformat(business_date)
    unique, groups = {}, defaultdict(list)
    for row in ledger["rows"]:
        day = date.fromisoformat(row["date"])
        key = row["series_id"], row["date"], row["selection"]
        status = row["status"]
        if status not in ("hit", "miss", "pending"):
            raise ValueError("transcribe numerical miss markers as ONE miss per row")
        stake = local.number(row["stake_yuan"], "historical stake", .01)
        gross = local.number(row["gross_if_hit_yuan"], "historical gross", 0)
        signature = status, stake, gross
        if key in unique:
            if unique[key] != signature:
                raise ValueError("conflicting duplicate history row")
            continue
        unique[key] = signature
        # Today's prediction must never learn its own result, even in a replay.
        if day >= cutoff or status == "pending":
            continue
        groups[row["series_id"]].append((status == "hit", stake, gross))
    out = {}
    for series, rows in groups.items():
        n, wins = len(rows), sum(r[0] for r in rows)
        p, z = wins / n, 1.959963984540054
        center = (p + z * z / (2 * n)) / (1 + z * z / n)
        radius = z * math.sqrt(p * (1 - p) / n + z * z / (4 * n * n)) / (1 + z * z / n)
        stake = sum(r[1] for r in rows)
        gross = sum(r[2] for r in rows if r[0])
        out[series] = dict(samples=n, wins=wins, losses=n - wins, hit_rate=p,
                           wilson_low=center - radius, wilson_high=center + radius,
                           stake_yuan=stake, reconstructed_gross_yuan=gross,
                           reconstructed_net_yuan=gross - stake,
                           reconstructed_roi=gross / stake - 1,
                           provenance="user_confirmed_poster_rows",
                           scope="visible_rows_only_not_today_probability")
    return out


def goal_difference_interval(row):
    if row["play"] not in ("SPF", "RQSPF"):
        return None
    line = row["handicap"] if row["play"] == "RQSPF" else 0
    outcome = row["outcome"]
    if outcome in ("主胜", "让胜"):
        return 1 - line, math.inf
    if outcome in ("平", "让平"):
        return -line, -line
    return -math.inf, -1 - line


def disjoint(a, b):
    if a["play"] == b["play"] and a["handicap"] == b["handicap"]:
        return a["outcome"] != b["outcome"]
    ia, ib = goal_difference_interval(a), goal_difference_interval(b)
    return bool(ia and ib and max(ia[0], ib[0]) > min(ia[1], ib[1]))


def payout_distribution(ticket, probabilities=None, allocation=None):
    """Enumerate disjoint per-match states, never independent bets on one match."""
    rows, components = ticket["selections"], ticket["components"]
    if not rows or not components:
        raise ValueError("ticket has no validated components")
    probs = probabilities if probabilities is not None else [r["probability"] for r in rows]
    if len(probs) != len(rows) or any(p is None for p in probs):
        raise ValueError("missing selection probability")
    probs = [local.number(p, "probability", 0, 1) for p in probs]
    by_match = defaultdict(list)
    for i, row in enumerate(rows):
        by_match[row["match_id"]].append(i)
    states = []
    for indices in by_match.values():
        if any(not disjoint(rows[a], rows[b]) for a, b in itertools.combinations(indices, 2)):
            raise ValueError("overlapping same-match selections require a joint model; do not sum marginals")
        mass = sum(probs[i] for i in indices)
        if mass > 1 + 1e-10:
            raise ValueError("same-match probability mass exceeds one")
        states.append([(i, probs[i]) for i in indices] + [(None, max(0, 1 - mass))])
    if math.prod(map(len, states)) > 100000:
        raise ValueError("too many joint states; split the diagnostic")
    weights = allocation if allocation is not None else [1 / len(components)] * len(components)
    if len(weights) != len(components) or any(not math.isfinite(w) or w < 0 for w in weights):
        raise ValueError("invalid allocation")
    if abs(sum(weights) - 1) > 1e-10:
        raise ValueError("allocation must sum to one")
    distribution = defaultdict(float)
    for joint in itertools.product(*states):
        won = {i for i, _ in joint if i is not None}
        p = math.prod(p for _, p in joint)
        gross = sum(w * c["sp_product"] for w, c in zip(weights, components)
                    if set(c["selections"]).issubset(won))
        distribution[round(gross, 12)] += p
    expected = sum(g * p for g, p in distribution.items())
    return {"hit_probability": sum(p for g, p in distribution.items() if g > 0),
            "profit_probability": sum(p for g, p in distribution.items() if g > 1 + 1e-10),
            "zero_return_probability": distribution.get(0, 0),
            "ev": expected - 1,
            "gross_multiple_distribution": [dict(gross_multiple=g, probability=p)
                                             for g, p in sorted(distribution.items())],
            "allocation_fractions": weights,
            "assumptions": ["independent_matches", "disjoint_choices_within_each_match",
                            "pre_tax_no_rounding_no_prize_cap"]}


def dutch_distribution(ticket, probabilities=None):
    # Equal-return allocation is valid only when component tickets cannot co-win.
    rows, components = ticket["selections"], ticket["components"]
    for a, b in itertools.combinations(components, 2):
        if not any(rows[i]["match_id"] == rows[j]["match_id"] and disjoint(rows[i], rows[j])
                   for i in a["selections"] for j in b["selections"]):
            raise ValueError("equal-return allocation requires mutually exclusive component tickets")
    inv = [1 / c["sp_product"] for c in components]
    total = sum(inv)
    report = payout_distribution(ticket, probabilities, [v / total for v in inv])
    report.update(gross_multiple_if_hit=1 / total, breakeven_hit_probability=total)
    return report


def matches_receipt(ref, receipt):
    try:
        if receipt.get("reference_sha256"):
            return local.digest(ref) == receipt["reference_sha256"]
        return all(ref.get(k) == receipt.get(k) for k in ("source", "source_url", "observed_at", "lineage"))
    except (TypeError, ValueError):
        return False


def source_scenarios(ticket, evidence, matches, now):
    """Keep complete sources intact per match; one incomplete feed is not a model."""
    refs = {m["match_id"]: m for m in evidence["matches"]}
    groups = defaultdict(list)
    for i, row in enumerate(ticket["selections"]):
        groups[row["match_id"]].append(i)
    variants, excluded = [], []
    for mid, indices in groups.items():
        current, seen = [], set()
        accepted = {r["lineage"]: r for r in matches[mid]["source_receipts"]}
        for ref in refs.get(mid, {}).get("references", []):
            if not isinstance(ref, dict):
                continue
            lineage = ref.get("lineage")
            if lineage not in accepted or lineage in seen:
                continue
            receipt = accepted[lineage]
            if not matches_receipt(ref, receipt):
                continue
            line = next((r["handicap"] for r in ticket["selections"]
                         if r["match_id"] == mid and r["play"] == "RQSPF"), 0)
            try:
                base, _, _ = local.reference_model(ref, now, local.timestamp(matches[mid]["kickoff"]), line)
                values = {i: base[ticket["selections"][i]["play"]][ticket["selections"][i]["outcome"]]
                          for i in indices}
                seen.add(lineage)
                current.append((ref["source"], values, {k: ref[k] for k in
                               ("source", "source_url", "kind", "lineage", "observed_at")}))
            except (KeyError, TypeError, ValueError) as exc:
                excluded.append(f"{mid}/{ref.get('source')}: {exc}")
        if not current:
            return [], excluded + [f"{mid}: no complete source for original ticket"]
        variants.append(current)
    if math.prod(map(len, variants)) > 1000:
        raise ValueError("too many source scenarios")
    results = []
    for variant in itertools.product(*variants):
        ps = [None] * len(ticket["selections"])
        for _, values, _ in variant:
            for i, value in values.items():
                ps[i] = value
        try:
            metrics = payout_distribution(ticket, ps)
            results.append({"sources": [v[0] for v in variant],
                            "source_receipts": [v[2] for v in variant], **metrics})
        except ValueError as exc:
            excluded.append(str(exc))
    return results, excluded


def relative_shortlist(rows):
    eligible = [r for r in rows if r.get("metrics") and not r.get("unavailable")]
    if not eligible:
        return []
    # Two disclosed objectives, not a retrospectively fitted composite score.
    safety = max(eligible, key=lambda r: (r["source_floor_hit"],
                 r["history"].get("wilson_low", -1), r["ticket_id"]))
    picks = [{"ticket_id": safety["ticket_id"], "role": "命中优先的相对候选",
              "interpretation_pending": safety["interpretation_pending"],
              "buy_qualified": safety["buy_qualified"]}]
    remaining = [r for r in eligible if r is not safety]
    if remaining:
        value = max(remaining, key=lambda r: (r["source_floor_ev"],
                    r["history"].get("wilson_low", -1), r["ticket_id"]))
        picks.append({"ticket_id": value["ticket_id"], "role": "价格优先的相对候选",
                      "interpretation_pending": value["interpretation_pending"],
                      "buy_qualified": value["buy_qualified"]})
    by_id = {row["ticket_id"]: row for row in rows}
    for pick in picks:
        row = by_id[pick["ticket_id"]]
        pick.update({key: row.get(key, pick["ticket_id"])
                     for key in ("series_id", "series_title", "label")})
    return picks


def buy_blockers(row):
    reasons = []
    if row.get("unavailable") or not row.get("metrics"):
        reasons.append("最终计算、来源或可售时效检查未通过")
    if not row.get("identity_confirmed"):
        reasons.append("海报标题缺失或与固定系列冲突")
    if row.get("interpretation_pending"):
        reasons.append("玩法或让球语义待确认")
    if not row.get("allocation_confirmed"):
        reasons.append("实际金额与分配待确认")
    if row.get("strict_action") != "可考虑":
        reasons.append("原票逐腿、证据或金额检查未通过")
    for name, value in (("中心EV", (row.get("metrics") or {}).get("ev")),
                        ("压力EV", row.get("stress_ev"))):
        if (isinstance(value, bool) or not isinstance(value, (int, float))
                or not math.isfinite(value) or value <= 0):
            reasons.append(name + "未计算或不为正")
    return reasons


def purchase_recommendations(rows):
    eligible = [row for row in rows if not buy_blockers(row)]
    picks = relative_shortlist(eligible)
    for pick in picks:
        pick["role"] = pick["role"].replace("相对候选", "购买候选")
        pick["buy_qualified"] = True
    return picks


def frozen_display_report(frozen, annotations):
    """Name-only derivative: keep probabilities and original picks, never reopen buying."""
    if frozen["annotations_sha256"] != local.digest(annotations):
        raise ValueError("frozen annotations changed; use original notes for historical display")
    report = copy.deepcopy(frozen)
    notes = {n["ticket_id"]: n for n in annotations["tickets"]}
    for row in report["rows"]:
        note = notes[row["ticket_id"]]
        row.update(series_identity(note))
        row.update(allocation_confirmed=note.get("allocation_confirmed") is True,
                   unavailable=True, buy_qualified=False,
                   buy_blockers=["历史展示，不是当前可售方案"])
    report["rows"].sort(key=display_order)
    by_id = {r["ticket_id"]: r for r in report["rows"]}
    historical = copy.deepcopy(frozen["relative_shortlist"])
    for pick in historical:
        pick.update({key: by_id[pick["ticket_id"]][key] for key in ("series_id", "series_title", "label")})
    report.update(mode="historical_name_display_no_buy", historical_relative_shortlist=historical,
                  relative_shortlist=[], purchase_recommendations=[], source_forecast_sha256=local.digest(frozen))
    return report


def match_factors(match, evidence):
    spf = {r["outcome"]: r["probability"] for r in match["rows"] if r["play"] == "SPF"}
    ph, pa = spf.get("主胜"), spf.get("客胜")
    rates = [s["parameters"] for s in match["source_receipts"] if s["parameters"]]
    modeled = [{"lambda_home": r["lambda_home"], "lambda_away": r["lambda_away"],
                "lambda_total": r["lambda_home"] + r["lambda_away"],
                "lambda_difference": r["lambda_home"] - r["lambda_away"],
                "btts_yes": (1 - math.exp(-r["lambda_home"])) * (1 - math.exp(-r["lambda_away"]))}
               for r in rates]
    accepted = {s["lineage"]: s for s in match["source_receipts"]}
    market_btts = [{"source": r["source"], "probability": r["btts_yes"]}
                   for r in evidence.get("references", [])
                   if isinstance(r, dict) and r.get("btts_yes") is not None and r.get("lineage") in accepted
                   and matches_receipt(r, accepted[r["lineage"]])]
    return {"market_home_away_probability_gap": ph - pa if ph is not None and pa is not None else None,
            "market_favorite": (match["home"] if ph > pa else match["away"] if pa > ph else "均衡")
                               if ph is not None and pa is not None else None,
            "poisson_source_factors": modeled, "market_btts": market_btts,
            "manual_probability_shift": 0,
            "method_coverage": evidence.get("method_coverage", {}),
            "note": "市场强弱、lambda和比分是同一链路，不重复算三份独立支持；伤停不凭空加权"}


def independent_ticket_check(ticket, evidence_by_match, matches, now):
    values = []
    for row in ticket["selections"]:
        check = evidence_by_match.get(row["match_id"], {}).get("independent_model_check", {})
        if not isinstance(check, dict):
            return None
        if not isinstance(check.get("source_url"), str) or not check["source_url"].strip():
            return None
        if check.get("selection") != {"play": row["play"], "outcome": row["outcome"]}:
            return None
        if check.get("settlement_scope") != "regulation_90" or check.get("uses_sporttery") is not False:
            return None
        try:
            if (not local.age_ok(check.get("observed_at"), now, 72)
                    or local.timestamp(check["observed_at"]) >= local.timestamp(matches[row["match_id"]]["kickoff"])):
                return None
            values.append(local.number(check.get("published_selected_win_probability"), "published model probability", 0, 1))
        except (KeyError, TypeError, ValueError):
            return None
    if not values:
        return None
    return {**payout_distribution(ticket, values), "role": "unvalidated_independent_model_sensitivity_only",
            "sources": [evidence_by_match[r["match_id"]]["independent_model_check"]["source_url"]
                        for r in ticket["selections"]]}


def build_mentor(review, ledger, annotations, evidence, now):
    history = history_summary(ledger, review["business_date"])
    if annotations["business_date"] != review["business_date"]:
        raise ValueError("annotation date mismatch")
    notes = {a["ticket_id"]: a for a in annotations["tickets"]}
    if len(notes) != len(annotations["tickets"]) or set(notes) != {t["id"] for t in review["tickets"]}:
        raise ValueError("annotations must identify every original ticket exactly once")
    matches = {m["match_id"]: m for m in review["matches"]}
    evidence_by_match = {m["match_id"]: m for m in evidence["matches"]}
    rows = []
    stale = not local.age_ok(review["snapshot_at"], now, .5)
    for ticket in review["tickets"]:
        note = notes[ticket["id"]]
        mids = {s["match_id"] for s in ticket["selections"]}
        # Failed semantics can be calculated conditionally, but never promoted to a buy.
        pending = note.get("semantics_confirmed") is not True
        hard_stop = any(any(word in reason for word in ("已开赛", "截止时间已到", "非销售状态", "停售时间"))
                        for s in ticket["selections"] for reason in s["reasons"])
        row = dict(ticket_id=ticket["id"], **series_identity(note),
                   history=history.get(note["series_id"], {}), metrics=None,
                   strict_action=ticket["action"], interpretation_pending=pending,
                   unavailable=bool(stale or ticket.get("invalid") or hard_stop),
                   buy_qualified=False,
                   allocation_confirmed=note.get("allocation_confirmed") is True,
                   clarifications=note.get("clarifications", []),
                   unit_cost_yuan=ticket.get("cost_yuan"),
                   stress_ev=ticket.get("stress_ev"),
                   source_floor_hit=None, source_floor_ev=None,
                   components=ticket["components"], selections=ticket["selections"],
                   evidence_coverage={mid: {"source_count": len(matches[mid]["source_receipts"]),
                        "context": matches[mid]["context"],
                        "warnings": matches[mid]["warnings"],
                        "score_cluster": matches[mid]["score_cluster"],
                        "strength_factors": match_factors(matches[mid], evidence_by_match.get(mid, {}))} for mid in sorted(mids)})
        try:
            row["metrics"] = payout_distribution(ticket)
            try:
                row["equal_return_scenario"] = dutch_distribution(ticket)
            except ValueError as exc:
                row["equal_return_warning"] = str(exc)
            row["independent_model_sensitivity"] = independent_ticket_check(ticket, evidence_by_match, matches, now)
            if row["independent_model_sensitivity"] is None and any(
                    evidence_by_match.get(mid, {}).get("independent_model_check") for mid in mids):
                row["independent_model_warning"] = "可选独立模型字段/时效/同方向检查未通过；未混入主概率"
            scenarios, excluded = source_scenarios(ticket, evidence, matches, now)
            row.update(source_scenarios=scenarios, excluded_scenarios=excluded)
            if not scenarios:
                row["unavailable"] = True
            else:
                row.update(source_floor_hit=min(s["hit_probability"] for s in scenarios),
                           source_ceiling_hit=max(s["hit_probability"] for s in scenarios),
                           source_floor_ev=min(s["ev"] for s in scenarios),
                           source_ceiling_ev=max(s["ev"] for s in scenarios))
            if abs(row["metrics"]["ev"] - ticket["ev"]) > 1e-8:
                raise ValueError("payout/legacy expected-value reconciliation failed")
        except ValueError as exc:
            row.update(calculation_warning=str(exc), unavailable=True)
        row["buy_blockers"] = buy_blockers(row)
        row["buy_qualified"] = not row["buy_blockers"]
        rows.append(row)
    rows.sort(key=display_order)
    labels = [row["label"] for row in rows]
    if len(labels) != len(set(labels)):
        raise ValueError("duplicate poster labels: disambiguate by match/selection, not image order")
    return {"schema_version": "sporttery-mentor-review/v1", "generated_at": now.isoformat(),
            "business_date": review["business_date"], "snapshot_at": review["snapshot_at"],
            "mode": "local_prematch_original_plan_review_no_orders",
            "code_sha256": hashlib.sha256(Path(__file__).read_bytes()).hexdigest(),
            "identity_code_sha256": hashlib.sha256(Path(__file__).with_name("sporttery_names.py").read_bytes()).hexdigest(),
            "history_sha256": local.digest(ledger), "annotations_sha256": local.digest(annotations),
            "review_sha256": local.digest(review), "rows": rows,
            "relative_shortlist": relative_shortlist(rows),
            "purchase_recommendations": purchase_recommendations(rows),
            "policy": {"history_probability_weight": 0,
                       "history_usage": "reported_and_exact_ranking_tie_break_only",
                       "shortlist_objectives": ["highest_worst_source_hit_probability",
                                                "highest_worst_source_ev_of_remaining"],
                       "shortlist_is_buy_permission": False,
                       "purchase_count": "0..2_after_final_gates",
                       "unknown_allocation": "equal_stake_and_equal_return_scenarios_only",
                       "confidence": "source_range_not_calibrated_confidence_interval"}}


def render(report):
    pct = lambda v: local.fmt(v, True)
    historical = report.get("mode") == "historical_name_display_no_buy"
    comparison = report.get("historical_relative_shortlist", []) if historical else report["relative_shortlist"]
    buys = report.get("purchase_recommendations", [])
    heading = "历史展示：不产生今日购买建议" if historical else (
        "购买建议：" + "；".join(p["label"] for p in buys) if buys else "今天没有通过检查的购买方案")
    lines = [heading, "", "# 店铺原方案导师评判", "",
             f"销售日：{report['business_date']}；官方快照：{report['snapshot_at']}",
             "", "历史中/不中按用户确认可靠的数据采信。返奖含本金；历史收益按海报列示值重构，不等于逐笔兑奖流水。",
             "赛前概率不套用历史命中率；以下是等额基础注的模型估计，尚未建立盈利回测。", "",
             "|原方案|历史命中|历史净收益/ROI|赛前命中估计|中心EV|压力EV*|相对评判|",
             "|---|---:|---:|---:|---:|---:|---|"]
    chosen = {p["ticket_id"]: p["role"] for p in comparison}
    for row in report["rows"]:
        h, m = row["history"], row["metrics"] or {}
        hist = f"{h.get('wins', 0)}/{h.get('samples', 0)} ({pct(h.get('hit_rate'))})"
        lines.append(f"|{row['label']}|{hist}|{local.fmt(h.get('reconstructed_net_yuan'))}元 / {pct(h.get('reconstructed_roi'))}|"
                     f"{pct(m.get('hit_probability'))}|{pct(m.get('ev'))}|{pct(row['stress_ev'])}|{chosen.get(row['ticket_id'], '不入前二')}|")
    lines += ["", "相对候选只回答本次原方案里先看谁，不代表正EV或可以直接购买。任何语义、金额、停售门控仍有效。",
              "*压力EV是敏感性情景，不是最大可能亏损或统计置信下界；明细见同目录review.md。", "",
              "## 原先相对挑选（不事后改选）" if historical else "## 相对比较（不是购买建议）", ""]
    for pick in comparison:
        row = next(r for r in report["rows"] if r["ticket_id"] == pick["ticket_id"])
        lines.append(f"- {row['label']}：{pick['role']}；中心EV {pct(row['metrics']['ev'])}；"
                     + ("；".join(row["buy_blockers"]) or "通过检查，仍不保证收益"))
    if not comparison:
        lines.append("无合法、未过期且可完整计算的方案可供当前排序。")
    lines += ["", "## 待确认事项与逐票明细", ""]
    for row in report["rows"]:
        m, d, h = row["metrics"] or {}, row.get("equal_return_scenario", {}), row["history"]
        lines += [f"## {row['label']}",
                  f"- 严格价值结论：{row['strict_action']}；语义待确认：{'是' if row['interpretation_pending'] else '否'}；购买门控通过：{'是' if row['buy_qualified'] else '否'}。",
                  f"- 历史Wilson区间：{pct(h.get('wilson_low'))}—{pct(h.get('wilson_high'))}；只涵盖已展示、已结算行。",
                  f"- 赛前多来源命中范围：{pct(row.get('source_floor_hit'))}—{pct(row.get('source_ceiling_hit'))}；"
                  f"EV范围：{pct(row.get('source_floor_ev'))}—{pct(row.get('source_ceiling_ev'))}。",
                  f"- 等额情景：中任一注 {pct(m.get('hit_probability'))}；整票净盈利 {pct(m.get('profit_probability'))}；"
                  f"零返奖 {pct(m.get('zero_return_probability'))}。",
                  f"- 等返奖情景：命中返还本金的 {local.fmt(d.get('gross_multiple_if_hit'))} 倍；"
                  f"回本所需命中率 {pct(d.get('breakeven_hit_probability'))}；EV {pct(d.get('ev'))}。",
                  "- 所有金额仅为数学情景，不默认为用户投入1000元，也不默认店铺已按等额/等返奖拆票。"]
        lines += [f"- 待核对：{s}" for s in row["clarifications"]]
        independent = row.get("independent_model_sensitivity")
        if independent:
            lines += [f"- 独立模型敏感性（不混入市场中心）：命中 {pct(independent['hit_probability'])}；"
                      f"EV {pct(independent['ev'])}；未验证校准，不选取较乐观一侧冒充准确率。"]
        lines += ["- 原票选项与当前价格："]
        for s in row["selections"]:
            lines.append(f"  - {s['match_id']} {s['play']} / {s['outcome']} / 主队让球{s['handicap']:g}："
                         f"SP {s['sp']:g}；概率 {pct(s['probability'])}。")
        for mid, coverage in row["evidence_coverage"].items():
            lines += [f"- {mid}：{coverage['source_count']}个有效来源；{coverage['context'].get('summary', '背景缺失')}"]
            factors = coverage["strength_factors"]
            lines += [f"  - 市场相对强方：{factors['market_favorite']}；主胜减客胜概率差：{pct(factors['market_home_away_probability_gap'])}。"]
            for f in factors["poisson_source_factors"]:
                lines.append(f"  - 源模型lambda：主{f['lambda_home']:.2f} / 客{f['lambda_away']:.2f}；总{f['lambda_total']:.2f}；"
                             f"模型双方进球 {f['btts_yes']:.1%}。")
            lines += [f"  - BTTS市场：{s['source']} {s['probability']:.1%}" for s in factors["market_btts"]]
            lines += [f"  - 方法覆盖：{key}：{value}" for key, value in factors["method_coverage"].items()]
            lines += [f"  - 来源：{url}" for url in coverage["context"].get("sources", [])]
        if row.get("calculation_warning"):
            lines.append(f"- 计算缺口：{row['calculation_warning']}")
        if row.get("independent_model_warning"):
            lines.append(f"- {row['independent_model_warning']}")
        lines.append("")
    return "\n".join(lines) + "\n"


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ("plan", "evidence", "history", "annotations"):
        parser.add_argument("--" + name, required=True)
    parser.add_argument("--snapshot")
    parser.add_argument("--poster", action="append", default=[], help="ticket_id=/absolute/poster/path")
    parser.add_argument("--source-artifact", action="append", default=[])
    parser.add_argument("--artifact-receipts", type=Path)
    parser.add_argument("--out-dir", default=str(local.ROOT / "reports/local_sporttery"))
    args = parser.parse_args(argv)
    plan, evidence, ledger, notes = [local.load_json(getattr(args, key))
                                     for key in ("plan", "evidence", "history", "annotations")]
    snapshot = local.load_json(args.snapshot) if args.snapshot else local.collect_snapshot(plan["business_date"])
    now = datetime.now(timezone.utc)
    review = local.build_review(plan, snapshot, evidence, now)
    report = build_mentor(review, ledger, notes, evidence, now)
    from sporttery_trust import apply_review_gates, build_audit, explicit_artifacts, freeze_outputs, render as render_trust
    audit = build_audit(plan, snapshot, evidence, now, notes, review,
                        explicit_artifacts(args.poster, args.source_artifact,
                                           local.load_json(args.artifact_receipts) if args.artifact_receipts else None))
    folder = Path(args.out_dir) / (now.astimezone(local.SHANGHAI).strftime("%Y%m%d_%H%M%S_%f") + "_mentor")
    folder.mkdir(parents=True, exist_ok=False)
    for filename, value in (("shop_plan", plan), ("evidence", evidence), ("history", ledger),
                            ("annotations", notes), ("snapshot", snapshot),
                            ("legacy_review", review), ("legacy_mentor", report),
                            ("review", apply_review_gates(review, audit)), ("mentor", audit), ("trust", audit)):
        local.write_json(folder / f"{filename}.json", value)
    labels = {row["ticket_id"]: row["label"] for row in report["rows"]}
    (folder / "legacy_review.md").write_text("历史方法比较，不是购买建议。\n" + local.render_report(review, labels), encoding="utf-8")
    (folder / "review.md").write_text(render_trust(audit), encoding="utf-8")
    (folder / "mentor.md").write_text(render_trust(audit), encoding="utf-8")
    (folder / "delivery.md").write_text(render_trust(audit), encoding="utf-8")
    freeze_outputs(folder, plan=plan, snapshot=snapshot, evidence=evidence, annotations=notes,
                   review=apply_review_gates(review, audit), audit=audit, history=ledger)
    print(folder)
    print("购买建议：" + ("；".join(p["label"] for p in audit["purchase_recommendations"])
                      or "今天没有通过检查的购买方案"))
    print("相对比较（非购买建议）：" + "；".join(p["label"] for p in audit["relative_shortlist"]))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

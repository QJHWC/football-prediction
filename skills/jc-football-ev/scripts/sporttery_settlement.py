#!/usr/bin/env python3
"""Offline settlement of frozen Sporttery forecasts; never fetch odds or place bets."""

from __future__ import annotations

import argparse
import hashlib
import json
import math
import os
import tempfile
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import urlparse

import sporttery_local as local
import sporttery_mentor as mentor
from sporttery_names import display_order, series_identity


def score_pair(value):
    if (not isinstance(value, list) or len(value) != 2
            or any(type(v) is not int or v < 0 for v in value)):
        raise ValueError("score must be two nonnegative integer regulation goals")
    return value


def validate_results(document, review, now):
    if document.get("schema_version") != "sporttery-results/v1":
        raise ValueError("results schema must be sporttery-results/v1")
    if document.get("business_date") != review["business_date"]:
        raise ValueError("result business_date mismatch")
    matches = {m["match_id"]: m for m in review["matches"]}
    checked = {}
    for item in document["matches"]:
        mid = item["match_id"]
        if mid not in matches:
            raise ValueError("result references a match outside the frozen review")
        match = matches[mid]
        if (item["home"], item["away"]) != (match["home"], match["away"]):
            raise ValueError("result home/away identity mismatch")
        observed = local.timestamp(item["observed_at"])
        if not local.timestamp(match["kickoff"]) < observed <= now:
            raise ValueError("result observation must follow kickoff and not be in the future")
        sources = item.get("sources", [])
        if not sources or any(not isinstance(s, dict) or not s.get("title")
                              or urlparse(s.get("url", "")).scheme not in ("http", "https")
                              or not urlparse(s["url"]).netloc for s in sources):
            raise ValueError("result requires named, traceable source URLs")
        ready = item.get("status") == "finished" and item.get("settlement_scope") == "regulation_90"
        goals = score_pair(item["score_90"]) if ready else None
        half = score_pair(item["half_time"]) if ready and item.get("half_time") is not None else None
        if half and any(h > f for h, f in zip(half, goals)):
            raise ValueError("half-time score exceeds regulation score")
        for source in sources:
            if ready and source.get("score_90") is not None and score_pair(source["score_90"]) != goals:
                raise ValueError("conflicting sourced regulation results")
            if ready and source.get("half_time") is not None:
                source_half = score_pair(source["half_time"])
                if half is None or source_half != half:
                    raise ValueError("conflicting or missing sourced half-time result")
        row = {**item, "ready": ready, "score_90": goals, "half_time": half}
        if mid in checked:
            signature = lambda x: (x["status"], x.get("settlement_scope"), x["score_90"], x["half_time"])
            if signature(checked[mid]) != signature(row):
                raise ValueError("conflicting duplicate result")
            continue
        checked[mid] = row
    return checked


def settle_ticket(ticket, results):
    selections, components = ticket["selections"], ticket["components"]
    if ticket.get("invalid") or not selections or not components:
        raise ValueError("invalid frozen ticket/components")
    if "base_bets" in ticket and ticket["base_bets"] != len(components):
        raise ValueError("frozen component count mismatch")
    if "multiplier" in ticket:
        multiplier = local.number(ticket["multiplier"], "multiplier", 1)
        if multiplier != int(multiplier) or not math.isclose(ticket["cost_yuan"], 2 * multiplier * len(components)):
            raise ValueError("frozen example cost does not reconcile")
    resolved = []
    for selection in selections:
        if selection.get("outcome") not in local.LABELS.get(selection.get("play"), []):
            raise ValueError("unknown frozen selection")
        result = results.get(selection["match_id"])
        if not result or not result["ready"]:
            return {"status": "pending", "reason": "缺少带来源的90分钟最终赛果"}
        half = result.get("half_time")
        if selection["play"] == "BQC" and half is None:
            return {"status": "pending", "reason": "半全场缺少半场赛果"}
        line = local.number(selection["handicap"], "handicap")
        if line != int(line):
            raise ValueError("Sporttery handicap must be an integer")
        label = local.label_for(selection["play"], *result["score_90"], handicap=line,
                                half=local.result(*half) if half is not None else None)
        resolved.append({"match_id": selection["match_id"], "play": selection["play"],
                         "handicap": line, "selection": selection["outcome"],
                         "settled_outcome": label, "won": selection["outcome"] == label,
                         "score_90": result["score_90"], "sources": result["sources"]})
    bets, seen = [], set()
    for component in components:
        indices = component["selections"]
        if (not indices or any(type(i) is not int or not 0 <= i < len(selections) for i in indices)
                or len({selections[i]["match_id"] for i in indices}) != len(indices)):
            raise ValueError("invalid component indices or repeated match")
        key = tuple(sorted(indices))
        if key in seen:
            raise ValueError("duplicate component in frozen ticket")
        seen.add(key)
        sp = math.prod(local.number(selections[i]["sp"], "frozen SP", 1) for i in indices)
        if not math.isclose(sp, local.number(component["sp_product"], "component SP", 1), rel_tol=1e-10):
            raise ValueError("component SP does not reconcile with frozen selections")
        won = all(resolved[i]["won"] for i in indices)
        bets.append(dict(selections=indices, won=won, frozen_sp_product=sp,
                         gross_multiple=sp if won else 0.0))
    gross = sum(b["gross_multiple"] for b in bets) / len(bets)
    equal = dict(gross_multiple=gross, net_multiple=gross - 1,
                 profit=gross > 1 + 1e-10, allocation_fractions=[1 / len(bets)] * len(bets))
    dutch = None
    # Only compute the equal-return scenario when mutually exclusive bets are proved.
    try:
        fractions = mentor.dutch_distribution(ticket)["allocation_fractions"]
        value = sum(w * b["gross_multiple"] for w, b in zip(fractions, bets))
        dutch = dict(gross_multiple=value, net_multiple=value - 1,
                     allocation_fractions=fractions)
    except ValueError:
        pass
    return dict(status="settled", hit=any(b["won"] for b in bets),
                resolved_selections=resolved, components=bets,
                equal_stake_scenario=equal, equal_return_scenario=dutch,
                actual_purchase=None, actual_net_yuan=None,
                payout_note="每票总本金归一为1；冻结SP、税前未计奖限/舍入；不是实际出票或个人损益")


def settle_ticket_cashflows(ticket, results):
    """Shared money kernel for a sourced final outcome; never actual cash receipts."""
    from sporttery_payoffs import prepare_ticket, settle_prepared
    prepared = prepare_ticket(ticket)
    states = []
    for selection in ticket['selections']:
        result = results.get(selection['match_id'])
        if not result or not result.get('ready'):
            return dict(status='pending', reason_code='FINAL_RESULT_MISSING')
        if result.get('status') != 'finished' or result.get('settlement_scope') != 'regulation_90':
            return dict(status='pending', reason_code='FINAL_RESULT_MISSING')
        half = result.get('half_time')
        if selection['play'] == 'BQC' and half is None:
            return dict(status='pending', reason_code='HALF_TIME_RESULT_MISSING')
        score_pair(result['score_90'])
        if half is not None:
            score_pair(half)
            if any(h > f for h, f in zip(half, result['score_90'])):
                raise ValueError('HALF_EXCEEDS_FULL')
        label = local.label_for(selection['play'], *result['score_90'], handicap=selection['handicap'],
                                half=local.result(*half) if half else None)
        states.append('won' if label == selection['outcome'] else 'lost')
    cash = settle_prepared(prepared, states)
    cash['scope'] = 'sourced_final_score_scenario_not_official_redemption_or_actual_profit'
    return cash


def build_cash_preview(review, frozen, annotations, results, now, *, manifest=None, raw_plan=None):
    """Keep ordinary cent-accurate outcomes separate from the v1 normalized ledger."""
    checked = validate_results(results, review, now)
    notes = {n['ticket_id']: n for n in annotations['tickets']}
    predictions = {r['ticket_id']: r for r in frozen['rows']}
    if set(notes) != {t['id'] for t in review['tickets']} or set(predictions) != set(notes):
        raise ValueError('frozen original ticket identities differ')
    from sporttery_evidence import canonical_hash, ticket_identity, verify_manifest
    from sporttery_ledger import make_event
    plan_ids = {}
    decision_id = local.digest(frozen)
    if manifest is not None:
        verify_manifest(manifest)
        required = {'plan', 'snapshot', 'evidence', 'annotations', 'review', 'mentor'}
        if not required <= set(manifest.get('input_sha256', {})):
            raise ValueError('FINAL_OUTPUT_BINDING_REQUIRED')
        for name, value in dict(plan=raw_plan, review=review, mentor=frozen, annotations=annotations).items():
            if value is None or canonical_hash(value) != manifest['input_sha256'][name]:
                raise ValueError('frozen input mismatch: ' + name)
        plan_ids = {t['ticket_id']: t['plan_id'] for t in manifest['tickets']}
        if len(plan_ids) != len(manifest['tickets']) or set(plan_ids) != set(notes):
            raise ValueError('frozen manifest ticket identities differ')
        decision_id = manifest['manifest_sha256']
    elif frozen.get('schema_version') == 'sporttery-trust-review/v2-shadow':
        raise ValueError('FINAL_OUTPUT_BINDING_REQUIRED')
    elif raw_plan is not None:
        if local.digest(raw_plan) != review['plan_sha256']:
            raise ValueError('frozen input mismatch: plan')
        plan_ids = {t['id']: ticket_identity(t, sales_day=review['business_date'], matches=review['matches'])
                    for t in raw_plan['tickets']}
    rows, events = [], []
    for ticket in review['tickets']:
        row = dict(ticket_id=ticket['id'], **series_identity(notes[ticket['id']]),
                   actual_net_cents=None, actual_purchase=None,
                   frozen_probability=(predictions[ticket['id']].get('metrics') or {}).get('hit_probability'),
                   frozen_ev=(predictions[ticket['id']].get('metrics') or {}).get('ev'))
        try:
            row['cash_scenario'] = settle_ticket_cashflows(ticket, checked)
            row['status'] = row['cash_scenario']['status']
            if notes[ticket['id']].get('semantics_confirmed') is not True:
                row['status'] = 'conditional'
            matches = {m['match_id']: m for m in review['matches']}
            if any(local.timestamp(review['generated_at']) >= local.timestamp(matches[s['match_id']]['kickoff'])
                   for s in ticket['selections']):
                row['status'] = 'unavailable'
                row['reason_code'] = 'DECISION_AFTER_KICKOFF'
        except (ValueError, TypeError, KeyError) as exc:
            row.update(status='unavailable', reason=str(exc))
        try:
            cash = row.get('cash_scenario', {})
            if frozen.get('reconstruction', {}).get('not_an_original_published_forecast') is True:
                raise ValueError('RECONSTRUCTION_EVALUATION_NOT_A_NEW_LEDGER_ENTITY')
            if ticket['id'] not in plan_ids:
                raise ValueError('raw frozen plan identity is required for draft events')
            plan_id = plan_ids[ticket['id']]
            final = row['status'] == 'settled'
            events.append(make_event(
                ledger_kind='simulation', entity_id=local.digest([decision_id, plan_id, ticket.get('cost_yuan')]),
                plan_id=plan_id, decision_id=decision_id, sales_day=review['business_date'],
                recorded_at=now, effective_at=now,
                status='settled' if final else ('pending' if row['status'] == 'pending' else 'unavailable'),
                cost_cents=cash.get('cost_cents'), winnings_cents=cash.get('prize_cents') if final else None,
                refund_cents=cash.get('refund_cents') if final else None,
                rule_version=cash.get('rule_profile'),
                evidence=[dict(role='sourced_result_transcription', sha256=local.digest(results), known_at=now)],
                match_ids=['sporttery:' + str(m['official_match_id']) for m in review['matches']
                           if m['match_id'] in {s['match_id'] for s in ticket['selections']}]))
        except (ValueError, TypeError, KeyError) as exc:
            row['event_unavailable_reason'] = str(exc)
        rows.append(row)
    return dict(schema_version='sporttery-cash-preview/v1', generated_at=now.isoformat(), rows=rows,
                frozen_sha256=local.digest(frozen), results_sha256=local.digest(results),
                simulation_events=events, events_are_uncommitted_drafts=True,
                ledger_written=False, actual_profit_verified=False)


def probability_scores(row, evidence, hit):
    forecasts = {}
    if row.get("metrics"):
        forecasts["frozen_consensus"] = row["metrics"]["hit_probability"]
    # Source names must be unambiguous within each match; never relabel a model as market data.
    mids = list(dict.fromkeys(s["match_id"] for s in row["selections"]))
    refs = {m["match_id"]: m["references"] for m in evidence["matches"]}
    market = []
    for scenario in row.get("source_scenarios", []):
        receipts = scenario.get("source_receipts")
        if receipts:
            if len(receipts) == len(mids) and all(r.get("kind") in ("bookmaker", "prediction_market") for r in receipts):
                market.append(scenario["hit_probability"])
            continue
        sources = scenario.get("sources", [])
        if len(sources) != len(mids):
            continue
        groups = [[r for r in refs.get(mid, []) if r.get("source") == name]
                  for mid, name in zip(mids, sources)]
        if all(len(g) == 1 and g[0].get("kind") in ("bookmaker", "prediction_market") for g in groups):
            market.append(scenario["hit_probability"])
    if market:
        forecasts["market_baseline"] = sum(market) / len(market)
    independent = row.get("independent_model_sensitivity")
    if independent:
        forecasts["independent_model_unvalidated"] = independent["hit_probability"]
    scores = {}
    for name, value in forecasts.items():
        p = local.number(value, "frozen probability", 0, 1)
        clipped = min(1 - 1e-15, max(1e-15, p))
        scores[name] = dict(probability=p, brier=(p - int(hit)) ** 2,
                            log_loss=-math.log(clipped if hit else 1 - clipped))
    return scores


def semantic_key(day, provider, series, choices, components):
    # Official match id + sales date identify the fixture; names remain a separate validation.
    identity = lambda s: [s["match_id"], s["play"], float(s["handicap"]), s.get("outcome", s.get("selection"))]
    canonical = sorted([sorted([identity(choices[i]) for i in c["selections"]]) for c in components])
    return local.digest([day, provider, series, canonical])


def ticket_key(review, note, ticket):
    return semantic_key(review["business_date"], review["provider"], note["series_id"],
                        ticket["selections"], ticket["components"])


def summarize(rows):
    def group(values):
        settled = [r for r in values if r.get("status") == "settled"]
        n = len(settled)
        estimates = {}
        for key in ("frozen_consensus", "market_baseline", "independent_model_unvalidated"):
            available = [r["forecast_scores"][key] for r in settled if key in r["forecast_scores"]]
            if available:
                estimates[key] = {"samples": len(available), **{
                    metric: sum(s[metric] for s in available) / len(available)
                    for metric in ("brier", "log_loss")}}
        paired = [r for r in settled if all(k in r["forecast_scores"] for k in
                  ("market_baseline", "independent_model_unvalidated"))]
        delta = sum(r["forecast_scores"]["independent_model_unvalidated"]["brier"]
                    - r["forecast_scores"]["market_baseline"]["brier"] for r in paired)
        return dict(samples=n, excluded=len(values) - n,
                    hits=sum(r["hit"] for r in settled),
                    hit_rate=sum(r["hit"] for r in settled) / n if n else None,
                    equal_stake_scenario_roi=sum(r["equal_stake_scenario"]["net_multiple"] for r in settled) / n if n else None,
                    forecast_scores=estimates, paired_model_vs_market=dict(samples=len(paired),
                        mean_brier_difference=delta / len(paired) if paired else None))
    return {"all_original_plans": group(rows),
            "frozen_relative_picks": group([r for r in rows if r["was_relative_pick"]]),
            "frozen_purchase_recommendations": group([r for r in rows if r["was_purchase_recommendation"]]),
            "note": "相对挑选不是已购买；ROI是每原票等本金的冻结SP情景；小样本不能证明模型有效或据此调参"}


def build_settlement(review, frozen, annotations, evidence, results, now):
    if frozen["review_sha256"] != local.digest(review):
        raise ValueError("frozen review hash mismatch")
    if review["evidence_sha256"] != local.digest(evidence):
        raise ValueError("frozen evidence hash mismatch")
    if frozen["annotations_sha256"] != local.digest(annotations):
        raise ValueError("frozen annotation hash mismatch")
    checked = validate_results(results, review, now)
    notes = {n["ticket_id"]: n for n in annotations["tickets"]}
    predictions = {r["ticket_id"]: r for r in frozen["rows"]}
    ids = {t["id"] for t in review["tickets"]}
    if set(notes) != ids or set(predictions) != ids or len(notes) != len(annotations["tickets"]):
        raise ValueError("frozen tickets/annotations/predictions mismatch")
    picks = {p["ticket_id"] for p in frozen["relative_shortlist"]}
    buys = {p["ticket_id"] for p in frozen.get("purchase_recommendations", [])}
    matches = {m["match_id"]: m for m in review["matches"]}
    rows = []
    for ticket in review["tickets"]:
        note, prediction = notes[ticket["id"]], predictions[ticket["id"]]
        row = {"ticket_id": ticket["id"], **series_identity(note),
               "business_date": review["business_date"], "provider": review["provider"],
               "was_relative_pick": ticket["id"] in picks,
               "was_purchase_recommendation": ticket["id"] in buys,
               "frozen_probability": (prediction.get("metrics") or {}).get("hit_probability"),
               "frozen_ev": (prediction.get("metrics") or {}).get("ev"),
               "forecast_scores": {}}
        try:
            row["sample_key"] = ticket_key(review, note, ticket)
            if any(not local.timestamp(review["generated_at"]) < local.timestamp(matches[s["match_id"]]["kickoff"])
                   for s in ticket["selections"]):
                raise ValueError("forecast was not frozen before kickoff")
            outcome = settle_ticket(ticket, checked)
            row.update(outcome)
            if row["status"] == "settled":
                row["forecast_scores"] = probability_scores(prediction, evidence, row["hit"])
                if note.get("semantics_confirmed") is not True or not row["identity_confirmed"]:
                    row.update(status="conditional", reason="原票语义或标题未确认；不计正式命中率")
        except (KeyError, TypeError, ValueError) as exc:
            row.update(status="blocked", reason=str(exc))
        rows.append(row)
    rows.sort(key=display_order)
    return {"schema_version": "sporttery-settlement/v1", "business_date": review["business_date"],
            "generated_at": now.isoformat(), "mode": "local_offline_settlement_no_orders",
            "frozen_forecast_sha256": local.digest(frozen), "results_sha256": local.digest(results),
            "rows": rows, "summary": summarize(rows),
            "policy": {"formula_changes": False, "scope": "regulation_90",
                       "log_loss_probability_clip": 1e-15, "actual_purchase_accounting": "not_provided"}}


def same_signature(left, right):
    if isinstance(left, bool) or isinstance(right, bool):
        return type(left) is type(right) and left == right
    if isinstance(left, (int, float)) and isinstance(right, (int, float)):
        if not math.isfinite(left) or not math.isfinite(right):
            raise ValueError("nonfinite settlement signature")
        return math.isclose(left, right, rel_tol=1e-12, abs_tol=1e-12)
    if type(left) is not type(right):
        return False
    if isinstance(left, list):
        return len(left) == len(right) and all(same_signature(a, b) for a, b in zip(left, right))
    if isinstance(left, dict):
        return left.keys() == right.keys() and all(same_signature(left[k], right[k]) for k in left)
    return left == right


def merge_ledger(ledger, report):
    if ledger.get("schema_version") != "sporttery-settlement-ledger/v1":
        raise ValueError("unknown settlement ledger schema")
    records = {}
    for row in ledger.get("rows", []) + report["rows"]:
        if row["status"] not in ("settled", "conditional"):
            continue
        # Ignore retrieval timestamps/labels when deduplicating; frozen probabilities and picks must agree.
        signature = {k: row.get(k) for k in ("status", "hit", "frozen_probability", "frozen_ev", "forecast_scores",
                     "was_relative_pick", "was_purchase_recommendation")}
        for name in ("equal_stake_scenario", "equal_return_scenario"):
            scenario = row.get(name)
            if scenario:
                weights = []
                for component, weight in zip(row["components"], scenario["allocation_fractions"]):
                    choices = sorted([[s[k] for k in ("match_id", "play", "handicap", "selection")]
                                      for i in component["selections"] for s in [row["resolved_selections"][i]]])
                    weights.append([choices, weight, component["frozen_sp_product"]])
                signature[name] = {k: v for k, v in scenario.items() if k != "allocation_fractions"}
                signature[name]["allocation_by_component"] = sorted(weights)
        signature["outcomes"] = [{k: s[k] for k in ("match_id", "play", "handicap", "selection", "score_90", "settled_outcome")}
                                  for s in row["resolved_selections"]]
        signature["outcomes"].sort(key=lambda s: json.dumps(s, sort_keys=True))
        key = semantic_key(row["business_date"], row["provider"], row["series_id"],
                           row["resolved_selections"], row["components"])
        if key in records and not same_signature(records[key][0], signature):
            raise ValueError("conflicting settlement/forecast for same original ticket; do not overwrite")
        records.setdefault(key, (signature, {**row, "sample_key": key}))
    rows = [records[key][1] for key in sorted(records)]
    return {"schema_version": "sporttery-settlement-ledger/v1", "rows": rows, "summary": summarize(rows)}


def render(report):
    summary = report["summary"]
    all_plans, picks = summary["all_original_plans"], summary["frozen_relative_picks"]
    fmt = lambda x: local.fmt(x, True)
    lines = [f"# {report['business_date']} 原方案复盘（不是今日购买建议）", "",
             f"正式可核算原方案：{all_plans['hits']}/{all_plans['samples']}中；"
             f"原先挑出的相对候选：{picks['hits']}/{picks['samples']}中。",
             "原票名称与赛前预测不改写；条件判断单列，未取得实际票面不计算个人亏损。", "",
             "|海报名称及原方案|赛前整票命中估计|赛前EV|原相对挑选|结果|等额情景返奖/本金|",
             "|---|---:|---:|---|---|---:|"]
    for row in report["rows"]:
        status = {"settled": "中" if row.get("hit") else "未中", "conditional": "条件判断：" + ("中" if row.get("hit") else "未中"),
                  "pending": "待赛果", "blocked": "不可核算"}[row["status"]]
        gross = (row.get("equal_stake_scenario") or {}).get("gross_multiple")
        lines.append(f"|{row['label']}|{fmt(row['frozen_probability'])}|{fmt(row['frozen_ev'])}|"
                     f"{'是' if row['was_relative_pick'] else '否'}|{status}|{local.fmt(gross)}|")
    for row in report["rows"]:
        lines += ["", f"## {row['label']}"]
        if row.get("reason"):
            lines.append("- " + row["reason"])
        for selection in row.get("resolved_selections", []):
            score = ":".join(map(str, selection["score_90"]))
            links = "；".join(f"[{s['title']}]({s['url']})" for s in selection["sources"])
            lines.append(f"- {selection['match_id']} {score}；{selection['play']} / 让球{selection['handicap']:g} / "
                         f"{selection['selection']} → {selection['settled_outcome']}。{links}")
        for name, value in row["forecast_scores"].items():
            label = {"frozen_consensus": "冻结共识", "market_baseline": "市场基准",
                     "independent_model_unvalidated": "独立模型（未校准）"}[name]
            lines.append(f"- {label}：Brier {value['brier']:.4f}；Log loss {value['log_loss']:.4f}。")
    lines += ["", "## 统计边界", "", "- " + summary["note"],
              "- 返奖倍数包含本金；盈利倍数=返奖倍数−1。展示价不是实际出票赔率。",
              "- 概率评分越低越好；不同模型缺失样本分别计数，模型/市场差异仅用同票配对样本。",
              "- 市场反推也是共识输入，不能称为独立预测成功；本轮不调参、不宣称稳定盈利。", ""]
    return "\n".join(lines)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--run-dir", required=True, help="immutable prematch mentor run")
    parser.add_argument("--results", required=True)
    parser.add_argument("--out-dir", default=str(local.ROOT / "reports/local_sporttery"))
    parser.add_argument("--ledger", help="Deprecated: explicit non-business v1 scenario ledger only; default is preview")
    args = parser.parse_args(argv)
    root = Path(args.run_dir).resolve()
    ledger_path = Path(args.ledger).resolve() if args.ledger else None
    if ledger_path is not None:
        from sporttery_ledger import PROTECTED_PATHS
        if any(ledger_path == p or ledger_path.is_relative_to(p) for p in PROTECTED_PATHS):
            raise ValueError('protected historical ledger cannot be written; use preview or the versioned event API')
    artifacts = {name: local.load_json(root / f"{name}.json") for name in
                 ("review", "mentor", "annotations", "evidence", "shop_plan", "snapshot")}
    review = artifacts["review"]
    frozen_manifest = None
    for field, name in (("plan_sha256", "shop_plan"), ("snapshot_sha256", "snapshot")):
        if review[field] != local.digest(artifacts[name]):
            raise ValueError("frozen input hash mismatch: " + name)
    if artifacts['mentor'].get('schema_version') == 'sporttery-trust-review/v2-shadow':
        from sporttery_evidence import verify_manifest
        frozen_manifest = local.load_json(root / 'manifest.json')
        if not {'plan', 'snapshot', 'evidence', 'annotations', 'review', 'mentor'} <= set(frozen_manifest.get('input_sha256', {})):
            raise ValueError('FINAL_OUTPUT_BINDING_REQUIRED: input-only manifests cannot settle frozen predictions')
        frozen_inputs = dict(plan=artifacts['shop_plan'], snapshot=artifacts['snapshot'],
                             evidence=artifacts['evidence'], annotations=artifacts['annotations'],
                             review=review, mentor=artifacts['mentor'],
                             history=local.load_json(root / 'history.json') if (root / 'history.json').exists() else None)
        verify_manifest(frozen_manifest, inputs=frozen_inputs, allowed_paths=[str(root)])
    results = local.load_json(args.results)
    cash_preview = build_cash_preview(review, artifacts['mentor'], artifacts['annotations'], results,
                                       datetime.now(timezone.utc), manifest=frozen_manifest,
                                       raw_plan=artifacts['shop_plan'])
    if artifacts['mentor'].get('schema_version') == 'sporttery-trust-review/v2-shadow':
        if artifacts['mentor']['input_hashes']['plan'] != local.digest(artifacts['shop_plan']):
            raise ValueError('frozen v2 plan hash mismatch')
        for key in ('snapshot', 'evidence', 'annotations'):
            if artifacts['mentor']['input_hashes'][key] != local.digest(artifacts[key]):
                raise ValueError('frozen v2 input hash mismatch: ' + key)
        if ledger_path is not None:
            raise ValueError('v2 cash results must not be written to a v1 scenario ledger')
        output = Path(args.out_dir).resolve()
        if output == root or root in output.parents:
            raise ValueError('output must not modify the frozen run')
        folder = output / (datetime.now(local.SHANGHAI).strftime('%Y%m%d_%H%M%S_%f') + '_cash_preview')
        folder.mkdir(parents=True, exist_ok=False)
        local.write_json(folder / 'cash_preview.json', cash_preview)
        local.write_json(folder / 'results.json', results)
        print(folder)
        print('仅逐分情景复盘；没有写入账本或实际购票收益。')
        return 0
    report = build_settlement(review, artifacts["mentor"], artifacts["annotations"],
                              artifacts["evidence"], results, datetime.now(timezone.utc))
    if ledger_path is not None and (ledger_path == root or root in ledger_path.parents):
        raise ValueError("ledger must not modify the frozen run")
    ledger = local.load_json(ledger_path) if ledger_path is not None and ledger_path.exists() else {"schema_version": "sporttery-settlement-ledger/v1", "rows": []}
    merged = merge_ledger(ledger, report)
    output = Path(args.out_dir).resolve()
    if output == root or root in output.parents:
        raise ValueError("output must not be inside the frozen run")
    folder = output / (datetime.now(local.SHANGHAI).strftime("%Y%m%d_%H%M%S_%f") + "_settlement")
    folder.mkdir(parents=True, exist_ok=False)
    local.write_json(folder / "results.json", results)
    local.write_json(folder / "settlement.json", report)
    local.write_json(folder / "cash_preview.json", cash_preview)
    local.write_json(folder / "cumulative.json", merged)
    local.write_json(folder / "provenance.json", {"frozen_run": str(root),
        "input_files_sha256": {str(root / f"{name}.json"): hashlib.sha256((root / f"{name}.json").read_bytes()).hexdigest() for name in artifacts},
        "code_sha256": {p.name: hashlib.sha256(p.read_bytes()).hexdigest() for p in
                        (Path(__file__), Path(mentor.__file__), Path(local.__file__), Path(__file__).with_name("sporttery_names.py"))}})
    (folder / "settlement.md").write_text(render(report), encoding="utf-8")
    named = mentor.frozen_display_report(artifacts["mentor"], artifacts["annotations"])
    local.write_json(folder / "frozen_mentor_named.json", named)
    (folder / "frozen_mentor_named.md").write_text(mentor.render(named), encoding="utf-8")
    labels = {row["ticket_id"]: row["label"] for row in named["rows"]}
    (folder / "review.md").write_text("历史快照展示，不是当前购买建议。\n\n" + local.render_report(review, labels), encoding="utf-8")
    if ledger_path is not None and merged != ledger:
        ledger_path.parent.mkdir(parents=True, exist_ok=True)
        fd, temp = tempfile.mkstemp(prefix=".settlement-", dir=ledger_path.parent)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as stream:
                json.dump(merged, stream, ensure_ascii=False, indent=2, allow_nan=False)
                stream.write("\n")
            os.replace(temp, ledger_path)
        finally:
            if os.path.exists(temp):
                os.unlink(temp)
    print(folder)
    print("仅复盘；个人实际损益未核算；" + ("指定情景账本已按原票去重。" if ledger_path else "预览模式，没有写入账本。"))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

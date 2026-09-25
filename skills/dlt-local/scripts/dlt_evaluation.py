"""Draw-grouped retrospective comparisons, never a previously unseen test set."""
from __future__ import annotations

from collections import Counter
from concurrent.futures import ProcessPoolExecutor
from datetime import datetime
import json
from pathlib import Path
import random

import dlt

VERSION = "dlt-retrospective-v2.0"
METRICS = ("front_mean", "back_mean", "any_prize", "high_hit", "winning_tickets")


def history_before(rows, target, window=100):
    eligible = [r for r in rows if r["date"] < target["date"] and r["issue"] < target["issue"]]
    eligible.sort(key=lambda r: (r["date"], r["issue"]))
    if len(eligible) < window:
        raise ValueError("HISTORY_LT_100")
    return eligible[-window:]


def verify_time_split(train, calibration, test, *, training_cutoff, calibration_cutoff):
    """No random split and no not-yet-known labels, including duplicate draw IDs."""
    seen = set()
    previous_day = None
    for partition, rows in (("train", train), ("calibration", calibration), ("test", test)):
        if not rows:
            raise ValueError("EMPTY_TIME_PARTITION")
        for row in rows:
            dlt.validate_row(row)
            if row["issue"] in seen:
                raise ValueError("DRAW_ACROSS_PARTITIONS")
            seen.add(row["issue"])
            if previous_day and row["date"] <= previous_day:
                raise ValueError("NON_FORWARD_SPLIT")
            previous_day = row["date"]
            available = row.get("label_available_at")
            if partition in ("train", "calibration"):
                cutoff = training_cutoff if partition == "train" else calibration_cutoff
                if not available:
                    raise ValueError("LABEL_AVAILABILITY_MISSING")
                stamp, boundary = datetime.fromisoformat(available), datetime.fromisoformat(cutoff)
                if stamp.tzinfo is None or boundary.tzinfo is None or stamp > boundary:
                    raise ValueError("LABEL_TIME_LEAK")
    if train[-1]["date"] >= calibration[0]["date"] or calibration[-1]["date"] >= test[0]["date"]:
        raise ValueError("NON_FORWARD_SPLIT")
    return {"valid": True, "draws": len(seen), "automatic_promotion": False}


def relabel(tickets, seed):
    rng = random.Random(dlt.stable_seed(VERSION, "permutation", seed))
    front, back = list(range(1, 36)), list(range(1, 13))
    rng.shuffle(front)
    rng.shuffle(back)
    return [{"front": sorted(front[n-1] for n in t["front"]),
             "back": sorted(back[n-1] for n in t["back"])} for t in tickets]


def score_tickets(tickets, target):
    hs = [dlt.hits(ticket, target) for ticket in tickets]
    wins = [h >= 3 or b == 2 or (h >= 2 and b >= 1) for h, b in hs]
    return hs, {"front_mean": sum(h for h, _ in hs)/len(hs),
                "back_mean": sum(b for _, b in hs)/len(hs), "any_prize": float(any(wins)),
                "high_hit": float(any(h >= 3 and b >= 1 for h, b in hs)), "winning_tickets": sum(wins)}


def exact_counts(tickets):
    from dlt_coverage import evaluate_portfolio
    result = evaluate_portfolio(tickets)
    return {"counts": result["counts"], "space": result["space"],
            "expected_winning_tickets": result["expected_winning_tickets"], "method": "exact_integer_count"}


def evaluate_research(snapshot_path, out_root, *, seeds=100, replicates=999, template_seed=20260911, workers=4):
    from dlt_coverage import evaluate_portfolio, optimize_any_prize, proven_high_hit
    from dlt_research import shadow_status
    from dlt_runtime import finalize, freeze_sources, policy
    from dlt_statistics import paired_block_summary

    if type(seeds) is not int or not 1 <= seeds <= 100:
        raise ValueError("SEEDS_OUT_OF_RANGE_1_100")
    if type(workers) is not int or not 1 <= workers <= 4:
        raise ValueError("WORKERS_OUT_OF_RANGE_1_4")
    data = dlt.load_snapshot(snapshot_path)
    rows = data["rows"]
    if len(rows) <= 100:
        raise ValueError("NO_EVALUATION_TARGETS")
    out = dlt.run_dir(out_root, "research_v2_evaluate")
    freeze_sources(out)
    cfg = policy()
    protocol = {"version": VERSION, "registered_at": dlt.now(), "policy": cfg,
                "profile": "research-v2", "seeds": list(range(seeds)), "template_seed": template_seed,
                "count": 5, "window": 100, "data_hash": data["data_hash"], "mode": "retrospective",
                "history_use": "ALL input history and previous v1 scores already viewed; NOT independent test",
                "methods": list(cfg["methods"]), "metrics": list(METRICS),
                "mathematical_strategy": "One budgeted exact template frozen before outcomes; per-draw/seed independent relabel. This evaluates this fixed construction, NOT daily optimizer variation.",
                "theoretical_comparison": "Exact uniform-draw coverage for EVERY saved ticket group; math templates reuse proven relabel invariance. Observed minus exact conditional coverage separates structure from historical residual, not proof of prediction.",
                "exact_workers": workers,
                "historical_rule_scope": "Hit conditions scored against CURRENT-rule research predicate, not historic actual awards or money",
                "block_lengths": [100, 50, 200], "bootstrap_replicates": replicates,
                "inference_unit": "draw", "automatic_promotion": False}
    dlt.write_json(out / "protocol.json", protocol)
    dlt.write_json(out / "snapshot.json", data)
    anchor = dlt.tickets(template_seed, "uniform", 5)
    optimized = optimize_any_prize(template_seed, anchor, count=5,
                                   budget=cfg["search"]["total_evaluation_budget"], starts=cfg["search"]["starts"])
    high = proven_high_hit(template_seed, count=5)
    high = high["tickets"] if isinstance(high, dict) else high
    templates = {"any_prize_coverage": optimized["tickets"], "high_hit_proven": high}
    theoretical = {m: evaluate_portfolio(ts) for m, ts in templates.items()}
    dlt.write_json(out / "templates.json", {"tickets": templates, "coverage": theoretical,
                                           "search": optimized, "frozen_before_outcomes_at": dlt.now(),
                                           "number_permutation_invariance": True})
    shadow = shadow_status()
    methods = [m for m in cfg["methods"] if m != "paper_shadow"]
    totals = {m: Counter() for m in methods}
    per_draw = []
    record_count = 0
    with ProcessPoolExecutor(max_workers=workers) as pool, (out / "outcomes.jsonl").open("x", encoding="utf-8") as stream:
        for idx in range(100, len(rows)):
            target = rows[idx]
            train = history_before(rows[:idx], target)
            weights = dlt.history_weights(train)
            window_hash = dlt.digest(train)
            daily = {m: {metric: 0.0 for metric in METRICS} for m in methods}
            daily_theory = {m: {metric: 0.0 for metric in ("any_prize", "high_hit")} for m in methods}
            generated = {}
            jobs = []
            for seed in protocol["seeds"]:
                sampling_seed = dlt.stable_seed(seed, target["issue"])
                for method in ("uniform", "history_weighted"):
                    generated[(seed, method)] = dlt.tickets(sampling_seed, method, 5, weights)
                    jobs.append((seed, method))
            evaluated = dict(zip(jobs, pool.map(exact_counts, (generated[j] for j in jobs), chunksize=10)))
            for seed in protocol["seeds"]:
                sampling_seed = dlt.stable_seed(seed, target["issue"])
                for method in cfg["methods"]:
                    record = {"issue": target["issue"], "date": target["date"], "seed": seed,
                              "method": method, "history_cutoff_issue": train[-1]["issue"],
                              "history_window_hash": window_hash, "status": "calculated"}
                    if method == "paper_shadow":
                        record.update(status=shadow["status"], tickets=[], hits=None, metrics=None,
                                      reasons=shadow.get("reasons", [shadow["status"]]))
                    else:
                        ts = relabel(templates[method], sampling_seed) if method in templates else generated[(seed, method)]
                        theory = ({"counts": theoretical[method]["counts"], "space": theoretical[method]["space"],
                                   "method": "exact_relabel_invariant_template"} if method in templates else evaluated[(seed, method)])
                        hs, metrics = score_tickets(ts, target)
                        record.update(tickets=ts, hits=hs, metrics=metrics, uniform_draw_theory=theory)
                        for h, b in hs:
                            totals[method][f"{h}+{b}"] += 1
                        for metric, value in metrics.items():
                            daily[method][metric] += value/seeds
                        for metric in daily_theory[method]:
                            daily_theory[method][metric] += theory["counts"][metric]/theory["space"]/seeds
                    stream.write(json.dumps(record, ensure_ascii=True, separators=(",", ":")) + "\n")
                    record_count += 1
            differences = {f"{m}_minus_uniform:{metric}": daily[m][metric]-daily["uniform"][metric]
                           for m in methods if m != "uniform" for metric in METRICS}
            for method in methods:
                for metric in ("any_prize", "high_hit"):
                    residual = daily[method][metric]-daily_theory[method][metric]
                    differences[f"{method}_observed_minus_uniform_draw_theory:{metric}"] = residual
                    if method != "uniform":
                        differences[f"{method}_minus_uniform:structure_adjusted_{metric}"] = residual-(daily["uniform"][metric]-daily_theory["uniform"][metric])
            per_draw.append({"issue": target["issue"], "date": target["date"], "metrics": daily,
                             "uniform_draw_theory": daily_theory,
                             "differences": differences, "independent_observation_groups": 1})
            if (idx-99) % 100 == 0:
                print(f"DLT research-v2: {idx-99}/{len(rows)-100} draw groups; exact theory included", flush=True)
    dlt.write_json(out / "per_draw.json", per_draw)
    uncertainty = paired_block_summary(per_draw, seed=dlt.stable_seed(VERSION, "bootstrap", template_seed), replicates=replicates)
    result = {"version": VERSION, "evaluated_draws": len(per_draw), "seed_replicates": seeds,
              "records": record_count, "tickets_per_available_method": len(per_draw)*seeds*5,
              "missing_method": {"paper_shadow": shadow}, "joint_hit_counts": {m: dict(v) for m, v in totals.items()},
              "means": {m: {metric: sum(r["metrics"][m][metric] for r in per_draw)/len(per_draw)
                             for metric in METRICS} for m in methods},
              "mean_hit_uniform_draw_baseline": {"front_mean": 25/35, "back_mean": 4/12},
              "uncertainty": uncertainty, "exact_mathematical_template_coverage": theoretical,
              "advantage_established": False, "independent_test": False,
              "predictive_attribution_status": "NOT_ESTABLISHED: retrospective viewed history, correlated draws and model absent. Structural expected coverage has been removed in paired residual metrics.",
              "historical_rule_scope": protocol["historical_rule_scope"], "payouts_or_roi": None}
    dlt.write_json(out / "evaluation.json", result)
    lines = ["# 全历史研究对照 v2", "", f"全部{len(per_draw)}个合格目标期，每种已可用方法每期5注×{seeds}固定种子。",
             "已查看历史的回顾性研究，不是未见测试集；种子与同期开奖的多注不增加独立开奖样本量。",
             "数学组使用开奖结果读取前冻结的固定构造，再逐期随机重标；本实验不评估每天重新搜索的优化器变动。",
             "当前中奖条件只作同口径研究指标，不是所有历史期的实际中奖和奖金结算。", "",
             "| 方法 | 平均前区命中 | 平均后区命中 | 任意奖条件覆盖率 | 指定较高命中覆盖率 |",
             "|---|---|---|---|---|"]
    for method, means in result["means"].items():
        lines.append(f"| {method} | {means['front_mean']:.6f} | {means['back_mean']:.6f} | {means['any_prize']:.6%} | {means['high_hit']:.6%} |")
    lines += [f"| paper_shadow | {shadow['status']} | 未计算 | 未计算 | 未计算 |", "",
              "完整逐组号码、命中和失败记录：outcomes.jsonl；逐期分组：per_draw.json。",
              "区间按100期为主，50/200期敏感性全部保存。数学理论值不能当预测能力；不输出自动冠军或模型晋升。",
              "每个历史票组均保存精确公平开奖覆盖，另报告实际命中减理论覆盖的残差；这不把回顾性差异升级为独立预测增量。"]
    with (out / "report.md").open("x", encoding="utf-8") as stream:
        stream.write("\n".join(lines) + "\n")
    return finalize(out, "research-v2-evaluate", metadata={"independent_draw_groups": len(per_draw)})

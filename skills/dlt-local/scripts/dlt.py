"""Isolated, standard-library DLT research CLI; no purchase or payout execution."""
from __future__ import annotations

import argparse
from collections import Counter
from datetime import date, datetime, timezone
import hashlib
import json
import math
from pathlib import Path
import platform
import random
import re
import secrets
import time
import urllib.request
from zoneinfo import ZoneInfo

VERSION = "dlt-local-v1"
ROOT = Path(__file__).resolve().parents[3]
DEFAULT_OUT = ROOT / "reports/local_dlt"
SPACE = math.comb(35, 5) * math.comb(12, 2)
OFFICIAL = "https://webapi.sporttery.cn/gateway/lottery/getHistoryPageListV1.qry"
BACKUP = "https://raw.githubusercontent.com/gudaoxuri/lottery_history/c69f68991644f9b68ff8e3613f1bcec42562c393/data/dlt.json"


def now():
    return datetime.now(timezone.utc).isoformat()


def digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode()).hexdigest()


def write_json(path, value):
    with Path(path).open("x", encoding="utf-8") as stream:
        json.dump(value, stream, ensure_ascii=False, indent=2)


def read_json(path):
    return json.loads(Path(path).read_text(encoding="utf-8"))


def run_dir(root, kind):
    path = Path(root) / (datetime.now(timezone.utc).strftime("%Y%m%d_%H%M%S_%f") + "_" + kind)
    path.mkdir(parents=True, exist_ok=False)
    return path


def validate_row(row):
    issue = row["issue"]
    if not isinstance(issue, str) or not re.fullmatch(r"\d{5}", issue) or int(issue[2:]) < 1:
        raise ValueError("INVALID_ISSUE")
    day = date.fromisoformat(row["date"])
    if day.year % 100 != int(issue[:2]) or day.year < 2007:
        raise ValueError("ISSUE_DATE_MISMATCH")
    for key, size, high in (("front", 5, 35), ("back", 2, 12)):
        nums = row[key]
        if (not isinstance(nums, list) or len(nums) != size or
                any(type(n) is not int or not 1 <= n <= high for n in nums) or len(set(nums)) != size):
            raise ValueError("INVALID_" + key.upper())
    return {"issue": issue, "date": day.isoformat(), "front": sorted(row["front"]), "back": sorted(row["back"])}


def reconcile(items, today=None):
    """A conflict quarantines ALL versions, rather than letting source order win."""
    today = today or datetime.now(ZoneInfo("Asia/Shanghai")).date()
    grouped, rejected = {}, []
    for item in items:
        try:
            row = validate_row(item)
            if date.fromisoformat(row["date"]) > today:
                raise ValueError("FUTURE_DRAW")
            grouped.setdefault(row["issue"], []).append((row, item.get("evidence", {})))
        except (ValueError, TypeError, KeyError) as exc:
            rejected.append({"row": item, "reason": str(exc)})
    rows, conflicts = [], []
    for issue, versions in grouped.items():
        if len({digest(r) for r, _ in versions}) != 1:
            conflicts.append({"issue": issue, "reason": "SOURCE_CONFLICT", "versions": versions})
        else:
            row = dict(versions[0][0])
            row["evidence"] = [e for _, e in versions]
            rows.append(row)
    rows.sort(key=lambda r: r["issue"])
    bad = set()
    for left, right in zip(rows, rows[1:]):
        if left["date"] >= right["date"]:
            bad.update((left["issue"], right["issue"]))
    for row in rows:
        if row["issue"] in bad:
            conflicts.append({"issue": row["issue"], "reason": "DATE_ORDER_CONFLICT", "versions": [row]})
    rows = [r for r in rows if r["issue"] not in bad]
    gaps = [{"after": a["issue"], "before": b["issue"]} for a, b in zip(rows, rows[1:])
            if a["issue"][:2] == b["issue"][:2] and int(b["issue"]) != int(a["issue"]) + 1]
    return rows, {"rejected": rejected, "conflicts": conflicts, "gaps": gaps,
                  "unique_draws": len(rows), "duplicate_observations": sum(len(v)-1 for v in grouped.values())}


def parse_payload(payload, source, receipt):
    if source == "official":
        if payload.get("success") is not True or not isinstance(payload.get("value", {}).get("list"), list):
            raise ValueError("OFFICIAL_RESPONSE_INVALID")
        raw = payload["value"]["list"]
    else:
        if not isinstance(payload, list):
            raise ValueError("BACKUP_RESPONSE_INVALID")
        raw = payload
    items = []
    for r in raw:
        if source == "official":
            nums = r.get("lotteryDrawResult", "").split()
            try:
                nums = [int(n) for n in nums]
            except ValueError:
                nums = []
            item = {"issue": r.get("lotteryDrawNum"), "date": r.get("lotteryDrawTime", "")[:10],
                    "front": nums[:5], "back": nums[5:]}
        else:
            item = {"issue": r.get("issueNumber"), "date": r.get("drawDate"),
                    "front": r.get("frontBalls"), "back": r.get("backBalls")}
        item["evidence"] = dict(receipt, row_hash=digest(r), source=source,
                                upstream="sporttery" if source == "official" else "500.com via GitHub")
        items.append(item)
    return items


def fetch(url, out, name):
    receipt = {"url": url, "started_at": now(), "source_published_at": None}
    try:
        # Official requests bypass environment/Clash HTTP proxy settings.
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({})) if url.startswith(OFFICIAL) else urllib.request.build_opener()
        request = urllib.request.Request(url, headers={"User-Agent": "DLT-Local-Research/1", "Accept": "application/json"})
        with opener.open(request, timeout=25) as response:
            raw = response.read(20_000_001)
            if len(raw) > 20_000_000:
                raise ValueError("RESPONSE_TOO_LARGE")
            receipt["status"] = response.status
        receipt.update(fetched_at=now(), sha256=hashlib.sha256(raw).hexdigest(), raw_file=name + ".raw")
        with (out / receipt["raw_file"]).open("xb") as f:
            f.write(raw)
        payload = json.loads(raw)
        write_json(out / (name + ".receipt.json"), receipt)
        return payload, receipt
    except Exception as exc:
        receipt.update(failed_at=now(), error=type(exc).__name__ + ": " + str(exc))
        write_json(out / (name + ".failure.json"), receipt)
        raise


def sync(out_root):
    out = run_dir(out_root, "sync")
    items, errors, page_hashes = [], [], set()
    official_complete = False
    official_total = None
    try:
        for page in range(1, 151):
            payload, receipt = fetch(OFFICIAL + f"?gameNo=85&provinceId=0&pageSize=100&isVerify=1&pageNo={page}", out, f"official_{page}")
            parsed = parse_payload(payload, "official", receipt)
            total = int(payload["value"]["total"])
            if official_total is not None and total != official_total:
                raise ValueError("OFFICIAL_TOTAL_CHANGED_DURING_SYNC")
            official_total = total
            page_hash = digest([r["issue"] for r in parsed])
            if not parsed or page_hash in page_hashes:
                raise ValueError("EMPTY_OR_REPEATED_PAGE")
            page_hashes.add(page_hash)
            items.extend(parsed)
            if page >= int(payload["value"]["pages"]):
                if len({r["issue"] for r in items}) != official_total:
                    raise ValueError("OFFICIAL_TOTAL_MISMATCH")
                official_complete = True
                break
            time.sleep(0.12)
        if not official_complete:
            raise ValueError("PAGE_LIMIT")
    except Exception as exc:
        errors.append({"source": "official", "reason": str(exc)})
    # The pinned backup is also compared on shared issues; it is not a second independent official source.
    try:
        payload, receipt = fetch(BACKUP, out, "github_backup")
        items.extend(parse_payload(payload, "github", receipt))
    except Exception as exc:
        errors.append({"source": "github", "reason": str(exc)})
    rows, quality = reconcile(items)
    quality.update(official_complete=official_complete, access_errors=errors,
                   status="usable" if rows else "NO_VALID_HISTORY")
    snapshot = {"version": VERSION, "fetched_at": now(), "rows": rows, "quality": quality,
                "history_evidence": "retrospective_download_not_historical_first_seen"}
    snapshot["data_hash"] = digest(rows)
    write_json(out / "snapshot.json", snapshot)
    return out


def load_snapshot(path):
    data = read_json(path)
    if digest(data["rows"]) != data["data_hash"]:
        raise ValueError("SNAPSHOT_HASH_MISMATCH")
    prior_issue, prior_date = "", ""
    for row in data["rows"]:
        validate_row(row)
        if row["issue"] <= prior_issue or row["date"] <= prior_date:
            raise ValueError("SNAPSHOT_ORDER_INVALID")
        prior_issue, prior_date = row["issue"], row["date"]
    return data


def stable_seed(*parts):
    return int(digest(parts), 16)


def weighted_sample(rng, weights, k):
    pool = list(range(1, len(weights) + 1))
    weights = list(weights)
    if k > len(pool) or any(type(w) is not int or w <= 0 for w in weights):
        raise ValueError("INVALID_WEIGHTS")
    result = []
    for _ in range(k):
        draw = rng.randrange(sum(weights))
        for i, w in enumerate(weights):
            if draw < w:
                result.append(pool.pop(i))
                weights.pop(i)
                break
            draw -= w
    return sorted(result)


def history_weights(history):
    if len(history) < 100:
        raise ValueError("HISTORY_LT_100")
    return [[1 + sum(n in r[key] for r in history[-100:]) for n in range(1, high + 1)]
            for key, high in (("front", 35), ("back", 12))]


def tickets(seed, mode, count, weights=None):
    if not 1 <= count <= 100:
        raise ValueError("COUNT_OUT_OF_RANGE_1_100")
    rng = random.Random(stable_seed(VERSION, seed, mode))
    seen, result = set(), []
    for _ in range(count * 1000):
        if mode == "uniform":
            front, back = sorted(rng.sample(range(1, 36), 5)), sorted(rng.sample(range(1, 13), 2))
        elif mode == "history_weighted" and weights is not None:
            front, back = weighted_sample(rng, weights[0], 5), weighted_sample(rng, weights[1], 2)
        else:
            raise ValueError("MODE_OR_WEIGHTS_INVALID")
        key = (tuple(front), tuple(back))
        if key not in seen:
            seen.add(key)
            result.append({"front": front, "back": back})
            if len(result) == count:
                return result
    raise ValueError("UNIQUE_GENERATION_LIMIT")


def generate(history, seed, count=5, cutoff=None):
    # Date-only evidence is conservatively excluded on the cutoff day itself.
    history = [r for r in history if cutoff is None or r["date"] < cutoff]
    history.sort(key=lambda r: (r["date"], r["issue"]))
    uniform = tickets(seed, "uniform", count)
    weighted = tickets(seed, "history_weighted", count, history_weights(history)) if len(history) >= 100 else []
    common = [t for t in uniform if t in weighted]
    statistics = {}
    if history:
        window = history[-100:]
        for key, high in (("front", 35), ("back", 12)):
            statistics[key] = [{"number": n, "frequency": sum(n in r[key] for r in window),
                                "missing_in_window": next((i for i, r in enumerate(reversed(window)) if n in r[key]), len(window))}
                               for n in range(1, high + 1)]
    return {"version": VERSION, "seed": seed, "count_per_method": count, "cutoff_exclusive": cutoff,
            "target_issue": None, "target_label": "下次开奖候选（期号未确认）",
            "uniform": uniform, "history_weighted": weighted, "cross_method_overlap": common,
            "weighted_status": "calculated" if weighted else "HISTORY_LT_100",
            "last_history_issue": history[-1]["issue"] if history else None,
            "last_history_date": history[-1]["date"] if history else None,
            "window_hash": digest(history[-100:]), "first_prize_probability": {"numerator": 1, "denominator": SPACE},
            "history_statistics": statistics, "statistics_window": min(100, len(history)),
            "cost_per_method_yuan": {"uniform": count * 2, "history_weighted": count * 2 if weighted else None},
            "actual_purchase": False, "advantage_claim": False}


def markdown(result):
    lines = ["# 大乐透研究候选", "", result["target_label"],
             f"历史截止：{result['last_history_issue']} / {result['last_history_date']}；种子：{result['seed']}",
             "", "公平且各期独立时，每个合法单注概率相同。历史频率只是选号偏好，不代表中奖优势。",
             "每种方式分别展示，不表示需要全部购买；不计算EV、ROI或奖金预测。", "",
             "| 方式 | 前区 | 后区 | 历史参考说明 | 单注理论一等奖概率 |",
             "|---|---|---|---|---|"]
    for mode, label in (("uniform", "均匀随机"), ("history_weighted", "历史加权")):
        for t in result[mode]:
            note = "不使用历史权重" if mode == "uniform" else "最近100期频数+1，无放回抽样"
            if t in result["cross_method_overlap"]:
                note += "；两组重合"
            lines.append(f"| {label} | {' '.join(f'{n:02}' for n in t['front'])} | {' '.join(f'{n:02}' for n in t['back'])} | {note} | 1/21,425,712 |")
    lines += ["", f"均匀随机组：{result['cost_per_method_yuan']['uniform']}元基本投注情景；"
              + (f"历史加权组：{result['cost_per_method_yuan']['history_weighted']}元。" if result['history_weighted'] else "历史加权未计算：不足100期。")
              + "两组不是实际购票记录。", ""]
    for key, label in (("front", "前区"), ("back", "后区")):
        stats = result["history_statistics"].get(key, [])
        if stats:
            hot = sorted(stats, key=lambda s: (-s["frequency"], s["number"]))[:3]
            cold = sorted(stats, key=lambda s: (s["frequency"], s["number"]))[:3]
            fmt = lambda xs: "、".join(f"{s['number']:02}（{s['frequency']}次）" for s in xs)
            lines += [f"最近{result['statistics_window']}期{label}频数：较多 {fmt(hot)}；较少 {fmt(cold)}。仅描述历史。"]
    quality = result.get("evidence_status", {})
    if quality:
        lines += ["", f"数据质量：隔离冲突{len(quality.get('conflicts', []))}项；"
                  f"无效记录{len(quality.get('rejected', []))}项；缺期区间{len(quality.get('gaps', []))}处；"
                  f"访问失败{len(quality.get('access_errors', []))}项。",
                  "来源：官方直连完整历史＋固定版本GitHub备用核对。" if quality.get("official_complete") else
                  "官方完整获取未确认；使用已标注来源的有限快照，不冒充当前官方完整历史。"]
    return "\n".join(lines)


def freeze_generate(snapshot_path, out_root, seed, count):
    data = load_snapshot(snapshot_path) if snapshot_path else {"rows": [], "quality": {"status": "NO_HISTORY"}}
    out = run_dir(out_root, "generate")
    cutoff = datetime.now(ZoneInfo("Asia/Shanghai")).date().isoformat()
    inputs = {"history": data["rows"], "seed": seed, "count": count, "cutoff": cutoff}
    result = generate(**inputs)
    result["evidence_status"] = data["quality"]
    write_json(out / "inputs.json", inputs)
    write_json(out / "result.json", result)
    source = Path(__file__).read_bytes()
    with (out / "dlt_version.py").open("xb") as f:
        f.write(source)
    write_json(out / "manifest.json", {"version": VERSION, "created_at": now(), "python": platform.python_version(),
               "input_hash": digest(inputs), "result_hash": digest(result), "code_hash": hashlib.sha256(source).hexdigest(),
               "prospective_target_confirmed": False, "target_issue": None})
    with (out / "report.md").open("x", encoding="utf-8") as f:
        f.write(markdown(result))
        f.write("\n证据质量（含冲突、缺期与访问失败）：见 result.json 的 evidence_status。\n")
    return out


def replay(path):
    path = Path(path)
    manifest, inputs, saved = (read_json(path / n) for n in ("manifest.json", "inputs.json", "result.json"))
    if manifest["code_hash"] != hashlib.sha256(Path(__file__).read_bytes()).hexdigest():
        raise ValueError("CODE_VERSION_MISMATCH: inspect and use frozen dlt_version.py explicitly")
    if manifest["python"] != platform.python_version():
        raise ValueError("PYTHON_VERSION_MISMATCH")
    if digest(inputs) != manifest["input_hash"] or digest(saved) != manifest["result_hash"]:
        raise ValueError("FREEZE_HASH_MISMATCH")
    fresh = generate(**inputs)
    fresh["evidence_status"] = saved["evidence_status"]
    if fresh != saved:
        raise ValueError("REPLAY_MISMATCH")
    return {"replayed": True, "network_used": False, "version": VERSION}


def hits(ticket, draw):
    return len(set(ticket["front"]) & set(draw["front"])), len(set(ticket["back"]) & set(draw["back"]))


def evaluate(snapshot_path, out_root):
    data = load_snapshot(snapshot_path)
    rows = data["rows"]
    if len(rows) <= 100:
        raise ValueError("NO_EVALUATION_TARGETS")
    out = run_dir(out_root, "evaluate")
    protocol = {"version": VERSION, "seeds": list(range(100)), "window": 100, "count": 5,
                "data_hash": data["data_hash"], "registered_at": now(), "mode": "retrospective_research",
                "metrics": ["front_hits", "back_hits", "joint_hit_counts"], "roi": None,
                "inference_unit": "draw_not_ticket_or_seed", "automatic_promotion": False,
                "code_hash": hashlib.sha256(Path(__file__).read_bytes()).hexdigest(), "python": platform.python_version()}
    write_json(out / "protocol.json", protocol)
    write_json(out / "snapshot.json", data)
    with (out / "dlt_version.py").open("xb") as f:
        f.write(Path(__file__).read_bytes())
    totals = {m: Counter() for m in ("uniform", "history_weighted")}
    paired = []
    # Persist every seed/method/ticket outcome, not only winners or aggregate means.
    with (out / "outcomes.jsonl").open("x", encoding="utf-8") as stream:
        for idx in range(100, len(rows)):
            target, train = rows[idx], rows[idx-100:idx]
            if any(r["date"] >= target["date"] or r["issue"] >= target["issue"] for r in train):
                raise ValueError("FUTURE_LEAK")
            weights = history_weights(train)
            daily = {m: [0, 0] for m in totals}
            for seed in protocol["seeds"]:
                for mode in totals:
                    ts = tickets(stable_seed(seed, target["issue"]), mode, 5, weights)
                    hs = [hits(t, target) for t in ts]
                    for front, back in hs:
                        totals[mode][f"{front}+{back}"] += 1
                        daily[mode][0] += front
                        daily[mode][1] += back
                    stream.write(json.dumps({"issue": target["issue"], "seed": seed, "mode": mode,
                                             "tickets": ts, "hits": hs}, separators=(",", ":")) + "\n")
            paired.append({"issue": target["issue"], "date": target["date"],
                           "mean_hits": {m: [x/500 for x in h] for m, h in daily.items()},
                           "weighted_minus_uniform": [(daily["history_weighted"][i]-daily["uniform"][i])/500 for i in (0, 1)]})
    n = len(paired)
    result = {"evaluated_draws": n, "seed_replicates": 100, "tickets_per_method": n*500,
              "joint_hit_counts": {m: dict(c) for m, c in totals.items()}, "per_draw": paired,
              "mean_hits": {m: [sum(r["mean_hits"][m][i] for r in paired)/n for i in (0, 1)] for m in totals},
              "mean_paired_difference": [sum(r["weighted_minus_uniform"][i] for r in paired)/n for i in (0, 1)],
              "advantage_established": False,
              "limitations": ["retrospective downloaded history", "overlapping training windows",
                              "seed replicates are not independent draws", "no significance or payout claim"]}
    write_json(out / "evaluation.json", result)
    with (out / "report.md").open("x", encoding="utf-8") as f:
        f.write("# 大乐透历史对照\n\n回顾性研究；未证明历史加权有预测优势。\n\n")
        f.write(f"开奖期数：{n}；每期每种方法5注×100固定种子。种子不增加独立开奖样本量。\n\n")
        f.write("| 方法 | 平均前区命中 | 平均后区命中 |\n|---|---|---|\n")
        for mode, values in result["mean_hits"].items():
            f.write(f"| {mode} | {values[0]:.6f} | {values[1]:.6f} |\n")
        f.write("\n完整逐注结果见 outcomes.jsonl；逐期配对差异见 evaluation.json。无奖金、EV或ROI结论。\n")
    return out


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)
    for name in ("sync", "generate", "evaluate"):
        p = sub.add_parser(name)
        p.add_argument("--out-dir", default=str(DEFAULT_OUT))
        if name != "sync":
            p.add_argument("--snapshot", required=name == "evaluate")
        if name == "generate":
            p.add_argument("--seed", type=int)
            p.add_argument("--count", type=int, default=5)
            p.add_argument("--methods", default="all", help="all or comma-separated method IDs")
            p.add_argument("--target", help="Assistant-verified target receipt JSON; never inferred from last issue")
            p.add_argument("--target-evidence", help="Raw official target material to bind to its receipt")
            p.add_argument("--legacy", action="store_true", help="Keep v1 two-method calculation; do not use new math")
        if name == "evaluate":
            p.add_argument("--profile", choices=("legacy", "research-v2"), default="legacy")
            p.add_argument("--seeds", type=int, default=100)
            p.add_argument("--replicates", type=int, default=999)
            p.add_argument("--workers", type=int, default=4)
    audit_parser = sub.add_parser("audit")
    audit_parser.add_argument("--snapshot", required=True)
    audit_parser.add_argument("--seed", type=int, default=0)
    audit_parser.add_argument("--replicates", type=int, default=999)
    audit_parser.add_argument("--out-dir", default=str(DEFAULT_OUT))
    coverage_parser = sub.add_parser("coverage")
    coverage_parser.add_argument("--run", required=True)
    coverage_parser.add_argument("--out-dir", default=str(DEFAULT_OUT))
    research_parser = sub.add_parser("research")
    research_parser.add_argument("--paper", required=True)
    research_parser.add_argument("--out-dir", default=str(DEFAULT_OUT))
    score_parser = sub.add_parser("score", help="Append research hit scores, never real-money settlement")
    score_parser.add_argument("--run", required=True)
    score_parser.add_argument("--draw", required=True)
    score_parser.add_argument("--events-dir", required=True)
    score_parser.add_argument("--observed-at", required=True)
    score_parser.add_argument("--revision-of")
    score_parser.add_argument("--reason")
    score_parser.add_argument("--unbound-reason")
    sub.add_parser("replay").add_argument("run")
    args = parser.parse_args()
    if args.command == "sync":
        print(sync(args.out_dir))
    elif args.command == "generate":
        seed = args.seed if args.seed is not None else secrets.randbits(128)
        if args.legacy:
            print(freeze_generate(args.snapshot, args.out_dir, seed, args.count))
        else:
            from dlt_runtime import generate_run
            print(generate_run(args.snapshot, args.out_dir, seed, args.count, args.methods, args.target, args.target_evidence))
    elif args.command == "evaluate":
        if args.profile == "legacy":
            print(evaluate(args.snapshot, args.out_dir))
        else:
            from dlt_evaluation import evaluate_research
            print(evaluate_research(args.snapshot, args.out_dir, seeds=args.seeds, replicates=args.replicates, workers=args.workers))
    elif args.command == "audit":
        from dlt_runtime import audit_run
        print(audit_run(args.snapshot, args.out_dir, args.seed, args.replicates))
    elif args.command == "coverage":
        from dlt_runtime import coverage_run
        print(coverage_run(args.run, args.out_dir))
    elif args.command == "research":
        from dlt_runtime import research_run
        print(research_run(args.paper, args.out_dir))
    elif args.command == "score":
        from dlt_runtime import score_run_artifact
        print(json.dumps(score_run_artifact(args.run, args.draw, args.events_dir, args.observed_at,
                                            args.revision_of, args.reason, args.unbound_reason), ensure_ascii=False))
    else:
        manifest = read_json(Path(args.run) / "manifest.json")
        if manifest.get("version") == VERSION:
            result = replay(args.run)
        else:
            from dlt_runtime import replay_run
            result = replay_run(args.run)
        print(json.dumps(result, ensure_ascii=False))


if __name__ == "__main__":
    main()

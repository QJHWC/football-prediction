"""Independent enumerated-draw oracle and streaming research reconciliation."""
from collections import Counter
from itertools import combinations
import argparse
import ast
import hashlib
import json
from pathlib import Path

import dlt
from dlt_runtime import validate_manifest


def enumerate_oracle(tickets):
    """Actual combinations, not the production membership-cell DP."""
    fronts = [sum(1 << (n-1) for n in t["front"]) for t in tickets]
    backs = [sum(1 << (n-1) for n in t["back"]) for t in tickets]
    fv, bv = Counter(), Counter()
    for draw in combinations(range(35), 5):
        mask = sum(1 << n for n in draw)
        fv[tuple((mask & ticket).bit_count() for ticket in fronts)] += 1
    for draw in combinations(range(12), 2):
        mask = sum(1 << n for n in draw)
        bv[tuple((mask & ticket).bit_count() for ticket in backs)] += 1
    any_prize = high = jackpot = zero = 0
    for hs, fc in fv.items():
        for bs, bc in bv.items():
            pairs = list(zip(hs, bs))
            win = any(h >= 3 or b == 2 or (h >= 2 and b >= 1) for h, b in pairs)
            weight = fc*bc
            any_prize += weight*win
            zero += weight*(not win)
            high += weight*any(h >= 3 and b >= 1 for h, b in pairs)
            jackpot += weight*any(h == 5 and b == 2 for h, b in pairs)
    return {"any_prize": any_prize, "high_hit": high, "zero_prize": zero, "jackpot": jackpot}


def verify_generate(run):
    run = Path(run)
    manifest = validate_manifest(run)
    result = dlt.read_json(run / "result.json")
    checked = {}
    for name, method in result["methods"].items():
        if method["coverage"] is None:
            checked[name] = {"status": method["status"], "reason": "NO_EXACT_RESULT_TO_COMPARE"}
            continue
        actual = enumerate_oracle(method["tickets"])
        if actual != method["coverage"]["counts"]:
            raise ValueError("INDEPENDENT_ORACLE_MISMATCH: " + name)
        checked[name] = {"status": "exact_oracle_equal", "counts": actual}
    return {"verified": True, "kind": "independent_combinations_oracle", "methods": checked,
            "source_version": manifest["version"], "outcome_space": 21425712, "network_used": False}


def verify_evaluation(run):
    from dlt_evaluation import history_before, relabel, score_tickets
    run = Path(run)
    manifest = validate_manifest(run)
    protocol, saved = dlt.read_json(run / "protocol.json"), dlt.read_json(run / "evaluation.json")
    snapshot = dlt.load_snapshot(run / "snapshot.json")
    current = Path(__file__).resolve().parent
    identical = {}
    for filename in ("dlt.py", "dlt_coverage.py", "dlt_statistics.py", "dlt_research.py"):
        identical[filename] = hashlib.sha256((current / filename).read_bytes()).hexdigest() == manifest["source_hashes"]["scripts/" + filename]
    if not all(identical.values()):
        raise ValueError("RECONCILIATION_NUMERICAL_CODE_CHANGED")
    def numerical_ast(path):
        return {node.name: ast.dump(node, include_attributes=False) for node in ast.parse(path.read_text()).body
                if isinstance(node, ast.FunctionDef) and node.name in ("history_before", "relabel", "score_tickets", "exact_counts")}
    if numerical_ast(current / "dlt_evaluation.py") != numerical_ast(run / "code/scripts/dlt_evaluation.py"):
        raise ValueError("RECONCILIATION_EVALUATION_NUMERICS_CHANGED")
    templates = dlt.read_json(run / "templates.json")["tickets"]
    daily_saved = {row["issue"]: row for row in dlt.read_json(run / "per_draw.json")}
    targets = {row["issue"]: row for row in snapshot["rows"][100:]}
    all_rows = {row["issue"]: row for row in snapshot["rows"]}
    totals = {name: Counter() for name in saved["joint_hit_counts"]}
    last_issue, seen, records, score_count = None, set(), 0, 0
    mean_sums = {name: Counter() for name in totals}
    daily_metrics, weights, window_hash = None, None, None
    oracle_samples = {}
    chosen = {snapshot["rows"][100]["issue"], snapshot["rows"][len(snapshot["rows"])//2]["issue"], snapshot["rows"][-1]["issue"]}
    with (run / "outcomes.jsonl").open() as stream:
        for line in stream:
            item = json.loads(line)
            issue, method, seed = item["issue"], item["method"], item["seed"]
            if issue not in targets or seed not in protocol["seeds"] or method not in protocol["methods"]:
                raise ValueError("INVALID_EVALUATION_IDENTITY")
            if last_issue is not None and issue != last_issue:
                if issue <= last_issue or len(seen) != len(protocol["methods"])*len(protocol["seeds"]):
                    raise ValueError("INCOMPLETE_OR_NON_FORWARD_DRAW")
                seen = set()
            if issue != last_issue:
                if daily_metrics is not None:
                    for name, metrics in daily_metrics.items():
                        for key, value in metrics.items():
                            if abs(value - daily_saved[last_issue]["metrics"][name][key]) > 1e-10:
                                raise ValueError("PER_DRAW_METRIC_MISMATCH")
                history = history_before(snapshot["rows"], targets[issue])
                weights = dlt.history_weights(history)
                window_hash = dlt.digest(history)
                daily_metrics = {name: Counter() for name in totals}
            last_issue = issue
            identity = (method, seed)
            if identity in seen:
                raise ValueError("DUPLICATE_SEED_METHOD")
            seen.add(identity)
            if item["history_cutoff_issue"] >= issue or all_rows[item["history_cutoff_issue"]]["date"] >= item["date"]:
                raise ValueError("HISTORY_TIME_LEAK")
            if item["history_window_hash"] != window_hash:
                raise ValueError("HISTORY_WINDOW_MISMATCH")
            records += 1
            if item["status"] != "calculated":
                if item["tickets"] or item["metrics"] is not None:
                    raise ValueError("FAILED_METHOD_HAS_NUMBERS")
                continue
            ts = item["tickets"]
            sampling_seed = dlt.stable_seed(seed, issue)
            regenerated = relabel(templates[method], sampling_seed) if method in templates else dlt.tickets(sampling_seed, method, 5, weights)
            if regenerated != ts:
                raise ValueError("CURRENT_CODE_TICKET_REPLAY_MISMATCH")
            if len(ts) != 5 or len({dlt.digest(t) for t in ts}) != 5:
                raise ValueError("WRONG_OR_DUPLICATE_TICKET_COUNT")
            hs = []
            for t in ts:
                dlt.validate_row(dict(t, issue=issue, date=item["date"]))
                h, b = dlt.hits(t, targets[issue])
                hs.append([h, b])
                totals[method][f"{h}+{b}"] += 1
                score_count += 1
            if hs != item["hits"]:
                raise ValueError("HIT_RECONCILIATION_FAILED")
            _, metrics = score_tickets(ts, targets[issue])
            if metrics != item["metrics"]:
                raise ValueError("RECORD_METRIC_MISMATCH")
            for key, value in metrics.items():
                daily_metrics[method][key] += value / len(protocol["seeds"])
                mean_sums[method][key] += value
            cnt = item["uniform_draw_theory"]["counts"]
            if cnt["any_prize"] + cnt["zero_prize"] != 21425712 or cnt["jackpot"] != 5:
                raise ValueError("THEORY_CONSERVATION_FAILED")
            if issue in chosen and seed == 0:
                oracle = enumerate_oracle(ts)
                if oracle != cnt:
                    raise ValueError("HISTORICAL_INDEPENDENT_ORACLE_MISMATCH")
                oracle_samples[f"{issue}:{method}:{seed}"] = oracle
    expected = len(targets)*len(protocol["seeds"])*len(protocol["methods"])
    if records != expected or records != saved["records"]:
        raise ValueError("RECORD_COUNT_MISMATCH")
    if len(seen) != len(protocol["methods"])*len(protocol["seeds"]):
        raise ValueError("LAST_DRAW_INCOMPLETE")
    for name, metrics in daily_metrics.items():
        for key, value in metrics.items():
            if abs(value - daily_saved[last_issue]["metrics"][name][key]) > 1e-10:
                raise ValueError("LAST_DRAW_METRIC_MISMATCH")
    for name, metrics in mean_sums.items():
        for key, value in metrics.items():
            if abs(value/(len(targets)*len(protocol["seeds"])) - saved["means"][name][key]) > 1e-10:
                raise ValueError("SUMMARY_METRIC_MISMATCH")
    if {m: dict(c) for m, c in totals.items()} != saved["joint_hit_counts"]:
        raise ValueError("TOTAL_HITS_MISMATCH")
    return {"verified": True, "records_reconciled": records, "tickets_reconciled": score_count,
            "all_available_tickets_regenerated": True, "numerical_source_hashes_unchanged": identical,
            "evaluation_numerical_function_asts_unchanged": True, "all_hit_metrics_reconciled": True,
            "draw_groups": len(targets), "oracle_sample_results": oracle_samples, "network_used": False,
            "limitation": "Every saved ticket/hit reconciled; independent exact oracle at fixed beginning/middle/end seed zero, not every theoretical calculation duplicated"}


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("kind", choices=("generate", "evaluation"))
    parser.add_argument("run")
    parser.add_argument("--output")
    args = parser.parse_args()
    result = verify_generate(args.run) if args.kind == "generate" else verify_evaluation(args.run)
    result["verifier_sha256"] = hashlib.sha256(Path(__file__).read_bytes()).hexdigest()
    if args.output:
        dlt.write_json(args.output, result)
    print(json.dumps(result, ensure_ascii=False, indent=2))

"""Independently reconcile every saved evaluation ticket and raw source hash."""
import argparse
from collections import Counter
import hashlib
import json
from pathlib import Path

from dlt import digest, hits, load_snapshot, read_json, tickets, history_weights, stable_seed


def verify(evaluation, sync_dir):
    evaluation, sync_dir = Path(evaluation), Path(sync_dir)
    protocol = read_json(evaluation / "protocol.json")
    snapshot = load_snapshot(evaluation / "snapshot.json")
    assert protocol["data_hash"] == snapshot["data_hash"]
    rows = snapshot["rows"]
    targets = {r["issue"]: r for r in rows[100:]}
    report = read_json(evaluation / "evaluation.json")
    totals = {m: Counter() for m in ("uniform", "history_weighted")}
    by_day, seen = {}, set()
    line_count = 0
    for receipt_file in sync_dir.glob("*.receipt.json"):
        receipt = read_json(receipt_file)
        assert hashlib.sha256((sync_dir / receipt["raw_file"]).read_bytes()).hexdigest() == receipt["sha256"]
    with (evaluation / "outcomes.jsonl").open() as stream:
        for line in stream:
            record = json.loads(line)
            issue, seed, mode = record["issue"], record["seed"], record["mode"]
            key = (issue, seed, mode)
            assert key not in seen and seed in protocol["seeds"] and mode in totals
            seen.add(key)
            ts = record["tickets"]
            assert len(ts) == 5 and len({digest(t) for t in ts}) == 5
            hs = [list(hits(t, targets[issue])) for t in ts]
            assert hs == record["hits"]
            sums = by_day.setdefault((issue, mode), [0, 0])
            for front, back in hs:
                totals[mode][f"{front}+{back}"] += 1
                sums[0] += front
                sums[1] += back
            line_count += 1
    assert line_count == len(targets) * 100 * 2
    for mode in totals:
        assert dict(totals[mode]) == report["joint_hit_counts"][mode]
        for i in (0, 1):
            mean = sum(by_day[(issue, mode)][i] for issue in targets) / (len(targets)*500)
            assert abs(mean-report["mean_hits"][mode][i]) < 1e-12
    for r in report["per_draw"]:
        for mode in totals:
            assert [x/500 for x in by_day[(r["issue"], mode)]] == r["mean_hits"][mode]
    # Regenerate fixed seeds at beginning/middle/end; aggregate reconciliation covers every record.
    regenerated = 0
    for idx in (100, len(rows)//2, len(rows)-1):
        train, target = rows[idx-100:idx], rows[idx]
        assert all(r["date"] < target["date"] and r["issue"] < target["issue"] for r in train)
        for mode in totals:
            # Verify deterministic replay against the persisted stream for seed zero.
            expected = tickets(stable_seed(0, target["issue"]), mode, 5, history_weights(train))
            with (evaluation / "outcomes.jsonl").open() as stream:
                for line in stream:
                    r = json.loads(line)
                    if (r["issue"], r["seed"], r["mode"]) == (target["issue"], 0, mode):
                        assert r["tickets"] == expected
                        regenerated += 1
                        break
    assert regenerated == 6
    return {"verified": True, "draws": len(targets), "outcome_records": line_count,
            "tickets_reconciled": line_count*5, "regenerated_seed_method_samples": regenerated,
            "raw_receipts_checked": len(list(sync_dir.glob('*.receipt.json'))), "network_used": False}


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("evaluation")
    parser.add_argument("sync_dir")
    args = parser.parse_args()
    print(json.dumps(verify(args.evaluation, args.sync_dir), indent=2))

"""Versioned DLT research orchestration; legacy sampling remains in dlt.py."""
from __future__ import annotations

from datetime import datetime, timezone
import hashlib
import json
from pathlib import Path
import platform
from zoneinfo import ZoneInfo

import dlt

VERSION = "dlt-local-v2.0"
SKILL_ROOT = Path(__file__).resolve().parents[1]
METHODS = ("uniform", "history_weighted", "any_prize_coverage", "high_hit_proven", "paper_shadow")
LABELS = {"uniform": "均匀随机", "history_weighted": "历史加权", "any_prize_coverage": "任意奖覆盖搜索",
          "high_hit_proven": "指定较高命中构造", "paper_shadow": "论文模型影子"}
SOURCE_FILES = ("dlt.py", "dlt_runtime.py", "dlt_coverage.py", "dlt_statistics.py",
                "dlt_research.py", "dlt_prospective.py", "dlt_evaluation.py")
REFERENCE_FILES = ("policy_v2.json", "rules_v2.json", "papers_v2.json")


def policy():
    return dlt.read_json(SKILL_ROOT / "references/policy_v2.json")


def _sha(path):
    h = hashlib.sha256()
    with Path(path).open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def _write_bytes(path, data):
    with Path(path).open("xb") as stream:
        stream.write(data)


def source_paths():
    return ["scripts/" + name for name in SOURCE_FILES] + ["references/" + name for name in REFERENCE_FILES]


def freeze_sources(out):
    hashes = {}
    for relative in source_paths():
        source = SKILL_ROOT / relative
        dest = Path(out) / "code" / relative
        dest.parent.mkdir(parents=True, exist_ok=True)
        raw = source.read_bytes()
        _write_bytes(dest, raw)
        hashes[relative] = hashlib.sha256(raw).hexdigest()
    return hashes


def finalize(out, kind, *, metadata=None):
    """Close a new artifact with code/config and file hashes, never rewrite it."""
    out = Path(out)
    if (out / "code").exists():
        source_hashes = {name: _sha(out / "code" / name) for name in source_paths()}
        if any(_sha(SKILL_ROOT / name) != expected for name, expected in source_hashes.items()):
            raise ValueError("SOURCE_CHANGED_DURING_RUN: preserve partial artifact; do not certify it")
    else:
        source_hashes = freeze_sources(out)
    files = {str(p.relative_to(out)): _sha(p) for p in sorted(out.rglob("*")) if p.is_file()}
    manifest = {"version": VERSION, "kind": kind, "created_at": dlt.now(),
                "python": platform.python_version(), "implementation": platform.python_implementation(),
                "source_hashes": source_hashes, "files": files,
                "core_dependencies": "Python standard library", "metadata": metadata or {},
                "actual_purchase": False, "automatic_promotion": False}
    dlt.write_json(out / "manifest.json", manifest)
    return out


def validate_manifest(run, *, current_code=False):
    run = Path(run).resolve()
    manifest = dlt.read_json(run / "manifest.json")
    if manifest.get("version") != VERSION:
        raise ValueError("VERSION_MISMATCH: explicitly review and run the saved version")
    for name, expected in manifest["files"].items():
        path = (run / name).resolve()
        if not path.is_relative_to(run) or not path.is_file() or _sha(path) != expected:
            raise ValueError("ARTIFACT_HASH_MISMATCH: " + name)
    if current_code:
        if (manifest["python"] != platform.python_version() or
                manifest["implementation"] != platform.python_implementation()):
            raise ValueError("PYTHON_VERSION_MISMATCH")
        if set(manifest["source_hashes"]) != set(source_paths()):
            raise ValueError("SOURCE_SET_MISMATCH")
        for name, expected in manifest["source_hashes"].items():
            if _sha(SKILL_ROOT / name) != expected:
                raise ValueError("CODE_VERSION_MISMATCH: review frozen code; it is never auto-executed")
    return manifest


def _selected(methods):
    selected = METHODS if methods == "all" else tuple(methods.split(",") if isinstance(methods, str) else methods)
    if not selected or len(set(selected)) != len(selected) or any(m not in METHODS for m in selected):
        raise ValueError("UNKNOWN_OR_DUPLICATE_METHOD")
    return selected


def _coverage(tickets):
    if len(tickets) > 5:
        return None, "EXACT_COUNT_UNSUPPORTED_1_5"
    from dlt_coverage import evaluate_portfolio
    return evaluate_portfolio(tickets), None


def build_result(inputs, *, evidence_bytes=None):
    from dlt_coverage import optimize_any_prize, proven_high_hit
    from dlt_prospective import validate_target
    from dlt_research import shadow_status

    cfg = inputs["policy"]
    selected = _selected(inputs["methods"])
    if cfg != policy():
        raise ValueError("POLICY_VERSION_MISMATCH")
    snapshot = inputs["snapshot"] or {"rows": [], "data_hash": dlt.digest([]), "quality": {"status": "NO_HISTORY"}}
    rows = snapshot.get("rows", [])
    if snapshot.get("data_hash") != dlt.digest(rows):
        raise ValueError("SNAPSHOT_HASH_MISMATCH")
    for row in rows:
        dlt.validate_row(row)
    generated_time = datetime.fromisoformat(inputs["generated_at"])
    if generated_time.tzinfo is None:
        raise ValueError("GENERATED_AT_TIMEZONE_MISSING")
    cutoff = min(inputs["cutoff"], generated_time.astimezone(ZoneInfo("Asia/Shanghai")).date().isoformat())
    if inputs.get("target") and isinstance(inputs["target"].get("date"), str):
        cutoff = min(cutoff, inputs["target"]["date"])
    base = dlt.generate(rows, inputs["seed"], inputs["count"], cutoff=cutoff)
    target_validation = validate_target(inputs.get("target"), inputs["generated_at"], snapshot=inputs["snapshot"],
                                        evidence_bytes=evidence_bytes)
    methods = {}
    for name in selected:
        row = {"label": LABELS[name], "status": "calculated", "tickets": [], "coverage": None,
               "cost_yuan": None, "reasons": [], "prediction_advantage_established": False,
               "automatic_purchase_eligible": False}
        if name in ("uniform", "history_weighted"):
            row["tickets"] = base[name]
            if not row["tickets"]:
                row.update(status=base["weighted_status"], reasons=[base["weighted_status"]])
            row["evidence"] = "Uniform sampling" if name == "uniform" else "Past 100 draws frequency+1 preference, not probability"
        elif name == "paper_shadow":
            state = shadow_status()
            row.update(status=state["status"], reasons=state.get("reasons", [state["status"]]), paper=state)
        elif inputs["count"] > 5:
            row.update(status="EXACT_COUNT_UNSUPPORTED_1_5", reasons=["EXACT_COUNT_UNSUPPORTED_1_5"])
        elif name == "high_hit_proven":
            value = proven_high_hit(inputs["seed"], count=inputs["count"])
            row["tickets"] = value["tickets"] if isinstance(value, dict) else value
            row["proof_scope"] = "Only h>=3 AND b>=1 reaches the union upper bound; not any-prize or return optimality"
        else:
            value = optimize_any_prize(inputs["seed"], base["uniform"], count=inputs["count"],
                                       budget=cfg["search"]["total_evaluation_budget"], starts=cfg["search"]["starts"])
            row["tickets"] = value["tickets"]
            row["search"] = {k: v for k, v in value.items() if k not in ("tickets", "coverage")}
            row["proof_scope"] = "Best found under frozen budget; global optimality NOT proved"
        if row["tickets"]:
            row["cost_yuan"] = 2 * len(row["tickets"])
            row["coverage"], reason = _coverage(row["tickets"])
            if reason:
                row["reasons"].append(reason)
            row["coverage_status"] = reason or "exact"
        methods[name] = row
    overlap = []
    names = list(methods)
    for i, left in enumerate(names):
        for right in names[i+1:]:
            common = [t for t in methods[left]["tickets"] if t in methods[right]["tickets"]]
            if common:
                overlap.append({"methods": [left, right], "tickets": common})
    return {"version": VERSION, "protocol_version": cfg["version"], "run_id": inputs["run_id"],
            "generated_at": inputs["generated_at"], "target": inputs.get("target"),
            "target_validation": target_validation, "target_label": (
                "目标期 " + inputs["target"]["issue"] if inputs.get("target") else "下次开奖候选（期号未确认）"),
            "seed": inputs["seed"], "count_per_method": inputs["count"], "methods": methods,
            "input_evidence": {"snapshot": {k: v for k, v in snapshot.items() if k != "rows"} if inputs["snapshot"] is not None else None,
                               "window_hash": base["window_hash"], "last_history_issue": base["last_history_issue"],
                               "last_history_date": base["last_history_date"]},
            "cross_method_overlap": overlap, "history_statistics": base["history_statistics"],
            "actual_purchase": False, "prediction_advantage_established": False,
            "probability_scope": "Uniform independent draws; all methods use the SAME entire outcome space",
            "first_prize_per_distinct_ticket": {"numerator": 1, "denominator": dlt.SPACE},
            "no_payout_ev_or_roi": True}


def markdown(result):
    def pct(cov, key):
        return "未计算" if cov is None else f"{100*cov['probabilities'][key]:.6f}%"
    lines = ["# 大乐透多方案研究对照", "", result["target_label"],
             f"生成UTC：{result['generated_at']}；种子：{result['seed']}。",
             "每组分别比较，不是全部购买建议；没有奖金EV、ROI、回本或预测优势结论。",
             "表中概率为同一次公平开奖的精确联合覆盖；指定较高命中=h>=3且b>=1，不是官方奖级。", "",
             "| 方法 | 号码／情景成本 | 任意奖覆盖 | 指定较高命中覆盖 | 一等奖概率 | 证据状态与取舍 |",
             "|---|---|---|---|---|---|"]
    for name, row in result["methods"].items():
        ts = row["tickets"]
        numbers = "<br>".join(" ".join(f"{n:02}" for n in t["front"]) + " + " + " ".join(f"{n:02}" for n in t["back"]) for t in ts)
        if ts:
            numbers += f"<br>{len(ts)}注／{row['cost_yuan']}元情景"
        note = {"uniform": "均匀无放回基线；不使用历史", "history_weighted": "最近100期频数+1；只是偏好",
                "any_prize_coverage": "固定预算内最好候选；未证明全局最优",
                "high_hit_proven": "仅指定较高命中目标达到理论上界；并非所有指标最优",
                "paper_shadow": "缺完整论文方法；未训练，未生成"}[name]
        if row["reasons"]:
            note += "；" + (row["status"] if name == "paper_shadow" else ", ".join(row["reasons"]))
        cov = row["coverage"]
        jackpot = f"{len(ts)}/21,425,712" if ts else "未计算"
        lines.append(f"| {row['label']} | {numbers or '未生成'} | {pct(cov, 'any_prize')} | {pct(cov, 'high_hit')} | {jackpot} | {note} |")
    lines += ["", "## 核算及证据", "",
              "- 覆盖是前后区在同一注上同时判定；各个‘至少’指标有重叠，不能相加。",
              "- 精确整数计数、最佳奖级和中奖注数分布保存在 result.json；任意奖搜索不是全局最优证明。",
              f"- 前瞻资格：{result['target_validation']['status']}；未认证目标的候选不冒充开奖前严格测试。",
              f"- 历史截止：{result['input_evidence']['last_history_issue']} / {result['input_evidence']['last_history_date']}；历史已被查看，只用于回顾性研究。",
              "- 论文缺完整方法时保留空值；统计异常不等于可预测，覆盖改善不等于预测准确率提高。"]
    if result["cross_method_overlap"]:
        lines += ["", "组间存在重复整注（见JSON）；未为强行制造差异重抽。"]
    return "\n".join(lines) + "\n"


def generate_run(snapshot_path, out_root, seed, count=5, methods="all", target_path=None, target_evidence_path=None):
    data = dlt.load_snapshot(snapshot_path) if snapshot_path else None
    out = dlt.run_dir(out_root, "generate_v2")
    freeze_sources(out)
    inputs = {"snapshot": data, "seed": seed, "count": count, "methods": list(_selected(methods)),
              "cutoff": datetime.now(ZoneInfo("Asia/Shanghai")).date().isoformat(), "policy": policy(),
              "target": dlt.read_json(target_path) if target_path else None, "run_id": out.name,
              "generated_at": dlt.now()}
    raw = Path(target_evidence_path).read_bytes() if target_evidence_path else None
    result = build_result(inputs, evidence_bytes=raw)
    # Completion, not start time, determines whether this is a pre-draw freeze.
    from dlt_prospective import validate_target
    inputs["generated_at"] = dlt.now()
    result["generated_at"] = inputs["generated_at"]
    result["target_validation"] = validate_target(inputs["target"], inputs["generated_at"], snapshot=data, evidence_bytes=raw)
    result["target"] = inputs["target"]
    dlt.write_json(out / "inputs.json", inputs)
    dlt.write_json(out / "result.json", result)
    _write_bytes(out / "report.md", markdown(result).encode("utf-8"))
    if raw is not None:
        _write_bytes(out / "target_evidence.bin", raw)
    return finalize(out, "generate", metadata={"prospective_eligible": result["target_validation"]["prospective_eligible"]})


def replay_run(path):
    path = Path(path)
    manifest = validate_manifest(path, current_code=True)
    if manifest["kind"] != "generate":
        raise ValueError("REPLAY_REQUIRES_GENERATE_RUN; verify other artifact hashes with coverage/audit tools")
    inputs, saved = dlt.read_json(path / "inputs.json"), dlt.read_json(path / "result.json")
    raw = (path / "target_evidence.bin").read_bytes() if (path / "target_evidence.bin").is_file() else None
    fresh = build_result(inputs, evidence_bytes=raw)
    if fresh != saved:
        raise ValueError("REPLAY_MISMATCH")
    return {"replayed": True, "version": VERSION, "network_used": False, "methods": list(fresh["methods"]),
            "files_verified": len(manifest["files"]), "target_status": saved["target_validation"]["status"]}


def coverage_run(path, out_root):
    path = Path(path)
    manifest = dlt.read_json(path / "manifest.json")
    if manifest.get("version") == VERSION:
        validate_manifest(path)
        saved = dlt.read_json(path / "result.json")
        groups = {name: row["tickets"] for name, row in saved["methods"].items()}
    else:
        saved, inputs = dlt.read_json(path / "result.json"), dlt.read_json(path / "inputs.json")
        if (dlt.digest(saved) != manifest["result_hash"] or dlt.digest(inputs) != manifest["input_hash"] or
                _sha(path / "dlt_version.py") != manifest["code_hash"]):
            raise ValueError("LEGACY_ARTIFACT_HASH_MISMATCH")
        groups = {m: saved[m] for m in ("uniform", "history_weighted")}
    out = dlt.run_dir(out_root, "coverage_v2")
    freeze_sources(out)
    result = {"evaluated_at": dlt.now(), "source_run": str(path.resolve()), "source_result_hash": _sha(path / "result.json"),
              "rules": dlt.read_json(SKILL_ROOT / "references/rules_v2.json"), "methods": {}}
    for name, ts in groups.items():
        cov, reason = _coverage(ts) if ts else (None, "NO_TICKETS")
        result["methods"][name] = {"coverage": cov, "reason": reason}
    dlt.write_json(out / "coverage.json", result)
    return finalize(out, "coverage")


def audit_run(snapshot_path, out_root, seed=0, replicates=999):
    from dlt_statistics import audit_history
    data = dlt.load_snapshot(snapshot_path)
    out = dlt.run_dir(out_root, "audit_v2")
    freeze_sources(out)
    dlt.write_json(out / "protocol.json", {"policy": policy(), "seed": seed, "replicates": replicates,
                                          "data_hash": data["data_hash"], "registered_at": dlt.now(),
                                          "already_seen_history": True, "automatic_strategy_change": False})
    dlt.write_json(out / "snapshot.json", data)
    result = audit_history(data["rows"], seed=seed, replicates=replicates)
    dlt.write_json(out / "audit.json", result)
    return finalize(out, "audit")


def score_run_artifact(run_path, draw_path, events_dir, observed_at, revision_of=None, reason=None, unbound_reason=None):
    from dlt_prospective import append_score
    run_path = Path(run_path)
    manifest = validate_manifest(run_path)
    run = dlt.read_json(run_path / "result.json")
    inputs = dlt.read_json(run_path / "inputs.json")
    run["sealed_at"] = manifest["created_at"]
    run.setdefault("input_evidence", {})["snapshot"] = inputs["snapshot"]
    raw = (run_path / "target_evidence.bin").read_bytes() if (run_path / "target_evidence.bin").is_file() else None
    rules = dlt.read_json(SKILL_ROOT / "references/rules_v2.json")
    rules["tiers"] = rules["winning_tiers"]
    # Monetary settlement is never performed. Uncertified historic rules -> hits only.
    return append_score(events_dir, run, dlt.read_json(draw_path), observed_at,
                        revision_of=revision_of, reason=reason, unbound_reason=unbound_reason,
                        target_evidence_bytes=raw, manifest_verified=True, rules=rules)


def research_run(paper_id, out_root):
    from dlt_research import list_papers, research_paper
    out = dlt.run_dir(out_root, "papers_v2_research")
    freeze_sources(out)
    registry = dlt.read_json(SKILL_ROOT / "references/papers_v2.json")
    bundle = registry["evidence_bundle"]
    original = (SKILL_ROOT.parents[1] / bundle["path"]).resolve()
    if not original.is_relative_to(SKILL_ROOT.parents[1].resolve()):
        raise ValueError("PAPER_EVIDENCE_OUTSIDE_WORKSPACE")
    if _sha(original / bundle["manifest"]) != bundle["manifest_sha256"]:
        raise ValueError("PAPER_EVIDENCE_MANIFEST_MISMATCH")
    evidence = out / "evidence"
    # Data copies only, never import/execute paper materials or downloaded code.
    evidence_manifest = dlt.read_json(original / bundle["manifest"])
    for name, item in evidence_manifest["artifacts"].items():
        source = (original / name).resolve()
        destination = evidence / name
        if not source.is_relative_to(original) or Path(name).is_absolute() or ".." in Path(name).parts:
            raise ValueError("UNSAFE_PAPER_EVIDENCE_PATH")
        raw = source.read_bytes()
        if hashlib.sha256(raw).hexdigest() != item["sha256"]:
            raise ValueError("PAPER_EVIDENCE_HASH_MISMATCH")
        destination.parent.mkdir(parents=True, exist_ok=True)
        _write_bytes(destination, raw)
    _write_bytes(evidence / bundle["manifest"], (original / bundle["manifest"]).read_bytes())
    selected = list_papers() if paper_id == "all" else [paper_id]
    dlt.write_json(out / "protocol.json", {"registered_at": dlt.now(), "paper_ids": selected,
                                           "seed": 0, "network_used": False, "automatic_promotion": False})
    results = [research_paper(name, out, evidence_dir=evidence, seed=0) for name in selected]
    dlt.write_json(out / "research.json", {"papers": results, "network_used": False,
                                         "advantage_established": False})
    lines = ["# 论文复现与证据等级", "", "取得正文、复现构造、移植算法、复现实验和最优性证明分开报告。", "",
             "| 论文 | 本地状态 | 原论文整体实验复现 | 仍缺内容 |", "|---|---|---|---|"]
    for result in results:
        whole = result["levels"]["experiment_reproduced"]
        lines.append(f"| {result['paper_id']} | {result['status']} | {whole['status']}；{whole.get('scope')} | {'; '.join(result.get('reasons', []))} |")
    lines += ["", "所有研究为离线计算，原文和获取失败收据已复制绑定至本目录evidence。正文材料不作为可执行代码。",
              "高楷程模型缺完整操作规格时未训练；小空间移植或公式核验不等于复现整篇实验、预测优势或盈利证明。"]
    _write_bytes(out / "report.md", ("\n".join(lines)+"\n").encode("utf-8"))
    return finalize(out, "paper-research")

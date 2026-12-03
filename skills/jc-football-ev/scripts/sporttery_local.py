#!/usr/bin/env python3
"""Local, pre-match Sporttery shop-plan review. No order or cloud dependencies."""

from __future__ import annotations

import argparse
import hashlib
import itertools
import json
import math
import re
import sys
from collections import Counter
from datetime import datetime, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

from fetch_sporttery_odds import (
    API_URL, DEFAULT_POOL_CODES, OUTCOMES, POOL_TO_PLAY, bool_any,
    extract_rows, fetch_json, pool_meta,
)
from football_models import (
    btts, devig, lambdas_from_market, one_x_two, score_matrix,
)

SHANGHAI = ZoneInfo("Asia/Shanghai")
ROOT = Path(__file__).resolve().parents[3]
VERSION = "sporttery-local-review/v1"
PLAYS = {play: pool for pool, play in POOL_TO_PLAY.items()}
LABELS = {play: [label for _, label in OUTCOMES[pool]] for play, pool in PLAYS.items()}
# Official calculator optionAry, read directly on 2026-09-07; live allUpList is
# still required. These are component sizes, NOT the number of selected teams.
SYSTEMS = {
    "3x3": [2], "3x4": [2, 3], "4x4": [3], "4x5": [3, 4],
    "4x6": [2], "4x11": [2, 3, 4], "5x5": [4], "5x6": [4, 5],
    "5x10": [2], "5x16": [3, 4, 5], "5x20": [2, 3],
    "5x26": [2, 3, 4, 5], "6x6": [5], "6x7": [5, 6],
    "6x15": [2], "6x20": [3], "6x22": [4, 5, 6], "6x35": [2, 3],
    "6x42": [3, 4, 5, 6], "6x50": [2, 3, 4], "6x57": [2, 3, 4, 5, 6],
    "7x7": [6], "7x8": [6, 7], "7x21": [5], "7x35": [4],
    "7x120": [2, 3, 4, 5, 6, 7], "8x8": [7], "8x9": [7, 8],
    "8x28": [6], "8x56": [5], "8x70": [4], "8x247": [2, 3, 4, 5, 6, 7, 8],
}
SCORE_LABELS = {x for x in LABELS["BF"] if ":" in x}


def number(value, name, low=None, high=None):
    if isinstance(value, bool):
        raise ValueError(f"{name}: boolean is not a number")
    try:
        result = float(value)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"{name}: invalid number") from exc
    if not math.isfinite(result) or (low is not None and result < low) or (high is not None and result > high):
        raise ValueError(f"{name}: out of range")
    return result


def integer(value, name, low=1, high=100000):
    result = number(value, name, low, high)
    if not result.is_integer():
        raise ValueError(f"{name}: must be integer")
    return int(result)


def timestamp(value):
    try:
        dt = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError as exc:
        raise ValueError(f"invalid timestamp: {value}") from exc
    if dt.tzinfo is None:
        raise ValueError("timestamp requires explicit timezone")
    return dt


def age_ok(value, now, hours):
    age = (now - timestamp(value)).total_seconds()
    return 0 <= age <= hours * 3600


def digest(value):
    return hashlib.sha256(json.dumps(value, ensure_ascii=False, sort_keys=True,
                                     allow_nan=False).encode()).hexdigest()


def load_json(path):
    from sporttery_evidence import reject_sensitive_path
    reject_sensitive_path(path)
    reject_sensitive_path(Path(path).resolve())
    def no_duplicates(pairs):
        out = {}
        for key, value in pairs:
            if key in out:
                raise ValueError(f"duplicate JSON key: {key}")
            out[key] = value
        return out
    return json.loads(Path(path).read_text(encoding="utf-8"), object_pairs_hook=no_duplicates,
                      parse_constant=lambda value: (_ for _ in ()).throw(ValueError(value)))


def write_json(path, payload):
    Path(path).write_text(json.dumps(payload, ensure_ascii=False, indent=2,
                                    allow_nan=False) + "\n", encoding="utf-8")


def object_fields(value, allowed, name):
    if not isinstance(value, dict):
        raise ValueError(f"{name}: JSON object required")
    unknown = set(value) - set(allowed.split())
    if unknown:
        raise ValueError(f"{name}: unsupported fields {sorted(unknown)}; do not silently reinterpret a ticket")


def official_cutoff(date_value, time_value, fallback_date):
    if not time_value:
        return None
    text = str(time_value).strip()
    if "T" not in text and " " not in text:
        text = f"{date_value or fallback_date}T{text}"
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError as exc:
        raise ValueError("official sales cutoff is ambiguous") from exc
    return parsed.replace(tzinfo=SHANGHAI) if parsed.tzinfo is None else parsed


def collect_snapshot(business_date, now=None):
    receipt = {}
    raw = fetch_json(DEFAULT_POOL_CODES, "m", 25, allow_proxy=False, receipt=receipt)
    if str(raw.get("errorCode")) != "0" or not isinstance(raw.get("value"), dict):
        raise ValueError(f"Sporttery API error: {raw.get('errorCode')}")
    return {"schema_version": "sporttery-local-snapshot/v1",
            "business_date": business_date,
            "fetched_at": receipt.get("fetched_at") or (now or datetime.now(timezone.utc)).isoformat(),
            "source_url": API_URL, "transport": "direct_proxy_handler_empty",
            "raw_sha256": digest(raw), "raw": raw, "acquisition_receipt": receipt}


def snapshot_matches(snapshot):
    if not isinstance(snapshot, dict):
        raise ValueError("snapshot must be an object")
    if snapshot.get("schema_version") != "sporttery-local-snapshot/v1":
        raise ValueError("not a local Sporttery snapshot; do not relabel an old raw file as live")
    if snapshot.get("source_url") != API_URL or snapshot.get("transport") != "direct_proxy_handler_empty":
        raise ValueError("snapshot must retain the official API and direct-transport receipt")
    raw = snapshot["raw"]
    if digest(raw) != snapshot.get("raw_sha256") or str(raw.get("errorCode")) != "0":
        raise ValueError("snapshot checksum/API status mismatch")
    rows = extract_rows(raw, snapshot["business_date"], "businessDate")
    matches = {}
    for group in raw["value"].get("matchInfoList", []):
        for match in group.get("subMatchList", []):
            if match.get("businessDate") != snapshot["business_date"]:
                continue
            mid = match["matchNumStr"]
            if mid in matches:
                raise ValueError(f"ambiguous match identifier: {mid}")
            selected = [r for r in rows if r["match_id"] == mid]
            matches[mid] = {"raw": match, "rows": selected}
    return matches


def result(h, a):
    return "胜" if h > a else "平" if h == a else "负"


def label_for(play, h, a, handicap=0, half=None):
    side = result(h, a)
    if play == "SPF":
        return {"胜": "主胜", "平": "平", "负": "客胜"}[side]
    if play == "RQSPF":
        return {"胜": "让胜", "平": "让平", "负": "让负"}[result(h + handicap, a)]
    if play == "BF":
        exact = f"{h}:{a}"
        return exact if exact in SCORE_LABELS else side + "其它"
    if play == "ZJQ":
        return str(h + a) if h + a < 7 else "7+"
    if play == "BQC" and half is not None:
        return half + side
    raise ValueError(f"unsupported play/state: {play}")


def goal_distributions(lh, la, handicap, first_half_share=None):
    matrix = score_matrix(lh, la, max_goals=24)
    output = {play: dict.fromkeys(LABELS[play], 0.0) for play in ("SPF", "RQSPF", "BF", "ZJQ")}
    for h, row in enumerate(matrix):
        for a, p in enumerate(row):
            for play in output:
                output[play][label_for(play, h, a, handicap)] += p
    if first_half_share is not None:
        # Independent increments preserve the dependence between HT and FT;
        # multiplying P(HT result) by P(FT result) is incorrect.
        first = score_matrix(lh * first_half_share, la * first_half_share, max_goals=18)
        second = score_matrix(lh * (1 - first_half_share), la * (1 - first_half_share), max_goals=18)
        half_full = dict.fromkeys(LABELS["BQC"], 0.0)
        for h1, row1 in enumerate(first):
            for a1, p1 in enumerate(row1):
                if p1 < 1e-16:
                    continue
                half = result(h1, a1)
                for h2, row2 in enumerate(second):
                    for a2, p2 in enumerate(row2):
                        half_full[half + result(h1 + h2, a1 + a2)] += p1 * p2
        mass = sum(half_full.values())
        output["BQC"] = {k: v / mass for k, v in half_full.items()}
    return output


def reference_model(ref, now, kickoff, handicap):
    for field in ("source", "source_url", "lineage", "observed_at"):
        if not isinstance(ref.get(field), str) or not ref[field].strip():
            raise ValueError(f"reference missing {field}")
    if ref.get("uses_sporttery") is not False:
        raise ValueError("reference must explicitly exclude Sporttery odds as probability input")
    if ref.get("settlement_scope") != "regulation_90":
        raise ValueError("reference must confirm regulation_90 (not advancement/extra time)")
    if not age_ok(ref["observed_at"], now, 72) or timestamp(ref["observed_at"]) >= kickoff:
        raise ValueError("reference stale, future-dated, or post-kickoff")
    if re.search(r"sporttery|lottery\.gov|shop|店铺", ref["lineage"] + ref["source_url"], re.I):
        raise ValueError("execution odds/shop tip cannot validate its own edge")
    anchor = None
    if ref.get("kind") == "prediction_market":
        # Keep raw share prices in evidence; reciprocal prices are only a
        # decimal-equivalent adapter for the existing de-vig/fitting math.
        adapted = dict(ref, kind="bookmaker")
        prices = ref["prices_1x2"]
        adapted["odds_1x2"] = {k: 1 / number(prices[k], k, .001, .999)
                              for k in ("home", "draw", "away")}
        if ref.get("total_prices"):
            total = ref["total_prices"]
            adapted["total"] = {"line": total["line"],
                                "over_odds": 1 / number(total["over"], "over price", .001, .999),
                                "under_odds": 1 / number(total["under"], "under price", .001, .999)}
        return reference_model(adapted, now, kickoff, handicap)
    if ref.get("kind") == "bookmaker":
        odds = ref["odds_1x2"]
        probs = devig([1 / number(odds[k], k, 1.001) for k in ("home", "draw", "away")])
        anchor = dict(zip(LABELS["SPF"], probs))
        if not ref.get("total"):
            return {"SPF": anchor}, None, None
        total = ref["total"]
        line = number(total["line"], "total.line", .5, 8.5)
        if line % 1 != .5:
            raise ValueError("only x.5 external totals supported, not Asian quarter lines")
        po = devig([1 / number(total[k], k, 1.001) for k in ("over_odds", "under_odds")])[0]
        fitted = lambdas_from_market(line, po, probs[0], probs[2], max_goals=24)
        lh, la = fitted["lam_home"], fitted["lam_away"]
    elif ref.get("kind") == "poisson":
        lh = number(ref.get("lambda_home"), "lambda_home", .02, 6)
        la = number(ref.get("lambda_away"), "lambda_away", .02, 6)
    else:
        raise ValueError("reference kind must be bookmaker, poisson or prediction_market")
    number(lh, "fitted lambda_home", .02, 6)
    number(la, "fitted lambda_away", .02, 6)
    share = ref.get("first_half_share")
    if share is not None:
        share = number(share, "first_half_share", .1, .9)
        if not ref.get("first_half_source"):
            raise ValueError("first_half_share needs fitted/data source; no arbitrary 0.5")
    base = goal_distributions(lh, la, handicap, share)
    if anchor and max(abs(base["SPF"][k] - anchor[k]) for k in anchor) > .06:
        raise ValueError("1X2/total inconsistent with independent Poisson (residual > 6pp)")
    if ref.get("btts_yes") is not None:
        target = number(ref["btts_yes"], "btts_yes", 0, 1)
        if abs(btts(score_matrix(lh, la, max_goals=24))["yes"] - target) > .10:
            raise ValueError("BTTS conflicts with goal model (>10pp)")
    # An explicit sensitivity range, NOT a calibrated confidence interval.
    stress = [goal_distributions(lh * h, la * a, handicap, share)
              for h, a in itertools.product((.90, 1.10), repeat=2)]
    bounds = {play: {outcome: min([p] + [s[play][outcome] for s in stress])
                     for outcome, p in values.items()} for play, values in base.items()}
    if anchor:
        base["SPF"] = anchor
        bounds["SPF"] = {k: min(bounds["SPF"][k], anchor[k]) for k in anchor}
    return base, bounds, {"lambda_home": lh, "lambda_away": la,
                           "first_half_share": share, "model": "independent_poisson"}


def assess_match(mid, item, snapshot, evidence, now):
    raw = item["raw"]
    home = raw.get("homeTeamAbbName") or raw.get("homeTeamAllName")
    away = raw.get("awayTeamAbbName") or raw.get("awayTeamAllName")
    kickoff = timestamp(f"{raw['matchDate']}T{raw['matchTime']}+08:00")
    blockers, warnings, sources = [], [], []
    if not age_ok(snapshot["fetched_at"], now, .5):
        blockers.append("赔率快照超过30分钟或时间异常，请直连刷新")
    if kickoff <= now or raw.get("matchStatus") != "Selling":
        blockers.append("比赛已开赛或非销售状态")
    cutoff = official_cutoff(raw.get("sellEndDate"), raw.get("sellEndTime"), raw["matchDate"])
    if cutoff is not None and cutoff <= now:
        blockers.append("官方销售截止时间已到，即使Selling状态未更新也不能出票")
    ev = evidence or {}
    if ev and (ev.get("home") != home or ev.get("away") != away):
        blockers.append("参考数据主客队不匹配")
        ev = {}
    handicap = None
    try:
        handicap = number((raw.get("hhad") or {}).get("goalLine"), "RQSPF line")
        if not handicap.is_integer():
            raise ValueError("integer handicap required")
    except ValueError:
        warnings.append("整数让球未确认，不能判断RQSPF")
    seen = set()
    for ref in ev.get("references", []):
        if not isinstance(ref, dict):
            warnings.append("丢弃参考: reference must be a JSON object")
            continue
        try:
            lineage = ref.get("lineage")
            if lineage in seen:
                raise ValueError("duplicate lineage (not independent evidence)")
            probs, bounds, parameters = reference_model(ref, now, kickoff, handicap or 0)
            seen.add(lineage)
            if handicap is None:
                probs.pop("RQSPF", None)
            sources.append({"source": ref["source"], "source_url": ref["source_url"],
                            "lineage": lineage, "observed_at": ref["observed_at"],
                            "kind": ref["kind"], "reference_sha256": digest(ref),
                            "probs": probs, "bounds": bounds, "parameters": parameters})
        except (ValueError, KeyError, TypeError) as exc:
            warnings.append(f"丢弃参考 {ref.get('source', '?')}: {exc}")
    context = ev.get("context", {})
    context_ok = (context.get("verified") is True and bool(context.get("sources"))
                  and bool(context.get("summary")))
    try:
        context_ok = context_ok and age_ok(context.get("checked_at"), now, 24)
    except ValueError:
        context_ok = False
    if not context_ok:
        blockers.append("尚未核实伤停/轮换/赛程等比赛背景")
    if context.get("risk_flags"):
        blockers.extend(str(flag) for flag in context["risk_flags"])
    markets = []
    for row in item["rows"]:
        play, outcome = row["play"], row["outcome"]
        sp = number(row["sporttery_sp"], "sporttery_sp", 1.001, 1000000)
        estimates = [(s, s["probs"][play][outcome]) for s in sources if play in s["probs"]]
        p = sum(v for _, v in estimates) / len(estimates) if estimates else None
        # 3pp model allowance is a disclosed review-policy stress, not a fitted CI.
        lower = max(0, min(min(v, (s["bounds"] or {}).get(play, {}).get(outcome, v))
                           for s, v in estimates) - .03) if estimates else None
        ev_value = p * sp - 1 if p is not None else None
        stressed = lower * sp - 1 if lower is not None else None
        reasons = list(blockers)
        meta = pool_meta(raw, PLAYS[play])
        pool_cutoff = official_cutoff(meta.get("poolCloseDate"), meta.get("poolCloseTime"), raw["matchDate"])
        if pool_cutoff is not None and pool_cutoff <= now:
            reasons.append("该玩法已经到官方停售时间")
        if row["is_single_allowed"] != "true" and row["is_pass_allowed"] != "true":
            reasons.append("当前玩法既不支持单关也不支持过关")
        if not estimates:
            reasons.append("无可用外部概率；体彩SP不能证明自身有优势")
        if estimates and max(v for _, v in estimates) - min(v for _, v in estimates) > .10:
            reasons.append("来源概率分歧超过10个百分点")
        if ev_value is not None and ev_value <= 0:
            action = "不跟"
            reasons.append("中心估计不高于回本门槛")
        elif reasons or stressed is None or stressed <= 0:
            action = "暂缓"
            if p is not None and stressed <= 0:
                reasons.append("压力测试后无正优势")
        else:
            action = "可考虑"
            reasons.append("外部证据下中心及压力EV均为正；不代表保证盈利")
        markets.append({"match_id": mid, "home": home, "away": away,
                        "play": play, "handicap": handicap if play == "RQSPF" else 0,
                        "outcome": outcome, "sp": sp, "probability": p,
                        "stress_probability": lower, "breakeven_probability": 1 / sp,
                        "ev": ev_value, "stress_ev": stressed,
                        "minimum_sp": (1 / lower) if lower else None,
                        "single_allowed": row["is_single_allowed"] == "true",
                        "pass_allowed": row["is_pass_allowed"] == "true",
                        "allowed_pass_types": row["allowed_pass_types"].split("|"),
                        "action": action, "reasons": reasons,
                        "sources": [s["source"] for s, _ in estimates]})
    missing_options = {play: [out for out in expected
                              if not any(r["play"] == play and r["outcome"] == out for r in markets)]
                       for play, expected in LABELS.items()}
    scores = sorted((r for r in markets if r["play"] == "BF" and r["probability"] is not None),
                    key=lambda r: r["probability"], reverse=True)[:5]
    return {"match_id": mid, "official_match_id": raw.get("matchId"),
            "home": home, "away": away, "kickoff": kickoff.isoformat(),
            "business_date": raw["businessDate"], "match_date": raw["matchDate"],
            "league": raw.get("leagueAbbName"), "rows": markets,
            "context": context, "warnings": warnings, "blockers": blockers,
            "missing_options": missing_options,
            "score_cluster": [{"outcome": r["outcome"], "probability": r["probability"]} for r in scores],
            "source_receipts": [{k: v for k, v in s.items() if k not in {"probs", "bounds"}}
                                for s in sources],
            "coverage": {p: sum(r["play"] == p for r in markets) for p in LABELS}}


def canonical_pass(value):
    if value in ("单关", "Single", "1x1"):
        return "Single", [1]
    key = str(value).replace("串", "x").replace("×", "x").lower()
    m = re.fullmatch(r"([2-8])x([0-9]+)", key)
    if not m:
        raise ValueError("invalid pass_type; use Single, 2x1, 3x4, etc.")
    n, count = map(int, m.groups())
    sizes = [n] if count == 1 else SYSTEMS.get(key)
    if not sizes:
        raise ValueError(f"unverified system: {key}")
    return key, sizes


BQC_OUTCOMES = ("胜胜", "胜平", "胜负", "平胜", "平平", "平负", "负胜", "负平", "负负")
SPF_SHORTHAND = {"胜": "主胜", "平": "平", "负": "客胜",
                 "3": "主胜", "1": "平", "0": "客胜"}


def infer_play(outcome):
    """Derive the play from the option text alone.

    The 2026-12-02 confirmation settled that a poster's series title never picks
    the play: `010胜` under a 半全场 header is still SPF. When the caller supplies
    no play, the option text is the only evidence — a two-character HT/FT label
    is BQC, `让X` is RQSPF, `N球`/`N/N球` is ZJQ, and a bare 胜/平/负 is SPF.
    """
    text = str(outcome).strip()
    if text in BQC_OUTCOMES:
        return "BQC"
    if text.startswith("让"):
        return "RQSPF"
    if "球" in text:
        return "ZJQ"
    if text in SPF_SHORTHAND:
        return "SPF"
    return None


def canonical_selection(selection):
    declared = selection.get("play")
    play = {"胜平负": "SPF", "让球胜平负": "RQSPF", "比分": "BF",
            "总进球": "ZJQ", "总进球数": "ZJQ", "半全场": "BQC"}.get(declared, declared)
    out = str(selection["outcome"]).replace("：", ":").replace("其他", "其它")
    if play not in LABELS:
        # No usable play was declared; fall back to the option text, never the title.
        play = infer_play(out)
        if play is None:
            raise ValueError(f"无法由选项推断玩法 {out!r}; 请明确 play 或改用标准写法")
    if play == "SPF":
        out = SPF_SHORTHAND.get(out, out)
    if play not in LABELS or out not in LABELS[play]:
        raise ValueError(f"非法体彩选项 {play}/{out}; 没有Yes/No、晋级或x.5大小球")
    line = number(selection.get("handicap"), "RQSPF handicap") if play == "RQSPF" else 0
    if play != "RQSPF" and selection.get("handicap") not in (None, ""):
        if number(selection["handicap"], "non-RQSPF handicap") != 0:
            raise ValueError("只有RQSPF允许实际让球，不能把让球选项标成SPF/BF/ZJQ/BQC")
    if not float(line).is_integer():
        raise ValueError("体彩让球必须是主队视角的整数")
    return play, out, line


def review_ticket(ticket, matches):
    tid = str(ticket.get("id", "")) if isinstance(ticket, dict) else "invalid"
    record = {"id": tid, "action": "暂缓", "reasons": [], "selections": [], "components": []}
    try:
        object_fields(ticket, "id pass_type multiplier shop_cost_yuan legs notes", "ticket")
        if not tid:
            raise ValueError("ticket id required")
        pass_type, sizes = canonical_pass(ticket["pass_type"])
        multiplier = integer(ticket.get("multiplier"), "multiplier")
        legs = ticket["legs"]
        if not isinstance(legs, list) or not legs or len(legs) > 8:
            raise ValueError("legs must contain 1..8 matches")
        if pass_type != "Single" and len(legs) != int(pass_type[0]):
            raise ValueError("串关场数与pass_type不一致")
        groups, seen = [], set()
        for leg in legs:
            object_fields(leg, "match_id home away selections", "leg")
            mid = leg["match_id"]
            if mid in seen:
                raise ValueError("同场不得作为两条串关腿；复选应放入同一个selections")
            seen.add(mid)
            if mid not in matches:
                raise ValueError(f"本销售日未找到 {mid}; 不允许按队名模糊匹配")
            match = matches[mid]
            if leg.get("home") != match["home"] or leg.get("away") != match["away"]:
                raise ValueError(f"{mid} 主客队未确认或次序错误")
            choices, keys = [], set()
            for selection in leg["selections"]:
                object_fields(selection, "play outcome handicap quoted_sp", "selection")
                play, out, line = canonical_selection(selection)
                key = play, out, line
                if key in keys:
                    raise ValueError("重复选项会重复计算本金")
                keys.add(key)
                candidates = [r for r in match["rows"] if (r["play"], r["outcome"], r["handicap"]) == key]
                if len(candidates) != 1:
                    raise ValueError(f"{mid} {play}/{line}/{out} 未开售、盘口变动或语义不明")
                row = dict(candidates[0])
                if pass_type == "Single" and not row["single_allowed"]:
                    raise ValueError(f"{mid} {play} 不支持单关")
                if pass_type != "Single" and (not row["pass_allowed"] or pass_type not in row["allowed_pass_types"]):
                    raise ValueError(f"{mid} {play} 本次API未确认{pass_type}过关")
                quoted = selection.get("quoted_sp")
                if quoted is not None:
                    quoted = number(quoted, "quoted_sp", 1.001)
                    row["shop_sp"] = quoted
                    if abs(quoted - row["sp"]) > .00001:
                        record["reasons"].append(f"{mid}/{play}/{out}: 店铺SP {quoted:g} → 当前{row['sp']:g}，按当前值重算")
                choices.append(row)
                record["selections"].append(row)
            if not choices:
                raise ValueError("空的比赛选项")
            groups.append(choices)
        components = []
        for size in sizes:
            for subset in itertools.combinations(groups, size):
                for selected in itertools.product(*subset):
                    if len(components) >= 10000:
                        raise ValueError("展开超过10000基础注，请先拆票")
                    odds = number(math.prod(r["sp"] for r in selected), "odds product", 1)
                    p = math.prod(r["probability"] for r in selected) if all(r["probability"] is not None for r in selected) else None
                    low = math.prod(r["stress_probability"] for r in selected) if p is not None else None
                    components.append({"selections": [record["selections"].index(r) for r in selected],
                                       "sp_product": odds, "probability": p,
                                       "breakeven_probability": 1 / odds,
                                       "gross_if_wins_yuan": number(2 * multiplier * odds, "payout", 0),
                                       "expected_gross_yuan": 2 * multiplier * p * odds if p is not None else None,
                                       "stress_gross_yuan": 2 * multiplier * low * odds if low is not None else None})
        cost = len(components) * 2 * multiplier
        if sum(2 * multiplier for _ in components) != cost:
            raise ValueError("base bet amounts must sum to the ticket cost")
        total = sum(c["expected_gross_yuan"] for c in components) if all(c["expected_gross_yuan"] is not None for c in components) else None
        low_total = sum(c["stress_gross_yuan"] for c in components) if total is not None else None
        if total is not None and (not math.isfinite(total) or total < 0):
            # 期望总返奖 = 本金 x (1 + 中心EV): a prepayment amount, never negative.
            # A negative expected net belongs in expected_net_yuan only.
            raise ValueError("expected gross return must not be negative")
        record.update(pass_type=pass_type, multiplier=multiplier, base_bets=len(components),
                      cost_yuan=cost, maximum_capital_at_risk_yuan=cost,
                      expected_gross_yuan=total, expected_net_yuan=(total - cost) if total is not None else None,
                      ev=(total / cost - 1) if total is not None else None,
                      stress_ev=(low_total / cost - 1) if low_total is not None else None,
                      components=components,
                      payout_note="税前未计奖限/分位舍入估算；复式中奖不等于盈利；最终以票面和官方兑奖为准")
        if "shop_cost_yuan" in ticket and abs(number(ticket["shop_cost_yuan"], "shop_cost_yuan", 0) - cost) > .001:
            record["reasons"].append("店铺总金额与2元基础注×注数×倍数不一致，先核对原图")
            return record
        bad = [r for r in record["selections"] if r["action"] != "可考虑"]
        if total is None:
            record["reasons"].append("部分腿无外部概率，整票EV不可计算")
        elif total <= cost:
            record["action"] = "不跟"
            record["reasons"].append("整票中心预期收益不为正")
        elif bad or low_total <= cost:
            record["reasons"].append("部分腿未通过证据/价值核验，或压力EV不为正；不能靠串关掩盖弱腿")
        else:
            record["action"] = "可考虑"
            record["reasons"].append("逐腿与整票均通过；只是模型候选，需要出票前复核")
        if any(size > 1 for size in sizes):
            record["reasons"].append("跨比赛概率乘积依赖独立假设；未凭空套用0.90相关系数")
        return record
    except (ValueError, KeyError, TypeError, IndexError) as exc:
        record.update(action="不跟", reasons=[f"方案结构/可购买性校验未通过: {exc}"], invalid=True)
        return record


def build_review(plan, snapshot, evidence=None, now=None):
    now = now or datetime.now(timezone.utc)
    object_fields(plan, "schema_version business_date provider budget_yuan tickets example_only source_text source_file notes", "plan")
    if not isinstance(plan, dict) or not isinstance(plan.get("tickets"), list):
        raise ValueError("plan must be an object containing tickets array")
    if any(not isinstance(t, dict) for t in plan["tickets"]):
        raise ValueError("every ticket must be a JSON object")
    if plan.get("schema_version") != "sporttery-shop-plan/v1":
        raise ValueError("plan schema_version must be sporttery-shop-plan/v1")
    if plan.get("business_date") != snapshot["business_date"]:
        raise ValueError("plan and snapshot business_date mismatch")
    raw_matches = snapshot_matches(snapshot)
    evidence = evidence or {"business_date": plan["business_date"], "matches": []}
    if not isinstance(evidence, dict) or not isinstance(evidence.get("matches"), list):
        raise ValueError("evidence must be an object containing matches array")
    if evidence.get("business_date") != plan["business_date"]:
        raise ValueError("evidence business_date mismatch")
    refs = {}
    for row in evidence.get("matches", []):
        if not isinstance(row, dict) or not isinstance(row.get("references", []), list) or not isinstance(row.get("context", {}), dict):
            raise ValueError("invalid match evidence structure")
        if row["match_id"] in refs:
            raise ValueError("duplicate evidence match_id")
        refs[row["match_id"]] = row
    matches = {mid: assess_match(mid, item, snapshot, refs.get(mid), now)
               for mid, item in raw_matches.items()}
    if evidence.get("example_only") is True or plan.get("example_only") is True:
        for match in matches.values():
            for row in match["rows"]:
                row["action"] = "暂缓"
                row["reasons"].append("示例输入只能演示计算，不是实际跟单依据")
    ids = [t.get("id") for t in plan["tickets"]]
    if len(ids) != len(set(ids)):
        raise ValueError("duplicate ticket id")
    tickets = [review_ticket(t, matches) for t in plan["tickets"]]
    cost = sum(t.get("cost_yuan", 0) for t in tickets)
    budget = plan.get("budget_yuan")
    warnings = []
    if budget is not None and cost > number(budget, "budget_yuan", 0):
        warnings.append("店铺方案合计超出用户预算，不自动加倍或缩放原方案")
        for ticket in tickets:
            if ticket["action"] == "可考虑":
                ticket["action"] = "暂缓"
                ticket["reasons"].append("总方案超预算，需用户重新分配")
    if not tickets:
        warnings.append("尚未收到店铺方案：这是盘口准备报告，不是购买推荐")
    exposure = Counter()
    for ticket in tickets:
        for mid in {r["match_id"] for r in ticket["selections"]}:
            exposure[mid] += ticket.get("cost_yuan", 0)
    return {"schema_version": VERSION, "generated_at": now.isoformat(),
            "mode": "local_analysis_only", "business_date": plan["business_date"],
            "provider": plan.get("provider", "未命名店铺"),
            "plan_sha256": digest(plan), "snapshot_sha256": digest(snapshot),
            "evidence_sha256": digest(evidence), "snapshot_at": snapshot["fetched_at"],
            "source_url": snapshot["source_url"], "transport": snapshot.get("transport"),
            "code_sha256": {p.name: hashlib.sha256(p.read_bytes()).hexdigest()
                            for p in (Path(__file__), Path(__file__).with_name("football_models.py"),
                                      Path(__file__).with_name("fetch_sporttery_odds.py"))},
            "policy": {"odds_max_age_minutes": 30, "reference_max_age_hours": 72,
                       "context_max_age_hours": 24, "lambda_stress_fraction": .10,
                       "probability_allowance": .03, "scope": "pre_tax_model_estimate",
                       "calibrated_interval": False, "profitability_backtest": "not_established"},
            "tickets": tickets, "matches": list(matches.values()),
            "total_planned_cost_yuan": cost, "budget_yuan": budget,
            "shared_match_exposure_yuan": dict(exposure), "warnings": warnings,
            "assumptions": ["赛前固定票，无赛中卖出/止损/保底", "概率是估计，不保证盈利",
                            "仅体彩赔率时不生成可跟结论", "外部赔率去水不是独立于市场的预测",
                            "压力概率=min(来源与lambda正负10%情景)-3个百分点，不是置信区间",
                            "不读取Binance密钥、不连接云端、不推送、不下注"]}


def fmt(value, percent=False):
    return "未计算" if value is None else (f"{value:.1%}" if percent else f"{value:.2f}")


def render_report(review, ticket_labels=None):
    ticket_labels = ticket_labels or {}
    lines = [f"# 体彩店方案本地评估 | {review['business_date']}", "",
             f"抓取：{review['snapshot_at']}；评估：{review['generated_at']}",
             "模式：只分析；不下注、不卖出、不连接云端。", "",
             "## 先看结论", "",
             "| 方案 | 结论 | 基础注数 | 金额(元) | 预期净收益(元) | 中心EV | 压力EV |",
             "|---|---|---:|---:|---:|---:|---:|"]
    for t in review["tickets"]:
        lines.append(f"| {ticket_labels.get(t['id'], t['id'])} | {t['action']} | {t.get('base_bets','?')} | {fmt(t.get('cost_yuan'))} | {fmt(t.get('expected_net_yuan'))} | {fmt(t.get('ev'),True)} | {fmt(t.get('stress_ev'),True)} |")
    lines += ["", *[f"- {w}" for w in review["warnings"]]]
    for t in review["tickets"]:
        lines += ["", f"### {ticket_labels.get(t['id'], t['id'])}：{t['action']}", *[f"- {r}" for r in t["reasons"]]]
        for r in t["selections"]:
            lines.append(f"- {r['match_id']} {r['home']} vs {r['away']}：{r['play']} / 主队让球[{r['handicap']:g}] / {r['outcome']}；SP {r['sp']:g}；估计概率 {fmt(r['probability'],True)}；回本 {r['breakeven_probability']:.1%}；{r['action']}。{'；'.join(r['reasons'])}")
    lines += ["", "## 比赛证据及五类玩法扫描", ""]
    for match in review["matches"]:
        lines += [f"### {match['match_id']} {match['home']} vs {match['away']}",
                  f"开赛：{match['kickoff']}；销售日：{match['business_date']}（与自然比赛日分开）。",
                  f"覆盖：{match['coverage']}", f"背景：{match['context'].get('summary','未核实')}"]
        if match["score_cluster"]:
            lines.append("比分簇（概率排序，不是保证结果）：" + " / ".join(
                f"{s['outcome']} {s['probability']:.1%}" for s in match["score_cluster"]))
        missing = {p: options for p, options in match["missing_options"].items() if options}
        if missing:
            lines.append(f"未开售/缺失，不能推荐：{missing}")
        lines += [f"- {w}" for w in match["warnings"] + match["blockers"]]
        for source in match["source_receipts"]:
            lines.append(f"- 来源：{source['source']}；时间：{source['observed_at']}；血缘：{source['lineage']}；参数：{source['parameters']}；{source['source_url']}")
        lines += ["", "| 玩法 | 主队让球 | 选项 | SP | 概率 | 回本概率 | 中心EV | 压力EV | 单/串 | 结论 |",
                  "|---|---:|---|---:|---:|---:|---:|---:|---|---|"]
        for r in match["rows"]:
            availability = ("单" if r["single_allowed"] else "") + ("串" if r["pass_allowed"] else "")
            lines.append(f"| {r['play']} | {r['handicap']} | {r['outcome']} | {r['sp']:g} | {fmt(r['probability'],True)} | {r['breakeven_probability']:.1%} | {fmt(r['ev'],True)} | {fmt(r['stress_ev'],True)} | {availability or '未确认'} | {r['action']} |")
        lines.append("")
    lines += ["## 计算边界", "", *[f"- {x}" for x in review["assumptions"]],
              "- 相同比赛反复入票是集中风险，不是独立分散；共享场次涉及本金：" + str(review["shared_match_exposure_yuan"]),
              "- 预测正确与否需要赛后留样检验，不把一次中奖当作模型有效。",
              "- 税前未计奖限/舍入；复式不能把互斥选项的奖金全部相加冒充最高可得奖金。", ""]
    text = "\n".join(lines)
    # Migrate references inside old explanations using frozen ids, never upload order.
    aliases = {}
    for tid, label in ticket_labels.items():
        old = re.match(r"^图\d+(?=_)", tid)
        if old:
            aliases.setdefault(old.group(), set()).add(label.split("：", 1)[0])
    for old, names in aliases.items():
        if len(names) == 1:
            text = re.sub(re.escape(old) + r"(?!\d)", lambda _: next(iter(names)), text)
    return text


def main(argv=None):
    parser = argparse.ArgumentParser(description="Local Sporttery shop-plan review; no execution capability")
    parser.add_argument("--plan", type=Path, help="Shop plan JSON; omitted = prepare odds only")
    parser.add_argument("--evidence", type=Path, help="Sourced external odds/model/context JSON")
    parser.add_argument("--date", help="Sales businessDate, defaults to plan date or today Shanghai")
    parser.add_argument("--snapshot", type=Path, help="Replay saved snapshot; original fetch time retained")
    parser.add_argument("--annotations", type=Path, help="Confirmed poster title, semantics and allocation")
    parser.add_argument("--poster", action="append", default=[], help="ticket_id=/absolute/poster/path")
    parser.add_argument("--source-artifact", action="append", default=[], help="Explicit raw response path")
    parser.add_argument("--artifact-receipts", type=Path, help="Existing capture times/hash/source; never inferred from mtime")
    parser.add_argument("--history", type=Path,
                        help="Poster-history metrics JSON (sporttery_poster_history.summarize); history only")
    parser.add_argument("--out-dir", type=Path, default=ROOT / "reports" / "local_sporttery")
    args = parser.parse_args(argv)
    try:
        now = datetime.now(timezone.utc)
        plan = load_json(args.plan) if args.plan else None
        if args.plan and (not isinstance(plan, dict) or plan.get("schema_version") != "sporttery-shop-plan/v1"):
            raise ValueError("invalid shop plan schema")
        day = args.date or (plan or {}).get("business_date") or now.astimezone(SHANGHAI).date().isoformat()
        datetime.strptime(day, "%Y-%m-%d")
        plan = plan or {"schema_version": "sporttery-shop-plan/v1", "business_date": day,
                        "provider": "待提供", "tickets": []}
        if day != plan.get("business_date"):
            raise ValueError("--date conflicts with plan business_date")
        snapshot = load_json(args.snapshot) if args.snapshot else collect_snapshot(day)
        evidence = load_json(args.evidence) if args.evidence else None
        # Freshness must use a time AFTER network I/O; otherwise every new
        # snapshot is incorrectly classified as future-dated by its latency.
        now = datetime.now(timezone.utc)
        review = build_review(plan, snapshot, evidence, now)
        from sporttery_trust import apply_review_gates, build_audit, explicit_artifacts, freeze_outputs, render
        notes = load_json(args.annotations) if args.annotations else None
        history = load_json(args.history) if args.history else None
        audit = build_audit(plan, snapshot, evidence, now, notes, review,
                            explicit_artifacts(args.poster, args.source_artifact,
                                               load_json(args.artifact_receipts) if args.artifact_receipts else None),
                            history=history)
        legacy_review = review
        review = apply_review_gates(review, audit)
        # Never write to active_sell_plan.json, cloud directories or legacy ledgers.
        run = args.out_dir / (now.astimezone(SHANGHAI).strftime("%Y%m%d_%H%M%S_%f") + "_" + digest(plan)[:8])
        run.mkdir(parents=True, exist_ok=False)
        write_json(run / "snapshot.json", snapshot)
        write_json(run / "shop_plan.json", plan)
        write_json(run / "evidence.json", evidence or {})
        write_json(run / "review.json", review)
        write_json(run / "legacy_review.json", legacy_review)
        write_json(run / "annotations.json", notes)
        write_json(run / "trust.json", audit)
        write_json(run / "mentor.json", audit)
        freeze_outputs(run, plan=plan, snapshot=snapshot,
                       evidence=evidence or dict(business_date=day, matches=[]), annotations=notes,
                       review=review, audit=audit, history=history)
        (run / "review.md").write_text(render(audit), encoding="utf-8")
        print(f"本地评估完成：{len(review['matches'])}场 / {sum(len(m['rows']) for m in review['matches'])}选项 / {len(review['tickets'])}张方案")
        # Two probability definitions survive into this run directory. Print the
        # authoritative one and name the legacy one, so a console reader cannot
        # quote `review.tickets[].ev` (v1 devig, still present after gating) as
        # if it were the central EV shown in review.md.
        ceiling = {row["ticket_id"]: (row.get("metrics") or {}).get("ev")
                   for row in audit["rows"]}
        for ticket in review["tickets"]:
            central = ceiling.get(ticket["id"])
            legacy = ticket.get("ev")
            if central is None:
                print(f"{ticket['id']}: {ticket['action']} | 本金 {fmt(ticket.get('cost_yuan'))}元"
                      f" | 中心EV 未计算" + ("" if legacy is None else f" | 旧口径(参考) {fmt(legacy, True)}"))
                continue
            note = "" if legacy is None or abs(legacy - central) < 1e-9 else \
                f" | 旧口径(不采用) {fmt(legacy, True)}"
            print(f"{ticket['id']}: {ticket['action']} | 本金 {fmt(ticket.get('cost_yuan'))}元"
                  f" | 中心EV {fmt(central, True)}{note}")
        print(f"报告：{run / 'review.md'}")
        for warning in review["warnings"]:
            print(warning)
        return 0
    except (ValueError, KeyError, TypeError, OSError) as exc:
        print(f"本地评估失败（未执行任何交易）: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())

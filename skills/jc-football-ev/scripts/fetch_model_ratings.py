#!/usr/bin/env python3
"""抓取 steodose/world-cup-2026 的独立模型评级与逐场预测概率。

这是一个**独立只读脚本**，不导入项目其它模块、不接入主流程、不写任何
现有数据文件。它只做三件事：

  1. curl 两个公开 CSV（GitHub raw，无认证）：
       - data/ratings.csv          → 三家国家队评级 (eloratings / KU Leuven / Nate Silver PELE)
       - data/match_predictions.csv → 复合模型逐场 胜/平/负 概率（含未来淘汰赛）
  2. 解析成统一格式 JSON（带 attribution + 独立性标注 + 抓取时间）。
  3. 可选：`--predict TeamA TeamB` 直接查/算某一对阵的模型概率。

数据归属（重要）：
  评级原始来源 = eloratings.net + KU Leuven DTAI + Nate Silver PELE；
  复合权重与逐场/Monte-Carlo 概率由 steodose/world-cup-2026 计算。
  该模型**不使用任何市场数据作为输入**，因此独立于 Polymarket；
  它也**不是** playmobil/worldcup-forecast（Signana）那条线，是另一条独立模型。

用法：
  python3 fetch_model_ratings.py                      # 打印统一 JSON 到 stdout
  python3 fetch_model_ratings.py --out /tmp/m.json    # 写文件
  python3 fetch_model_ratings.py --predict France Senegal
  python3 fetch_model_ratings.py --mirror-first       # 国内/受限网络先走镜像

仅依赖 Python 标准库（>=3.9，建议 3.10+）。
"""

from __future__ import annotations

import argparse
import csv
import hashlib
import io
import json
import ssl
import sys
import unicodedata
import urllib.error
import urllib.request
from datetime import datetime, timezone

# 主路径 + 兜底镜像（实测：raw 与 statically 均可用；jsdelivr 偶发 503）。
PRIMARY_BASE = "https://raw.githubusercontent.com/steodose/world-cup-2026/main/data"
MIRROR_BASES = [
    "https://cdn.statically.io/gh/steodose/world-cup-2026/main/data",
    "https://cdn.jsdelivr.net/gh/steodose/world-cup-2026@main/data",
]

FILES = {
    "ratings": "ratings.csv",
    "match_predictions": "match_predictions.csv",
}

ATTRIBUTION = (
    "Ratings: eloratings.net + KU Leuven DTAI + Nate Silver PELE; "
    "composite model & match probabilities by steodose/world-cup-2026 (MIT)."
)
INDEPENDENT_OF = ["polymarket", "signana", "playmobil/worldcup-forecast"]
USER_AGENT = "jc-football-ev/fetch_model_ratings (+steodose/world-cup-2026)"

# 队名归一化别名：steodose 规范名 → 我们/Polymarket 可能用到的写法都映射回规范名。
# key 为“归一化后的字符串”（小写 + 去重音 + 去标点），value 为规范展示名。
_ALIASES = {
    "ivorycoast": "Ivory Coast",
    "cotedivoire": "Ivory Coast",
    "southkorea": "South Korea",
    "korearepublic": "South Korea",
    "korea": "South Korea",
    "drcongo": "DR Congo",
    "congodr": "DR Congo",
    "democraticrepublicofthecongo": "DR Congo",
    "usa": "USA",
    "unitedstates": "USA",
    "us": "USA",
    "curacao": "Curaçao",
    "turkey": "Turkey",
    "turkiye": "Turkey",
    "bosniaherzegovina": "Bosnia & Herzegovina",
    "bosniaandherzegovina": "Bosnia & Herzegovina",
    "capeverde": "Cape Verde",
    "caboverde": "Cape Verde",
    "czechia": "Czech Republic",
    "czechrepublic": "Czech Republic",
    "unitedstatesofamerica": "USA",
    "korearep": "South Korea",
    "republicofkorea": "South Korea",
    "congodemocraticrepublic": "DR Congo",
}


def _norm_key(name: str) -> str:
    """归一化队名为匹配键：去重音、去非字母数字、小写。"""
    if name is None:
        return ""
    nfkd = unicodedata.normalize("NFKD", str(name))
    ascii_only = "".join(c for c in nfkd if not unicodedata.combining(c))
    return "".join(c for c in ascii_only.lower() if c.isalnum())


def canonical_team(name: str) -> str:
    """返回规范展示名（命中别名表则用别名，否则原样去空白）。"""
    key = _norm_key(name)
    return _ALIASES.get(key, str(name).strip())


def match_key(name: str) -> str:
    """对阵/评级匹配键：先做别名规范化，再归一化。

    这样 'Cote d'Ivoire'、'Côte d'Ivoire'、'Ivory Coast' 会落到同一个键。
    """
    return _norm_key(canonical_team(name))


def _to_float(value):
    try:
        s = str(value).strip()
        return float(s) if s != "" else None
    except (TypeError, ValueError):
        return None


def _to_int(value):
    f = _to_float(value)
    return int(f) if f is not None else None


def _first(row: dict, *keys: str):
    for key in keys:
        value = row.get(key)
        if value is not None and str(value).strip() != "":
            return value
    return None


def _probability_vector(row: dict) -> tuple[float | None, float | None, float | None]:
    """Adapt known steodose/export aliases without guessing orientation."""
    p_a = _to_float(_first(row, "p_a_win", "p_team_a_win", "team_a_win_prob", "home_win_prob", "p_home"))
    p_draw = _to_float(_first(row, "p_draw", "draw_prob", "p_tie"))
    p_b = _to_float(_first(row, "p_b_win", "p_team_b_win", "team_b_win_prob", "away_win_prob", "p_away"))
    if any(value is None or value < 0 for value in (p_a, p_draw, p_b)):
        return None, None, None
    total = float(p_a + p_draw + p_b)
    if total <= 0:
        return None, None, None
    return p_a / total, p_draw / total, p_b / total


def _fetch_text(url: str, timeout: float) -> str:
    ctx = ssl.create_default_context()
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    with urllib.request.urlopen(req, timeout=timeout, context=ctx) as resp:
        charset = resp.headers.get_content_charset() or "utf-8"
        return resp.read().decode(charset, errors="replace")


def fetch_csv(filename: str, bases: list[str], timeout: float) -> tuple[list[dict], str]:
    """按 bases 顺序尝试，返回 (rows, used_url)。全部失败则抛最后一个异常。"""
    last_err: Exception | None = None
    for base in bases:
        url = f"{base}/{filename}"
        try:
            text = _fetch_text(url, timeout)
            # 简单校验：必须像 CSV（含逗号表头），不能是 HTML 错误页。
            head = text.lstrip()[:200].lower()
            if head.startswith("<") or "," not in text.splitlines()[0]:
                raise ValueError(f"返回内容不像 CSV（疑似错误页）：{url}")
            rows = list(csv.DictReader(io.StringIO(text)))
            if not rows:
                raise ValueError(f"CSV 解析为空：{url}")
            return rows, url
        except (urllib.error.URLError, ValueError, OSError) as exc:  # noqa: PERF203
            last_err = exc
            continue
    raise RuntimeError(f"全部来源均失败 filename={filename}: {last_err}")


def parse_ratings(rows: list[dict]) -> list[dict]:
    """ratings.csv 列：team,elo,kuleuven,silver(=PELE)。"""
    out = []
    for r in rows:
        out.append(
            {
                "team": canonical_team(r.get("team", "")),
                "team_raw": (r.get("team") or "").strip(),
                "elo": _to_float(r.get("elo")),
                "kuleuven": _to_float(r.get("kuleuven")),
                "pele": _to_float(r.get("silver")),  # steodose 用 'silver' 表示 Nate Silver PELE
            }
        )
    return out


def parse_match_predictions(rows: list[dict]) -> list[dict]:
    """match_predictions.csv 列：
    match_no,date,venue,stage,group,team_a,team_b,p_a_win,p_draw,p_b_win,played,score_a,score_b
    """
    out = []
    for r in rows:
        team_a_raw = str(_first(r, "team_a", "team1", "home_team", "home") or "").strip()
        team_b_raw = str(_first(r, "team_b", "team2", "away_team", "away") or "").strip()
        p_a, p_draw, p_b = _probability_vector(r)
        if not team_a_raw or not team_b_raw or p_a is None:
            continue
        played = (str(r.get("played", "")).strip() in {"1", "1.0", "true", "True"})
        out.append(
            {
                "match_no": _to_int(r.get("match_no")),
                "date": (r.get("date") or "").strip(),
                "venue": (r.get("venue") or "").strip(),
                "stage": (r.get("stage") or "").strip(),
                "group": (r.get("group") or "").strip() or None,
                "team_a": canonical_team(team_a_raw),
                "team_b": canonical_team(team_b_raw),
                "team_a_raw": team_a_raw,
                "team_b_raw": team_b_raw,
                # steodose 的 A/B 是赛程槽位，不声称真实主场；home/away 仅是下游
                # 统一字段的有序别名，概率方向严格随同该有序对。
                "home": canonical_team(team_a_raw),
                "away": canonical_team(team_b_raw),
                "p_a_win": p_a,
                "p_draw": p_draw,
                "p_b_win": p_b,
                "p_home": p_a,
                "p_away": p_b,
                "probabilities": {"home": p_a, "draw": p_draw, "away": p_b},
                "fixture_side_semantics": "team_a_team_b_order_not_home_advantage",
                "model_id": "steodose_composite_1x2",
                "model_version": "github-main",
                "lineage_id": "structural:steodose_composite",
                "information_family": "structural_ratings",
                "uses_market_data": False,
                "played": played,
                "score_a": _to_int(r.get("score_a")),
                "score_b": _to_int(r.get("score_b")),
            }
        )
    return out


def build_payload(bases: list[str], timeout: float) -> dict:
    ratings_rows, ratings_url = fetch_csv(FILES["ratings"], bases, timeout)
    mp_rows, mp_url = fetch_csv(FILES["match_predictions"], bases, timeout)
    ratings = parse_ratings(ratings_rows)
    matches = parse_match_predictions(mp_rows)
    upcoming = [m for m in matches if not m["played"]]
    fetched_at = datetime.now(timezone.utc).isoformat()
    raw_sha = hashlib.sha256(
        json.dumps(
            {"ratings": ratings_rows, "match_predictions": mp_rows},
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
        ).encode("utf-8")
    ).hexdigest()
    return {
        "schema_version": "jc-independent-model-source/v1",
        "source": "steodose/world-cup-2026",
        "upstream_version": "github-main",
        "model": "composite ratings (PELE+KULeuven+Elo) + Poisson + Monte-Carlo",
        "model_id": "steodose_composite_1x2",
        "model_version": "github-main",
        "lineage_id": "structural:steodose_composite",
        "information_family": "structural_ratings",
        "component_models": ["Nate Silver PELE", "KU Leuven DTAI", "World Football Elo"],
        "attribution": ATTRIBUTION,
        "independent_of": INDEPENDENT_OF,
        "uses_market_data_as_input": False,
        "source_timestamp": fetched_at,
        "fetched_at": fetched_at,
        "raw_sha256": f"sha256:{raw_sha}",
        "source_urls": {"ratings": ratings_url, "match_predictions": mp_url},
        "counts": {
            "ratings": len(ratings),
            "matches": len(matches),
            "matches_upcoming": len(upcoming),
        },
        "ratings": ratings,
        "match_predictions": matches,
    }


def predict(payload: dict, team_a: str, team_b: str) -> dict:
    """优先用 match_predictions 命中对阵；否则用三家评级均值做 logistic（只给胜/负，不建模平局）。"""
    ka, kb = match_key(team_a), match_key(team_b)
    want = frozenset({ka, kb})
    for m in payload.get("match_predictions", []):
        if frozenset({match_key(m["team_a"]), match_key(m["team_b"])}) == want:
            # 统一成“以 team_a 参数为主队”的视角输出
            if match_key(m["team_a"]) == ka:
                p_win, p_lose = m["p_a_win"], m["p_b_win"]
            else:
                p_win, p_lose = m["p_b_win"], m["p_a_win"]
            return {
                "method": "match_predictions",
                "team_a": canonical_team(team_a),
                "team_b": canonical_team(team_b),
                "home": canonical_team(team_a),
                "away": canonical_team(team_b),
                "p_a_win": p_win,
                "p_draw": m["p_draw"],
                "p_b_win": p_lose,
                "p_home": p_win,
                "p_away": p_lose,
                "probabilities": {"home": p_win, "draw": m["p_draw"], "away": p_lose},
                "lineage_id": "structural:steodose_composite",
                "information_family": "structural_ratings",
                "uses_market_data": False,
                "stage": m["stage"],
                "date": m["date"],
                "played": m["played"],
            }

    # 回退：评级均值 logistic（注意——此回退不建模平局）。
    rmap = {match_key(r["team"]): r for r in payload.get("ratings", [])}
    ra, rb = rmap.get(ka), rmap.get(kb)
    if not ra or not rb:
        missing = [t for t, r in ((team_a, ra), (team_b, rb)) if not r]
        raise SystemExit(f"未找到队伍评级：{missing}（请检查队名拼写或别名表）")

    def _avg(r):
        vals = [v for v in (r["elo"], r["kuleuven"], r["pele"]) if v is not None]
        return sum(vals) / len(vals) if vals else None

    avg_a, avg_b = _avg(ra), _avg(rb)
    p_a = 1.0 / (1.0 + 10 ** ((avg_b - avg_a) / 400.0))
    return {
        "method": "rating_logistic_fallback",
        "note": "回退法不建模平局，仅供应急；优先用 match_predictions。",
        "team_a": canonical_team(team_a),
        "team_b": canonical_team(team_b),
        "rating_a_avg": round(avg_a, 1),
        "rating_b_avg": round(avg_b, 1),
        "p_a_win_excl_draw": round(p_a, 4),
        "p_b_win_excl_draw": round(1 - p_a, 4),
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="抓取 steodose 独立模型评级与逐场概率（只读、独立）")
    parser.add_argument("--out", help="输出 JSON 到文件（默认打印到 stdout）")
    parser.add_argument("--timeout", type=float, default=20.0, help="每次请求超时秒数（默认 20）")
    parser.add_argument("--mirror-first", action="store_true", help="先走镜像（国内/受限网络）")
    parser.add_argument("--predict", nargs=2, metavar=("TEAM_A", "TEAM_B"), help="查/算单场对阵概率")
    parser.add_argument("--compact", action="store_true", help="紧凑 JSON（默认缩进 2）")
    args = parser.parse_args(argv)

    bases = ([*MIRROR_BASES, PRIMARY_BASE] if args.mirror_first
             else [PRIMARY_BASE, *MIRROR_BASES])

    try:
        payload = build_payload(bases, args.timeout)
    except RuntimeError as exc:
        print(f"[fetch_model_ratings] 抓取失败：{exc}", file=sys.stderr)
        return 2

    if args.predict:
        result = predict(payload, args.predict[0], args.predict[1])
        print(json.dumps(result, ensure_ascii=False, indent=None if args.compact else 2))
        return 0

    text = json.dumps(payload, ensure_ascii=False, indent=None if args.compact else 2)
    if args.out:
        with open(args.out, "w", encoding="utf-8") as fh:
            fh.write(text + "\n")
        print(f"[fetch_model_ratings] 已写入 {args.out}："
              f"{payload['counts']['ratings']} 队评级 / "
              f"{payload['counts']['matches']} 场（{payload['counts']['matches_upcoming']} 场未赛）",
              file=sys.stderr)
    else:
        print(text)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

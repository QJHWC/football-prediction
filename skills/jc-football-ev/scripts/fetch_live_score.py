#!/usr/bin/env python3
"""赛中实时比分 / 进球事件适配器（最快源优先）。

这是一个**独立只读脚本**，不接入主流程、不导入也不改动任何核心
`.py`（binance_* / score_* / analyze_* / monitor_* / daily_* 等），只新增本文件。
它的唯一职责：用**最快、可直连、零认证**的公共源，秒级~十几秒级拿到世界杯
赛中比分与"刚刚进球"信号，供赛中引擎武装"进球事件"策略。

数据源选型（2026-06-30 在 <YOUR_SERVER> 实测，已脱敏，详见
`references/live_score_sources.md`）：

  - 主源 ESPN  : https://site.api.espn.com/apis/site/v2/sports/soccer/<league>/scoreboard
      东京服务器 warm RTT 40~160ms，HTTP 200，无认证、无反爬；
      含比分 + 实时分钟（displayClock）+ **进球事件明细**（射手/分钟/类型/点球/乌龙）。
  - 备源 FotMob: https://www.fotmob.com/api/data/matches?date=YYYYMMDD
      warm RTT 33~490ms，HTTP 200，无需 x-mas 头；含比分 + 实时分钟（liveTime）；
      与 ESPN 不同公司，作真正独立兜底。board 不含射手，进球以"比分变化"判定。
  - 已拒绝 Sofascore: api.sofascore.com 在服务器上**恒 403**（Akamai TLS 指纹反爬），
      标准库 urllib 无法绕过（需 curl_cffi/curl-impersonate），故不纳入。

统一输出 schema（核心字段 + 调试元信息）：
  {
    "home", "away",                 # 队名（源站展示名）
    "home_score", "away_score",     # 整数比分
    "minute",                       # 实时分钟，如 "67'"（仅 live 有，pre/post 为 None）
    "status",                       # 归一状态: scheduled / live / halftime / finished / cancelled
    "last_event",                   # 最近进球事件 {type, minute, team, player, penalty, own_goal, shootout}
    # ---- 附加元信息 ----
    "source", "match_id", "status_detail",
    "home_pen", "away_pen",         # 点球大战比分（FotMob 提供；ESPN 取 shootoutScore）
    "kickoff", "fetched_at"
  }

用法：
  # 单次：查今天某场世界杯实时比分（队名匹配，主备自动切换）
  python3 fetch_live_score.py --match "France Sweden"
  python3 fetch_live_score.py --match France                 # 单队名也可
  python3 fetch_live_score.py --id 760490                    # 按 ESPN event id
  python3 fetch_live_score.py --list                         # 列出今天该联赛全部比赛

  # 轮询：盯一场比赛，比分变化即打印"⚽ 进球"告警（默认 12s）
  python3 fetch_live_score.py --match "France Sweden" --watch
  python3 fetch_live_score.py --match "France Sweden" --watch --interval 10 --until-final

  # 指定源 / 联赛 / 日期（联赛 slug 用 ESPN 写法，如 nor.1、bra.1）
  python3 fetch_live_score.py --source fotmob --watch -m "Simba"
  python3 fetch_live_score.py --league nor.1 --list
  python3 fetch_live_score.py --date 20260629 --match "Japan Brazil"

仅依赖 Python 标准库（>=3.9）。优先复用 `binance_common.get_json`；若该模块
不可导入，则回退到内置的等价 stdlib 实现，保证脚本始终可独立运行。
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import time
import unicodedata
from datetime import datetime, timezone

# --------------------------------------------------------------------------
# 复用 binance_common.get_json（同目录，纯标准库）。导入失败则回退本地实现，
# 既满足"复用 get_json"，又保证"纯标准库 + 独立可跑"。
# --------------------------------------------------------------------------
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
try:
    from binance_common import BinanceError, get_json  # type: ignore
except Exception:  # pragma: no cover - 仅在脱离项目时触发
    import urllib.error
    import urllib.request

    class BinanceError(RuntimeError):
        pass

    def get_json(url: str, timeout: int = 20, retries: int = 2, backoff: float = 0.8):
        req = urllib.request.Request(url, headers={"User-Agent": "jc-football-ev/2.0"})
        last_error: Exception | None = None
        for attempt in range(retries + 1):
            try:
                with urllib.request.urlopen(req, timeout=timeout) as response:
                    return json.load(response)
            except (OSError, urllib.error.URLError) as exc:
                last_error = exc
                if attempt < retries:
                    time.sleep(backoff * (attempt + 1))
        raise BinanceError(f"request failed after retries: {url}: {last_error}")


ESPN_BASE = "https://site.api.espn.com/apis/site/v2/sports/soccer"
FOTMOB_MATCHES = "https://www.fotmob.com/api/data/matches"
DEFAULT_LEAGUE = "fifa.world"   # 2026 世界杯
DEFAULT_INTERVAL = 12           # 轮询间隔（秒）；建议 10~15
DEFAULT_TIMEOUT = 10            # 每次请求超时（秒）

# 队名别名：把不同源/查询里的同队写法归一到同一匹配键。
# key 为归一化字符串（小写+去重音+去非字母数字），value 为规范展示名。
_ALIASES = {
    "ivorycoast": "Ivory Coast", "cotedivoire": "Ivory Coast", "civ": "Ivory Coast",
    "southkorea": "South Korea", "korearepublic": "South Korea", "korea": "South Korea",
    "drcongo": "DR Congo", "congodr": "DR Congo", "democraticrepublicofthecongo": "DR Congo",
    "usa": "USA", "unitedstates": "USA", "us": "USA",
    "turkey": "Turkey", "turkiye": "Turkey",
    "bosniaherzegovina": "Bosnia & Herzegovina", "bosniaandherzegovina": "Bosnia & Herzegovina",
    "capeverde": "Cape Verde", "caboverde": "Cape Verde",
    "curacao": "Curacao",
}


# --------------------------------------------------------------------------
# 小工具
# --------------------------------------------------------------------------
def _norm(name) -> str:
    """归一化：去重音、去非字母数字、小写。"""
    if not name:
        return ""
    nfkd = unicodedata.normalize("NFKD", str(name))
    ascii_only = "".join(c for c in nfkd if not unicodedata.combining(c))
    return "".join(c for c in ascii_only.lower() if c.isalnum())


def _ckey(name) -> str:
    """匹配键：先过别名表（吸收 Côte d'Ivoire / Ivory Coast 等），再归一化。"""
    return _norm(_ALIASES.get(_norm(name), name))


def _to_int(value):
    """尽量转 int；失败返回 None（比分缺失时不报错）。"""
    try:
        s = str(value).strip()
        return int(float(s)) if s != "" else None
    except (TypeError, ValueError):
        return None


def _clean_minute(text):
    """清掉 FotMob 分钟串里的 RTL 控制符/花体撇号噪声，如 "9\u200e\u2019\u200e" → "9'"。"""
    if text is None:
        return None
    s = str(text)
    for ch in ("\u2019", "\u2018", "\u02bc", "\u2032", "`"):  # 各种撇号 → ASCII '
        s = s.replace(ch, "'")
    s = "".join(ch for ch in s if ch == "'" or ch == "+" or ch.isalnum() or ch == " ")
    return s.strip() or None


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


# --------------------------------------------------------------------------
# ESPN 解析（主源）
# --------------------------------------------------------------------------
def _espn_status(stype: dict) -> str:
    state = (stype or {}).get("state")
    name = ((stype or {}).get("name") or "").upper()
    if state == "pre":
        return "scheduled"
    if state == "post":
        return "finished"
    if state == "in":
        return "halftime" if "HALFTIME" in name else "live"
    return state or "unknown"


def _parse_espn_event(ev: dict) -> dict:
    comp = (ev.get("competitions") or [{}])[0]
    competitors = comp.get("competitors") or []
    home = next((c for c in competitors if c.get("homeAway") == "home"), {})
    away = next((c for c in competitors if c.get("homeAway") == "away"), {})

    status_blk = ev.get("status") or comp.get("status") or {}
    stype = status_blk.get("type") or {}
    status = _espn_status(stype)
    minute = status_blk.get("displayClock") if status in ("live", "halftime") else None

    # team id → 缩写，用于把进球事件归到主/客队
    id2abbr = {}
    for c in competitors:
        team = c.get("team") or {}
        id2abbr[str(team.get("id"))] = team.get("abbreviation") or team.get("displayName")

    last_event = None
    goals = [d for d in (comp.get("details") or []) if d.get("scoringPlay")]
    if goals:
        g = goals[-1]
        athletes = g.get("athletesInvolved") or []
        last_event = {
            "type": (g.get("type") or {}).get("text"),
            "minute": (g.get("clock") or {}).get("displayValue"),
            "team": id2abbr.get(str((g.get("team") or {}).get("id"))),
            "player": athletes[0].get("displayName") if athletes else None,
            "penalty": bool(g.get("penaltyKick")),
            "own_goal": bool(g.get("ownGoal")),
            "shootout": bool(g.get("shootout")),
        }

    def _team_name(c):
        team = c.get("team") or {}
        return team.get("displayName") or team.get("shortDisplayName") or team.get("abbreviation")

    return {
        "home": _team_name(home),
        "away": _team_name(away),
        "home_score": _to_int(home.get("score")) or 0,
        "away_score": _to_int(away.get("score")) or 0,
        "minute": minute,
        "status": status,
        "last_event": last_event,
        "source": "espn",
        "match_id": ev.get("id"),
        "status_detail": stype.get("shortDetail") or stype.get("detail"),
        "home_pen": _to_int(home.get("shootoutScore")),
        "away_pen": _to_int(away.get("shootoutScore")),
        "kickoff": ev.get("date"),
        "fetched_at": _now_iso(),
    }


# --------------------------------------------------------------------------
# FotMob 解析（备源）
# --------------------------------------------------------------------------
def _parse_fotmob_match(m: dict, league_name: str | None = None) -> dict:
    st = m.get("status") or {}
    home = m.get("home") or {}
    away = m.get("away") or {}

    if st.get("cancelled"):
        status = "cancelled"
    elif st.get("finished"):
        status = "finished"
    elif st.get("started"):
        status = "live"
    else:
        status = "scheduled"

    live_time = st.get("liveTime")
    raw_minute = live_time.get("short") if isinstance(live_time, dict) else live_time
    minute = _clean_minute(raw_minute) if status == "live" else None

    if status == "live":
        detail = st.get("scoreStr")
    else:
        detail = (st.get("reason") or {}).get("short") or status

    return {
        "home": home.get("name") or home.get("longName"),
        "away": away.get("name") or away.get("longName"),
        "home_score": _to_int(home.get("score")) or 0,
        "away_score": _to_int(away.get("score")) or 0,
        "minute": minute,
        "status": status,
        "last_event": None,  # board 无射手；进球以比分变化判定（见 watch 模式）
        "source": "fotmob",
        "match_id": m.get("id"),
        "status_detail": detail,
        "home_pen": _to_int(home.get("penScore")),
        "away_pen": _to_int(away.get("penScore")),
        "kickoff": st.get("utcTime"),
        "fetched_at": _now_iso(),
    }


# --------------------------------------------------------------------------
# 取数（含主备故障切换）
# --------------------------------------------------------------------------
def fetch_espn(league: str, date: str | None, timeout: int) -> list[dict]:
    url = f"{ESPN_BASE}/{league}/scoreboard"
    if date:
        url += f"?dates={date}"
    data = get_json(url, timeout=timeout)
    return [_parse_espn_event(e) for e in (data.get("events") or [])]


def fetch_fotmob(date: str | None, wc_only: bool, timeout: int) -> list[dict]:
    day = date or datetime.now(timezone.utc).strftime("%Y%m%d")
    url = f"{FOTMOB_MATCHES}?date={day}"
    data = get_json(url, timeout=timeout)
    out: list[dict] = []
    for league in (data.get("leagues") or []):
        name = league.get("name", "")
        if wc_only and "world cup" not in name.lower():
            continue
        for m in (league.get("matches") or []):
            out.append(_parse_fotmob_match(m, name))
    return out


def get_matches(source: str, league: str, date: str | None, timeout: int):
    """按优先级取数，主源失败/空结果即切备源。返回 (matches, used_source, errors)。"""
    order = ["espn", "fotmob"] if source == "auto" else [source]
    errors: list[str] = []
    for src in order:
        try:
            if src == "espn":
                matches = fetch_espn(league, date, timeout)
            else:
                matches = fetch_fotmob(date, wc_only=(league == DEFAULT_LEAGUE), timeout=timeout)
            if matches:
                return matches, src, errors
            errors.append(f"{src}: 空结果（该日/该联赛无比赛）")
        except BinanceError as exc:
            errors.append(f"{src}: {exc}")
        except Exception as exc:  # noqa: BLE001 - 解析异常也要触发切源
            errors.append(f"{src}: 解析异常 {exc}")
    return [], None, errors


# --------------------------------------------------------------------------
# 匹配
# --------------------------------------------------------------------------
def match_filter(matches: list[dict], query: str | None, match_id) -> list[dict]:
    if match_id is not None:
        return [m for m in matches if str(m.get("match_id")) == str(match_id)]
    if not query:
        return matches
    tokens = [_ckey(t) for t in query.replace(",", " ").split() if _ckey(t)]
    if not tokens:
        return matches
    result = []
    for m in matches:
        names = (_ckey(m.get("home")), _ckey(m.get("away")))
        # 每个查询 token 都需出现在某一队名里（"France Sweden" 需两队都命中）
        if all(any(tok in n for n in names) for tok in tokens):
            result.append(m)
    return result


# --------------------------------------------------------------------------
# 输出
# --------------------------------------------------------------------------
def _score_line(m: dict, ts: str) -> str:
    tail = m.get("minute") or m.get("status_detail") or m.get("status")
    pen = ""
    if m.get("home_pen") is not None and m.get("away_pen") is not None:
        pen = f" (点球 {m['home_pen']}-{m['away_pen']})"
    return (f"[{ts}] {m.get('home')} {m.get('home_score')}-{m.get('away_score')} "
            f"{m.get('away')}{pen} | {m.get('status')} {tail} (src={m.get('source')})")


def _mkey(m: dict) -> str:
    return f"{_ckey(m.get('home'))}__{_ckey(m.get('away'))}"


def detect_goal(prev_score, m: dict):
    """以"比分变化"判定刚刚进球。

    prev_score: 上一轮该场 (home_score, away_score)，首轮为 None。
    返回进球事件 dict（含 team / minute / new_score，ESPN 还含 player/type）或 None。
    """
    cur = (m.get("home_score") or 0, m.get("away_score") or 0)
    if prev_score is None:
        return None
    ph, pa = prev_score
    if cur[0] + cur[1] <= ph + pa:
        return None  # 总进球数未增加（点球大战只变 penScore，不会误报）
    side = m.get("home") if cur[0] > ph else m.get("away")
    event = dict(m.get("last_event") or {})
    if not event:  # 备源(FotMob)无射手明细时，合成一个比分变化事件
        event = {"type": "Goal(比分变化)", "team": side, "minute": m.get("minute"), "player": None}
    event.setdefault("team", side)
    event["new_score"] = f"{cur[0]}-{cur[1]}"
    return event


def run_single(args) -> int:
    matches, used, errors = get_matches(args.source, args.league, args.date, args.timeout)
    if args.list:
        ts = datetime.now().strftime("%H:%M:%S")
        print(f"# {args.league} @ {args.date or 'today'} | source={used} | {len(matches)} 场", file=sys.stderr)
        for m in matches:
            print(_score_line(m, ts))
        if not matches:
            print(f"无比赛。errors={errors}", file=sys.stderr)
        return 0 if matches else 1

    targets = match_filter(matches, args.match, args.id)
    if not targets:
        print(json.dumps(
            {"error": "未匹配到比赛", "query": args.match or args.id,
             "source_used": used, "errors": errors, "available": [m.get("home") + " vs " + m.get("away") for m in matches]},
            ensure_ascii=False, indent=2))
        return 1

    payload = targets if (args.all or len(targets) > 1) else targets[0]
    print(json.dumps(payload, ensure_ascii=False, indent=None if args.compact else 2))
    return 0


def run_watch(args) -> int:
    prev: dict[str, tuple[int, int]] = {}
    polls = 0
    print(f"# watch start: query={args.match or args.id} league={args.league} "
          f"interval={args.interval}s source={args.source}", file=sys.stderr)
    try:
        while True:
            polls += 1
            ts = datetime.now().strftime("%H:%M:%S")
            matches, used, errors = get_matches(args.source, args.league, args.date, args.timeout)
            targets = match_filter(matches, args.match, args.id)

            if not targets:
                print(f"[{ts}] 未匹配到比赛（source={used} errors={errors}）", file=sys.stderr)
            for m in targets:
                key = _mkey(m)
                print(_score_line(m, ts))
                ev = detect_goal(prev.get(key), m)
                if ev:
                    who = f" {ev.get('player')}" if ev.get("player") else ""
                    print(f"  ⚽ 进球! {ev.get('team')}{who} {ev.get('minute') or ''} "
                          f"[{ev.get('type')}] → {ev.get('new_score')}")
                    print("  " + json.dumps(m, ensure_ascii=False))
                prev[key] = (m.get("home_score") or 0, m.get("away_score") or 0)

            if args.until_final and targets and all(
                    m.get("status") in ("finished", "cancelled") for m in targets):
                print(f"[{ts}] 比赛结束，停止轮询。")
                return 0
            if args.max_polls and polls >= args.max_polls:
                print(f"[{ts}] 达到 max-polls={args.max_polls}，停止。", file=sys.stderr)
                return 0
            time.sleep(args.interval)
    except KeyboardInterrupt:
        print("\n# watch interrupted by user", file=sys.stderr)
        return 0


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(
        description="赛中实时比分/进球事件适配器（ESPN 主源 + FotMob 备源，纯标准库）")
    p.add_argument("-m", "--match", help="队名或对阵，如 'France Sweden' / 'France'")
    p.add_argument("--id", help="按 match id 精确匹配（ESPN event id 或 FotMob id）")
    p.add_argument("--league", default=DEFAULT_LEAGUE,
                   help=f"ESPN 联赛 slug（默认 {DEFAULT_LEAGUE}=2026世界杯；如 nor.1/bra.1/usa.1）")
    p.add_argument("--date", help="YYYYMMDD（默认今天 UTC）")
    p.add_argument("--source", choices=["auto", "espn", "fotmob"], default="auto",
                   help="数据源（默认 auto=ESPN 主、FotMob 备，自动切换）")
    p.add_argument("--watch", action="store_true", help="轮询模式（比分变化即告警进球）")
    p.add_argument("--interval", type=int, default=DEFAULT_INTERVAL, help="轮询间隔秒（默认 12）")
    p.add_argument("--max-polls", type=int, help="最多轮询次数（用于冒烟/限时）")
    p.add_argument("--until-final", action="store_true", help="比赛结束后自动停止轮询")
    p.add_argument("--timeout", type=int, default=DEFAULT_TIMEOUT, help="单次请求超时秒（默认 10）")
    p.add_argument("--compact", action="store_true", help="单次模式输出紧凑 JSON")
    p.add_argument("--all", action="store_true", help="输出所有匹配到的比赛（而非第一场）")
    p.add_argument("--list", action="store_true", help="列出该联赛/日期全部比赛后退出")
    args = p.parse_args(argv)

    if args.watch:
        return run_watch(args)
    return run_single(args)


if __name__ == "__main__":
    raise SystemExit(main())

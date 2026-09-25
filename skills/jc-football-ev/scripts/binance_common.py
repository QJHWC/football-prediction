#!/usr/bin/env python3
"""Shared helpers for the Binance Prediction Markets scripts.

Stdlib-only. Provides .env loading, a minimal YAML subset parser, SAPI HMAC
signing, signed HTTP requests, wei conversion, and football market
classification. No secrets are ever logged or written to reports.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import http.client
import json
import os
import re
import time
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any
from urllib.error import HTTPError, URLError


WEI = 10 ** 18
DEFAULT_BASE_URL = "https://api.binance.com"
MARKET_LIST_PATH = "/sapi/v1/w3w/wallet/prediction/market/list"
GET_QUOTE_PATH = "/sapi/v1/w3w/wallet/prediction/trade/get-quote"
PLACE_ORDER_PATH = "/sapi/v1/w3w/wallet/prediction/trade/place-order-bundle"
# 撤单：官方 Batch Cancel Orders（POST，需 SAS）。参数用 cancelInfoList[i].orderId。
BATCH_CANCEL_PATH = "/sapi/v1/w3w/wallet/prediction/trade/batch-cancel"
POSITION_LIST_PATH = "/sapi/v1/w3w/wallet/prediction/position/list"


def skill_root() -> Path:
    return Path(__file__).resolve().parents[1]


# --------------------------------------------------------------------------
# .env loading
# --------------------------------------------------------------------------
def load_env(path: Path | None = None) -> dict[str, str]:
    """Load key=value pairs from a .env file, falling back to os.environ.

    Real process environment variables take precedence over file values.
    """
    env: dict[str, str] = {}
    env_path = path or (skill_root() / ".env")
    if env_path.exists():
        for raw in env_path.read_text(encoding="utf-8").splitlines():
            line = raw.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            key, _, value = line.partition("=")
            env[key.strip()] = value.strip().strip('"').strip("'")
    for key, value in os.environ.items():
        if key.startswith("BINANCE_"):
            env[key] = value
    return env


# --------------------------------------------------------------------------
# Minimal YAML subset parser (two-level maps + lists + scalars)
# --------------------------------------------------------------------------
def _coerce(value: str) -> Any:
    text = value.strip()
    if text == "" or text.startswith("#"):
        return None
    text = text.split("  #", 1)[0].strip()
    if text.startswith(('"', "'")) and text.endswith(('"', "'")) and len(text) >= 2:
        return text[1:-1]
    low = text.lower()
    if low in {"true", "false"}:
        return low == "true"
    if low in {"null", "none", "~"}:
        return None
    try:
        if re.fullmatch(r"-?\d+", text):
            return int(text)
        return float(text)
    except ValueError:
        return text


def load_policy(path: Path) -> dict[str, Any]:
    """Parse the auto_trade_policy.yaml subset used by this skill."""
    result: dict[str, Any] = {}
    current_key: str | None = None
    current_list_key: str | None = None
    for raw in path.read_text(encoding="utf-8").splitlines():
        if not raw.strip() or raw.lstrip().startswith("#"):
            continue
        indent = len(raw) - len(raw.lstrip(" "))
        stripped = raw.strip()
        if stripped.startswith("- "):
            if current_key and current_list_key:
                target = result[current_key]
                if not isinstance(target.get(current_list_key), list):
                    target[current_list_key] = []
                target[current_list_key].append(_coerce(stripped[2:]))
            continue
        key, _, value = stripped.partition(":")
        key = key.strip()
        value = value.strip()
        if indent == 0:
            if value == "":
                result[key] = {}
                current_key = key
                current_list_key = None
            else:
                result[key] = _coerce(value)
                current_key = None
                current_list_key = None
        else:
            if current_key is None:
                continue
            if value == "":
                result[current_key][key] = {}
                current_list_key = key
            else:
                result[current_key][key] = _coerce(value)
                current_list_key = None
    return result


# --------------------------------------------------------------------------
# wei conversion
# --------------------------------------------------------------------------
def usdt_to_wei(usdt: float) -> str:
    return str(int(round(usdt * WEI)))


def wei_to_usdt(wei: str | int | None) -> float:
    if wei in (None, ""):
        return 0.0
    try:
        return int(wei) / WEI
    except (TypeError, ValueError):
        return 0.0


def shares_to_wei(shares: float) -> str:
    """outcome 份额（shares）→ wei（18 位小数）。

    SELL 报价时 get-quote 的 amountIn 单位是“要卖出的份额 shares”（不是 USDT），
    份额也是 18 位小数代币，所以换算与 USDT 一致（×1e18），仅语义不同。
    """
    return str(int(round(shares * WEI)))


def wei_to_shares(wei: str | int | None) -> float:
    """wei → outcome 份额（18 位小数）。数值同 wei_to_usdt，仅语义不同。"""
    return wei_to_usdt(wei)


# --------------------------------------------------------------------------
# SAPI signing + signed requests
# --------------------------------------------------------------------------
class BinanceError(RuntimeError):
    pass


def sign(query_string: str, secret: str) -> str:
    return hmac.new(secret.encode("utf-8"), query_string.encode("utf-8"), hashlib.sha256).hexdigest()


def _asymmetric_sign(query_string: str, env: dict[str, str]) -> str:
    """Ed25519 / RSA signature (base64), for Binance asymmetric API keys."""
    key_path = env.get("BINANCE_PRIVATE_KEY_PATH", "")
    if not key_path:
        raise BinanceError("missing BINANCE_PRIVATE_KEY_PATH (.env not configured)")
    try:
        from cryptography.hazmat.primitives.serialization import load_pem_private_key
        from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
        from cryptography.hazmat.primitives.asymmetric import padding
        from cryptography.hazmat.primitives import hashes
    except ImportError as exc:
        raise BinanceError(
            "Ed25519/RSA 签名需要 cryptography 库：sudo apt install python3-cryptography 或 pip install cryptography"
        ) from exc
    passphrase = env.get("BINANCE_PRIVATE_KEY_PASSPHRASE") or None
    try:
        with open(key_path, "rb") as f:
            private_key = load_pem_private_key(f.read(), password=passphrase.encode() if passphrase else None)
    except (OSError, ValueError, TypeError) as exc:
        raise BinanceError(f"加载私钥失败 {key_path}: {exc}") from exc
    message = query_string.encode("utf-8")
    if isinstance(private_key, Ed25519PrivateKey):
        signature = private_key.sign(message)
    else:
        signature = private_key.sign(message, padding.PKCS1v15(), hashes.SHA256())
    return base64.b64encode(signature).decode("utf-8")


def _signed_query(params: dict[str, Any], env: dict[str, str], safe: str = "") -> str:
    payload = {k: v for k, v in params.items() if v is not None}
    payload["timestamp"] = int(time.time() * 1000)
    recv = env.get("BINANCE_RECV_WINDOW")
    if recv:
        payload["recvWindow"] = recv
    # safe 指定哪些字符不参与 percent-encode。batch-cancel 的键 cancelInfoList[i].orderId
    # 中的 [ ] . 必须保持原样，否则服务器对 raw 串验签会返回 -1022（官方 Known Issue）。
    # 默认 safe="" 与历史行为完全一致，BUY/SELL 报价、下单路径不受影响。
    query = urllib.parse.urlencode(payload, safe=safe)
    key_type = env.get("BINANCE_KEY_TYPE", "HMAC").upper()
    if key_type == "HMAC":
        secret = env.get("BINANCE_API_SECRET", "")
        if not secret:
            raise BinanceError("missing BINANCE_API_SECRET (.env not configured)")
        signature: str = sign(query, secret)
    elif key_type in {"ED25519", "RSA"}:
        signature = _asymmetric_sign(query, env)
    else:
        raise BinanceError(f"未知 BINANCE_KEY_TYPE={key_type}（应为 HMAC / ED25519 / RSA）")
    return f"{query}&signature={urllib.parse.quote_plus(signature)}"


def signed_request(
    method: str,
    path: str,
    params: dict[str, Any],
    env: dict[str, str],
    timeout: int = 20,
    extra_headers: dict[str, str] | None = None,
    safe: str = "",
) -> Any:
    """Perform a SIGNED Binance SAPI request and return parsed JSON.

    safe: 透传给 querystring 编码的免转义字符集（默认空＝原行为）。撤单端点需
    safe="[]." 让 cancelInfoList[i].orderId 的中括号原样参与签名/发送。
    """
    api_key = env.get("BINANCE_API_KEY", "")
    if not api_key:
        raise BinanceError("missing BINANCE_API_KEY (.env not configured)")
    base = env.get("BINANCE_BASE_URL", DEFAULT_BASE_URL).rstrip("/")
    query = _signed_query(params, env, safe=safe)
    url = f"{base}{path}?{query}"
    headers = {"X-MBX-APIKEY": api_key, "User-Agent": "jc-football-ev/2.0"}
    if extra_headers:
        headers.update(extra_headers)
    data = b"" if method.upper() == "POST" else None
    req = urllib.request.Request(url, data=data, headers=headers, method=method.upper())
    try:
        with urllib.request.urlopen(req, timeout=timeout) as response:
            return json.load(response)
    except HTTPError as exc:
        body = exc.read().decode("utf-8", "replace")
        raise BinanceError(f"HTTP {exc.code} on {path}: {body}") from exc
    except (OSError, URLError) as exc:
        raise BinanceError(f"request failed on {path}: {exc}") from exc


def sas_headers(env: dict[str, str]) -> dict[str, str]:
    """place-order-bundle / batch-cancel 需要的 SAS 授权头。

    未配置 BINANCE_SAS_TOKEN 时返回空 dict（只读端点不需要 SAS）。绝不回显 token 本身。
    """
    token = env.get("BINANCE_SAS_TOKEN")
    if not token:
        return {}
    header_name = env.get("BINANCE_SAS_HEADER", "X-SAS-Authorization")
    return {header_name: token}


def cancel_order(
    env: dict[str, str],
    order_ids: list[str] | str,
    *,
    dry_run: bool = True,
    timeout: int = 20,
) -> dict[str, Any]:
    """撤单封装：官方 Batch Cancel Orders（POST /.../trade/batch-cancel，需 SAS）。

    端点已在官方文档确认存在（非臆测）：
      - 参数：walletAddress、walletId、cancelInfoList[i].orderId（i 从 0 起）。
      - 返回：{"canceled": [...], "failed": [{"orderId","reason"}]}。

    安全默认 dry_run=True：只构造并返回“将要发送的请求预览”，绝不发起任何网络请求，
    因此不会真实撤掉任何挂单。真实撤单必须显式传 dry_run=False（且账户已开通 SAS）。

    官方 Known Issue（2026-06-16 Change Log）：主流 HTTP 库会把键里的 [ ] 自动
    percent-encode（cancelInfoList%5B0%5D...），而服务器对“未编码的 raw 串”验签，导致
    -1022 Signature for this request is not valid。这里真实路径按官方推荐用 stdlib
    http.client 直接发送“原始 body”（中括号保持原样），与签名串完全一致，规避 -1022。
    """
    ids = [order_ids] if isinstance(order_ids, str) else list(order_ids)
    ids = [str(x).strip() for x in ids if str(x).strip()]
    if not ids:
        raise BinanceError("cancel_order: 至少需要一个 order_id")

    wallet_address = str(env.get("BINANCE_PREDICTION_WALLET_ADDRESS", ""))
    wallet_id = str(env.get("BINANCE_PREDICTION_WALLET_ID", ""))
    params: dict[str, Any] = {"walletAddress": wallet_address, "walletId": wallet_id}
    for i, oid in enumerate(ids):
        params[f"cancelInfoList[{i}].orderId"] = oid

    if dry_run:
        # 预览：展示请求结构与 SAS 是否就绪，但不发送、不签名、不回显任何密钥。
        return {
            "dry_run": True,
            "note": "未发送任何请求；需显式 dry_run=False 才会真实撤单（需 SAS）。",
            "method": "POST",
            "path": BATCH_CANCEL_PATH,
            "order_ids": ids,
            "param_keys": list(params.keys()),
            "wallet_address_configured": bool(wallet_address),
            "wallet_id_configured": bool(wallet_id),
            "sas_configured": bool(env.get("BINANCE_SAS_TOKEN")),
        }

    if not wallet_address:
        raise BinanceError("missing BINANCE_PREDICTION_WALLET_ADDRESS (.env not configured)")
    if not wallet_id:
        raise BinanceError("missing BINANCE_PREDICTION_WALLET_ID (.env not configured)")
    api_key = env.get("BINANCE_API_KEY", "")
    if not api_key:
        raise BinanceError("missing BINANCE_API_KEY (.env not configured)")

    # safe="[]." → cancelInfoList[i].orderId 的中括号/点原样参与签名与发送。
    body = _signed_query(params, env, safe="[].")
    headers = {
        "X-MBX-APIKEY": api_key,
        "Content-Type": "application/x-www-form-urlencoded",
        "User-Agent": "jc-football-ev/2.0",
    }
    headers.update(sas_headers(env))

    base = env.get("BINANCE_BASE_URL", DEFAULT_BASE_URL)
    host = urllib.parse.urlsplit(base).netloc or "api.binance.com"
    conn = http.client.HTTPSConnection(host, timeout=timeout)
    try:
        conn.request("POST", BATCH_CANCEL_PATH, body=body, headers=headers)
        resp = conn.getresponse()
        raw = resp.read().decode("utf-8", "replace")
        if resp.status >= 400:
            raise BinanceError(f"HTTP {resp.status} on {BATCH_CANCEL_PATH}: {raw}")
        return json.loads(raw) if raw else {}
    except OSError as exc:
        raise BinanceError(f"request failed on {BATCH_CANCEL_PATH}: {exc}") from exc
    finally:
        conn.close()


def get_json(url: str, timeout: int = 20, retries: int = 2, backoff: float = 0.8) -> Any:
    """Unauthenticated GET with retries (used for Polymarket data-api)."""
    req = urllib.request.Request(url, headers={"User-Agent": "jc-football-ev/2.0"})
    last_error: Exception | None = None
    for attempt in range(retries + 1):
        try:
            with urllib.request.urlopen(req, timeout=timeout) as response:
                return json.load(response)
        except (OSError, URLError) as exc:
            last_error = exc
            if attempt < retries:
                time.sleep(backoff * (attempt + 1))
    raise BinanceError(f"request failed after retries: {url}: {last_error}")


# --------------------------------------------------------------------------
# Football market classification
# --------------------------------------------------------------------------
def classify_market(*texts: str) -> str:
    blob = " ".join(t or "" for t in texts).lower()
    if any(term in blob for term in (
        "first goalscorer", "anytime goalscorer", "player to score",
        "player shots", "shots on target", "player card", "player assist",
    )):
        return "player_props"
    if any(term in blob for term in ("next goal", "score the next goal")):
        return "next_goal"
    if any(term in blob for term in (
        "first team to score", "first to score", "score first", "opening goal",
    )):
        return "first_to_score"
    is_half = any(term in blob for term in (
        "halftime", "half time", "1st half", "first half",
        "leading at halftime", "ht result",
    ))
    if is_half and any(term in blob for term in (
        "full time", "full-time", "half/full", "ht/ft",
    )):
        return "half_full"
    if is_half and any(term in blob for term in (
        "o/u", "over/under", "over ", "under ", "total",
    )):
        return "halftime_total"
    if is_half:
        return "halftime_moneyline"
    if "corner" in blob:
        return "corners"
    if any(term in blob for term in (
        "go to extra time", "enter extra time", "extra time played",
        "after extra time", "aet",
    )):
        return "extra_time"
    if "to advance" in blob or "qualify" in blob or "advance" in blob:
        return "team_to_advance"
    if "penalt" in blob or "shootout" in blob:
        return "penalty"
    if "exact score" in blob or re.search(r"\b\d\s*[:\-]\s*\d\b", blob):
        return "exact_score"
    if "both teams to score" in blob or "btts" in blob:
        return "btts"
    if "o/u" in blob or "over/under" in blob or "over " in blob or "under " in blob or "total" in blob:
        return "total"
    if "spread" in blob or "handicap" in blob or re.search(r"(?<!\d)[-+]\d+(\.\d+)?(?!\d)", blob):
        return "spread"
    if "moneyline" in blob or "match winner" in blob or "to win" in blob or " win" in blob or re.search(r"\bvs\.?\b", blob):
        return "moneyline"
    return "other"


def extract_market_line(*texts: str) -> float | None:
    """Extract an explicit goal/corner/handicap line; never invent a default."""
    blob = " ".join(t or "" for t in texts).lower().replace("−", "-")
    patterns = (
        r"(?:o/u|over/under|total|corners?)\s*[:=]?\s*(-?\d+(?:\.\d+)?)",
        r"\b(?:over|under)\s*(-?\d+(?:\.\d+)?)",
        r"(?:spread|handicap|line)\s*[:=]?\s*([+-]?\d+(?:\.\d+)?)",
        r"(?<!\d)([+-]\d+(?:\.\d+)?)(?!\d)",
    )
    for pattern in patterns:
        match = re.search(pattern, blob)
        if match:
            try:
                return float(match.group(1))
            except ValueError:
                return None
    return None


def market_semantics(*texts: str) -> dict[str, Any]:
    """Return normalized family/period/settlement metadata.

    Unknown or product-specific semantics remain explicit instead of being
    coerced into a 90-minute moneyline.
    """
    family = classify_market(*texts)
    line = extract_market_line(*texts)
    definitions: dict[str, tuple[str, str]] = {
        "moneyline": ("full_time", "90分钟含伤停补时，不含加时和点球"),
        "exact_score": ("full_time", "90分钟含伤停补时的正确比分"),
        "total": ("full_time", "90分钟含伤停补时的总进球；按明确盘口线结算"),
        "spread": ("full_time", "90分钟含伤停补时的让球结果；按明确盘口线结算"),
        "btts": ("full_time", "90分钟含伤停补时双方是否均进球"),
        "halftime_moneyline": ("first_half", "上半场含上半场伤停补时"),
        "halftime_total": ("first_half", "上半场含伤停补时的总进球；按明确盘口线结算"),
        "half_full": ("half_and_full_time", "上半场结果与90分钟结果组合"),
        "corners": ("full_time", "全场角球；按市场明确盘口线与官方结算规则"),
        "first_to_score": ("full_time", "90分钟内首个进球队伍或全场无进球"),
        "team_to_advance": ("including_extra_time_and_penalties", "最终晋级，含加时和点球"),
        "extra_time": ("knockout", "是否进入/进行加时；以原市场规则为准"),
        "penalty": ("knockout", "是否进入点球大战；以原市场规则为准"),
        "next_goal": ("in_play", "下一进球事件；以原市场规则为准"),
        "player_props": ("market_defined", "球员专项；球员、统计口径、时段均以原市场规则为准"),
        "other": ("market_defined", "语义未可靠识别；不得推荐"),
    }
    period, settlement_scope = definitions[family]
    line_required = family in {"total", "spread", "halftime_total", "corners"}
    return {
        "family_id": family,
        "period": period,
        "settlement_scope": settlement_scope,
        "line": line,
        "semantic_status": "ambiguous" if family == "other" or (line_required and line is None) else "verified",
    }


# --------------------------------------------------------------------------
# Snapshot path helpers
# --------------------------------------------------------------------------
def slug(text: str) -> str:
    return re.sub(r"[^a-z0-9]+", "_", text.lower()).strip("_") or "match"


def snapshot_dir(base: Path, kind: str, match: str) -> Path:
    path = base / kind / slug(match)
    path.mkdir(parents=True, exist_ok=True)
    return path


def now_ms() -> int:
    return int(time.time() * 1000)


def md_table(headers: list[str], rows: list[list[Any]]) -> str:
    lines = ["| " + " | ".join(headers) + " |", "| " + " | ".join(["---"] * len(headers)) + " |"]
    for row in rows:
        lines.append("| " + " | ".join(str(cell) for cell in row) + " |")
    return "\n".join(lines)


# --------------------------------------------------------------------------
# 英中队名翻译（用于推送标题中文化）
# 覆盖 2026 世界杯 48 支参赛队 + 常见队名变体。未命中保留原英文。
# --------------------------------------------------------------------------
TEAM_CN: dict[str, str] = {
    # A 组
    "mexico": "墨西哥", "canada": "加拿大", "south africa": "南非", "rsa": "南非",
    # B 组及主流强队
    "united states": "美国", "usa": "美国", "us": "美国",
    "argentina": "阿根廷", "brazil": "巴西", "france": "法国", "spain": "西班牙",
    "england": "英格兰", "germany": "德国", "portugal": "葡萄牙", "netherlands": "荷兰",
    "belgium": "比利时", "italy": "意大利", "uruguay": "乌拉圭", "colombia": "哥伦比亚",
    # 非洲
    "morocco": "摩洛哥", "senegal": "塞内加尔", "egypt": "埃及", "tunisia": "突尼斯",
    "algeria": "阿尔及利亚", "cote d'ivoire": "科特迪瓦", "cote d ivoire": "科特迪瓦",
    "cote ivoire": "科特迪瓦", "cote": "科特迪瓦", "ivory coast": "科特迪瓦", "civ": "科特迪瓦",
    "ghana": "加纳", "nigeria": "尼日利亚", "cameroon": "喀麦隆", "cape verde": "佛得角", "cabo verde": "佛得角",
    # 亚洲
    "japan": "日本", "south korea": "韩国", "korea republic": "韩国", "korea": "韩国",
    "australia": "澳大利亚", "iran": "伊朗", "saudi arabia": "沙特阿拉伯",
    "qatar": "卡塔尔", "uzbekistan": "乌兹别克斯坦", "iraq": "伊拉克", "jordan": "约旦",
    # 欧洲
    "switzerland": "瑞士", "sweden": "瑞典", "norway": "挪威", "denmark": "丹麦",
    "norw": "挪威",
    "croatia": "克罗地亚", "serbia": "塞尔维亚", "austria": "奥地利", "poland": "波兰",
    "scotland": "苏格兰", "wales": "威尔士", "ukraine": "乌克兰", "turkiye": "土耳其",
    "turkey": "土耳其", "bosnia and herzegovina": "波黑", "bosnia-herzegovina": "波黑", "bih": "波黑",
    # 美洲其他
    "ecuador": "厄瓜多尔", "peru": "秘鲁", "chile": "智利", "paraguay": "巴拉圭",
    "panama": "巴拿马", "haiti": "海地",
    # 大洋洲
    "new zealand": "新西兰",
    # 其他
    "dr congo": "刚果（金）", "democratic republic of congo": "刚果（金）",
    "congo": "刚果（金）", "cdr": "刚果（金）", "curacao": "库拉索", "curaçao": "库拉索",
}

TEXT_CN_PATTERNS: list[tuple[str, str]] = [
    ("Côte d'Ivoire", "科特迪瓦"),
    ("Côte d’Ivoire", "科特迪瓦"),
    ("Côte d'Ivoir", "科特迪瓦"),
    ("Côte d’Ivoir", "科特迪瓦"),
    ("Côte d'I", "科特迪瓦"),
    ("Côte d’I", "科特迪瓦"),
    ("Cote d'Ivoire", "科特迪瓦"),
    ("Cote d'Ivoir", "科特迪瓦"),
    ("Cote Ivoire", "科特迪瓦"),
    ("Ivory Coast", "科特迪瓦"),
    ("Bosnia and Herzegovina", "波黑"),
    ("Bosnia Herzegovina", "波黑"),
    ("United States", "美国"),
    ("DR Congo", "刚果（金）"),
    ("Democratic Republic of Congo", "刚果（金）"),
    ("Polymarket", "预测市场"),
    ("Both Teams to Score", "双方进球"),
    ("Double Chance", "双重机会"),
    ("O/U", "大小球"),
    ("moneyline", "胜平负"),
    ("spread", "让球"),
    ("handicap", "让球"),
    ("total", "大小球"),
    ("MARKET", "市价"),
    ("BUY", "买入"),
    ("SELL", "卖出"),
    ("Draw", "平局"),
    ("Under", "小球"),
    ("Over", "大球"),
    ("Halftime Result", "半场结果"),
    ("More Markets", "更多盘口"),
    ("score", "评分"),
    ("price", "价格"),
    ("Yes", "是"),
    ("No", "否"),
]

CODE_CN: dict[str, str] = {
    "CIV": "科特迪瓦",
    "NOR": "挪威",
    "FRA": "法国",
    "SWE": "瑞典",
    "MEX": "墨西哥",
    "ECU": "厄瓜多尔",
    "USA": "美国",
    "US": "美国",
    "BIH": "波黑",
    "ENG": "英格兰",
    "CDR": "刚果（金）",
    "BEL": "比利时",
    "SEN": "塞内加尔",
}


def _team_key(name: str) -> str:
    """规范化队名为查表 key：去音调、统一引号、小写。"""
    import unicodedata as _ud

    s = _ud.normalize("NFKD", name or "")
    s = "".join(c for c in s if not _ud.combining(c))
    s = s.replace("’", "'").replace("`", "'")
    return s.strip().lower().rstrip(".")


def translate_team(name: str) -> str:
    """单个队名英→中翻译，未命中返回原值。"""
    if not name:
        return name
    return TEAM_CN.get(_team_key(name), name.strip())


def translate_match_title(title: str) -> str:
    """把 'Foo vs. Bar' / 'Foo vs Bar' 这种 Polymarket 赛事 title 整体中文化。"""
    if not title:
        return title
    import re as _re

    # 同时支持 vs. / vs / 一个空格
    m = _re.match(r"^(.+?)\s+vs\.?\s+(.+?)\s*$", title.strip(), _re.IGNORECASE)
    if not m:
        return title
    raw_home, raw_away = m.group(1).strip(), m.group(2).strip()
    home = translate_team(raw_home)
    away = translate_team(raw_away)
    if home == raw_home and away == raw_away:
        return title
    return f"{home} vs. {away}"


def translate_text(text: Any) -> str:
    """Best-effort Chinese localization for push cards and concise logs."""
    if text is None:
        return ""
    out = str(text)

    # Match titles first, otherwise later word-level replacements may split them.
    out = re.sub(
        r"([A-Za-zÀ-ÿ'’`.\- ]+?)\s+vs\.?\s+([A-Za-zÀ-ÿ'’`.\- ]+)",
        lambda m: translate_match_title(m.group(0)),
        out,
        flags=re.IGNORECASE,
    )
    def _short_match_repl(match: re.Match[str]) -> str:
        a_raw, b_raw = match.group(1), match.group(2)
        a, b = translate_team(a_raw), translate_team(b_raw)
        if a != a_raw or b != b_raw:
            return f"{a} vs. {b}"
        return match.group(0)

    # Fallback for simple "Cote Norway" / "Côte d'Ivoire Norw" / "CIV NOR" titles.
    short_team = r"Côte d'Ivoire|Côte d’Ivoire|Côte d'Ivoir|Côte d’Ivoir|Cote(?: d'Ivoire| d'Ivoir| Ivoire)?|Ivory Coast|Norway|Norw|France|Sweden|Mexico|Ecuador|United States|Bosnia(?: and Herzegovina)?|England|DR Congo|Belgium|Senegal|CIV|FRA|SWE|NOR|MEX|ECU|USA|BIH|ENG|CDR|BEL|SEN"
    out = re.sub(rf"\b({short_team})\s+({short_team})\b", _short_match_repl, out, flags=re.IGNORECASE)
    for src, dst in sorted(TEXT_CN_PATTERNS, key=lambda item: len(item[0]), reverse=True):
        out = re.sub(rf"\b{re.escape(src)}\b", dst, out, flags=re.IGNORECASE)
    for src, dst in sorted(TEAM_CN.items(), key=lambda item: len(item[0]), reverse=True):
        # Avoid translating the English pronoun "us"; uppercase US is handled by CODE_CN.
        if src == "us":
            continue
        out = re.sub(rf"(?<![A-Za-zÀ-ÿ]){re.escape(src)}(?![A-Za-zÀ-ÿ])", dst, out, flags=re.IGNORECASE)
    for src, dst in sorted(CODE_CN.items(), key=lambda item: len(item[0]), reverse=True):
        out = re.sub(rf"\b{re.escape(src)}\b", dst, out)
    out = re.sub(r"(\])(?=[\u4e00-\u9fffA-Za-z])", r"\1 ", out)
    return out

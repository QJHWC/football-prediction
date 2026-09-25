#!/usr/bin/env python3
"""Multi-channel push notifications (Feishu / Telegram / ServerChan).

Stdlib-only. Reads channel config from .env and sends a title+text message to
every enabled channel. Failures never raise into the caller (monitoring and
trading must keep running); they print a warning and continue.

Enable channels via NOTIFY_CHANNELS (comma-separated), e.g.:
  NOTIFY_CHANNELS=feishu,telegram,serverchan

Per-event toggle via NOTIFY_EVENTS (comma-separated), e.g.:
  NOTIFY_EVENTS=abnormal,plan,confirm,order
If NOTIFY_EVENTS is unset, all event types are sent.
"""

from __future__ import annotations

import argparse
import base64
import hashlib
import hmac
import json
import re
import sys
import time
import urllib.request
from pathlib import Path
from typing import Any
from urllib.error import URLError

from binance_common import load_env, skill_root, translate_text


def _env(path: Path | None = None) -> dict[str, str]:
    """Load .env but include all keys (not just BINANCE_*)."""
    env = dict(load_env(path))
    env_path = path or (skill_root() / ".env")
    if env_path.exists():
        for raw in env_path.read_text(encoding="utf-8").splitlines():
            line = raw.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            key, _, value = line.partition("=")
            env[key.strip()] = value.strip().strip('"').strip("'")
    import os

    for key, value in os.environ.items():
        if key.startswith(("NOTIFY_", "FEISHU_", "TELEGRAM_", "SERVERCHAN_", "BAILU_", "LLM_")):
            env[key] = value
    return env


def _post(url: str, payload: dict[str, Any], headers: dict[str, str] | None = None, timeout: int = 15) -> tuple[bool, str]:
    data = json.dumps(payload).encode("utf-8")
    req = urllib.request.Request(url, data=data, headers={"Content-Type": "application/json", **(headers or {})}, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return True, resp.read().decode("utf-8", "replace")[:300]
    except (OSError, URLError) as exc:
        return False, str(exc)


def _feishu(env: dict[str, str], title: str, text: str) -> tuple[bool, str]:
    webhook = env.get("FEISHU_WEBHOOK", "")
    if not webhook:
        return False, "no FEISHU_WEBHOOK"
    payload: dict[str, Any] = {"msg_type": "text", "content": {"text": f"{title}\n{text}"}}
    secret = env.get("FEISHU_SECRET")
    if secret:
        ts = str(int(time.time()))
        string_to_sign = f"{ts}\n{secret}"
        sign = base64.b64encode(hmac.new(string_to_sign.encode("utf-8"), digestmod=hashlib.sha256).digest()).decode("utf-8")
        payload["timestamp"] = ts
        payload["sign"] = sign
    return _post(webhook, payload)


def _telegram(env: dict[str, str], title: str, text: str) -> tuple[bool, str]:
    token = env.get("TELEGRAM_BOT_TOKEN", "")
    chat_id = env.get("TELEGRAM_CHAT_ID", "")
    if not token or not chat_id:
        return False, "no TELEGRAM_BOT_TOKEN/CHAT_ID"
    url = f"https://api.telegram.org/bot{token}/sendMessage"
    return _post(url, {"chat_id": chat_id, "text": f"{title}\n{text}"})


def _serverchan(env: dict[str, str], title: str, text: str) -> tuple[bool, str]:
    key = env.get("SERVERCHAN_KEY", "")
    if not key:
        return False, "no SERVERCHAN_KEY"
    url = f"https://sctapi.ftqq.com/{key}.send"
    return _post(url, {"title": title, "desp": text})



def _feishu_card(env, title, text, fields=None, summary=None, header_color="blue"):
    """飞书 interactive card 富文本。fields=[(label, value)], summary=纯文本结尾。"""
    webhook = env.get("FEISHU_WEBHOOK", "")
    if not webhook:
        return False, "no FEISHU_WEBHOOK"
    elements = []
    if text:
        elements.append({"tag": "div", "text": {"tag": "lark_md", "content": text}})
    if fields:
        grid = []
        for label, value in fields:
            grid.append({"is_short": True, "text": {"tag": "lark_md", "content": f"**{label}**\n{value}"}})
        if elements:
            elements.append({"tag": "hr"})
        elements.append({"tag": "div", "fields": grid})
    if summary:
        if elements:
            elements.append({"tag": "hr"})
        elements.append({"tag": "div", "text": {"tag": "plain_text", "content": summary}})
    payload = {
        "msg_type": "interactive",
        "card": {
            "config": {"wide_screen_mode": True},
            "header": {
                "title": {"tag": "plain_text", "content": title[:100]},
                "template": header_color,
            },
            "elements": elements,
        },
    }
    secret = env.get("FEISHU_SECRET")
    if secret:
        import base64, hmac, hashlib, time as _t
        ts = str(int(_t.time()))
        sign = base64.b64encode(hmac.new(f"{ts}\n{secret}".encode("utf-8"), digestmod=hashlib.sha256).digest()).decode("utf-8")
        payload["timestamp"] = ts
        payload["sign"] = sign
    return _post(webhook, payload)


CHANNELS = {"feishu": _feishu, "telegram": _telegram, "serverchan": _serverchan}


_ALLOWED_ENGLISH_TOKENS = {
    "api", "auto", "auto_guarded", "binance", "chain", "confirm", "ev", "fee", "id",
    "fok", "gtc", "json", "llm", "monitor_only", "mpc", "orderid", "paper", "polymarket", "quoteid",
    "real_money_enabled", "sas", "sl", "slippage", "token", "tp", "usdt", "utc",
    "wallet",
}


def _needs_llm_translation(text: str) -> bool:
    """Return True only for human-facing English leftovers, not technical units."""
    # Wallet labels/nicknames in brackets are identifiers, not text to translate.
    scan = re.sub(r"\[[A-Za-z0-9_.:-]{3,}\]", "", text or "")
    for token in re.findall(r"[A-Za-zÀ-ÿ][A-Za-zÀ-ÿ'’._-]{2,}", scan):
        if token.lower() not in _ALLOWED_ENGLISH_TOKENS:
            return True
    return False


def _translation_cache_path() -> Path:
    path = skill_root() / "data" / "translation_cache.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    return path


def _load_translation_cache() -> dict[str, str]:
    try:
        return json.loads(_translation_cache_path().read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}


def _save_translation_cache(cache: dict[str, str]) -> None:
    try:
        path = _translation_cache_path()
        import os

        tmp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
        tmp.write_text(json.dumps(cache, ensure_ascii=False, indent=2, sort_keys=True), encoding="utf-8")
        tmp.replace(path)
    except OSError:
        pass


def _llm_translate(text: str, env: dict[str, str]) -> str | None:
    """Cached short LLM translation fallback for notification fragments."""
    if env.get("LLM_TRANSLATE_ENABLED", env.get("LLM_ENABLED", "true")).lower() not in {"true", "1", "yes"}:
        return None
    api_key = env.get("BAILU_API_KEY", "")
    if not api_key:
        return None

    key = hashlib.sha256(text.encode("utf-8")).hexdigest()
    cache = _load_translation_cache()
    cached = cache.get(key)
    if cached:
        return cached

    base_url = env.get("BAILU_BASE_URL", "https://bailucode.com/openapi/v1").rstrip("/")
    model = env.get("BAILU_MODEL", "bailu-apex-25b")
    try:
        timeout = float(env.get("LLM_TRANSLATE_TIMEOUT_SECONDS", "4") or 4)
    except ValueError:
        print("notify warning: LLM_TRANSLATE_TIMEOUT_SECONDS 无效，使用 4 秒", file=sys.stderr)
        timeout = 4.0
    body = {
        "model": model,
        "messages": [
            {
                "role": "system",
                "content": (
                    "你是交易通知卡片翻译器。把输入翻译成简体中文；只输出翻译结果。"
                    "保留数字、金额、日期、赔率、token/id、换行和原有符号；不要解释，不要新增建议。"
                ),
            },
            {"role": "user", "content": text},
        ],
        "temperature": 0,
        "max_tokens": 180,
        "stream": False,
    }
    req = urllib.request.Request(
        f"{base_url}/chat/completions",
        data=json.dumps(body).encode("utf-8"),
        headers={"Content-Type": "application/json", "Authorization": f"Bearer {api_key}", "User-Agent": "jc-football-ev/2.0"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as response:
            payload = json.load(response)
        translated = payload["choices"][0]["message"]["content"].strip().strip('"').strip("'")
    except Exception as exc:  # noqa: BLE001 - notification fallback must never block callers
        print(f"notify warning: LLM 翻译降级: {exc}", file=sys.stderr)
        return None
    if not translated or len(translated) > max(300, len(text) * 4):
        return None
    cache[key] = translated
    _save_translation_cache(cache)
    return translated


def _localize(text: Any, env: dict[str, str]) -> str:
    try:
        localized = translate_text(text)
        if _needs_llm_translation(localized):
            localized = _llm_translate(localized, env) or localized
        return localized
    except Exception as exc:  # noqa: BLE001 - notification translation must never break callers
        print(f"notify warning: 翻译降级: {exc}", file=sys.stderr)
        return "" if text is None else str(text)


def _normalize_card_field(field: Any) -> tuple[Any, Any]:
    if isinstance(field, dict):
        return field.get("label", ""), field.get("value", "")
    try:
        label, value = field
        return label, value
    except Exception:  # noqa: BLE001
        return "", field


def _text_with_card_fallback(text: str, card_fields=None, card_summary=None) -> str:
    parts = [text] if text else []
    if card_fields:
        for label, value in card_fields:
            parts.append(f"{label}\n{value}")
    if card_summary:
        parts.append(str(card_summary))
    return "\n\n".join(parts)


def notify(title: str, text: str, event_type: str = "", env: dict[str, str] | None = None, card_fields=None, card_summary=None, card_color: str = "blue") -> None:
    """Send title+text to every enabled channel. Never raises."""
    env = env if env is not None else _env()
    enabled = [c.strip() for c in env.get("NOTIFY_CHANNELS", "").split(",") if c.strip()]
    if not enabled:
        return
    allowed_events = [e.strip() for e in env.get("NOTIFY_EVENTS", "").split(",") if e.strip()]
    if event_type and allowed_events and event_type not in allowed_events:
        return
    title = _localize(title, env)
    text = _localize(text, env)
    if card_fields is not None:
        card_fields = [(_localize(label, env), _localize(value, env)) for label, value in (_normalize_card_field(f) for f in card_fields)]
    if card_summary is not None:
        card_summary = _localize(card_summary, env)
    use_card = (card_fields is not None or card_summary is not None)
    fallback_text = _text_with_card_fallback(text, card_fields, card_summary) if use_card else text
    for name in enabled:
        try:
            if name == "feishu" and use_card:
                ok, detail = _feishu_card(env, title, text, fields=card_fields, summary=card_summary, header_color=card_color)
            else:
                sender = CHANNELS.get(name)
                if not sender:
                    print(f"notify warning: unknown channel '{name}'", file=sys.stderr)
                    continue
                ok, detail = sender(env, title, fallback_text)
            if not ok:
                print(f"notify warning: {name} 推送失败: {detail}", file=sys.stderr)
        except Exception as exc:  # noqa: BLE001 - notifications must never break callers
            print(f"notify warning: {name} 异常: {exc}", file=sys.stderr)


def main() -> int:
    parser = argparse.ArgumentParser(description="Send a test push notification.")
    parser.add_argument("--title", default="jc-football-ev 测试推送")
    parser.add_argument("--text", default="如果你收到这条，说明推送渠道已打通。")
    parser.add_argument("--event", default="")
    parser.add_argument("--env", type=Path, default=None)
    args = parser.parse_args()

    env = _env(args.env)
    enabled = [c.strip() for c in env.get("NOTIFY_CHANNELS", "").split(",") if c.strip()]
    if not enabled:
        print("未配置 NOTIFY_CHANNELS，推送被跳过。请在 .env 配置后重试。")
        return 0
    print(f"启用渠道：{', '.join(enabled)}")
    notify(args.title, args.text, args.event, env)
    print("已尝试推送（失败渠道见上方 warning）。")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

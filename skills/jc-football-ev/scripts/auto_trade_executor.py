#!/usr/bin/env python3
"""Server-side auto trade executor.

This daemon is the missing glue between signal generation and
``binance_place_order.py``.  It watches two server-side artifact streams:

1. Prematch plans: ``reports/trade_plans/latest.json``.
2. In-play intents: ``data/inplay_intents/*.jsonl`` from ``monitor_inplay.py``.

Safety model:

- ``monitor_only``: never quote/order.
- ``paper``: call ``binance_place_order.py --dry-run`` and record paper fills.
- ``confirm``: blocked in daemon mode; use interactive ``binance_place_order.py``.
- ``auto_restricted``: daemon can keep de-risk/sell tooling alive, but BUY
  artifacts are monitored/blocked and never placed.
- ``auto_guarded``: real BUY execution requires BOTH:
  policy ``trade_mode=auto_guarded``, ``executor.real_money_enabled=true``,
  ``--allow-real`` and ``AUTO_TRADE_ALLOW_REAL=1`` in ``.env``/environment.
- In-play real execution additionally requires BOTH:
  live policy ``trade_mode_in_play=auto_guarded``, ``--allow-real-inplay`` and
  ``AUTO_TRADE_ALLOW_INPLAY_REAL=1``.

The script is idempotent: processed plan hashes and intent line hashes are kept
in ``data/auto_trade_executor_state.json``.  On first service start it marks
existing artifacts as seen unless ``--process-existing`` is explicitly passed,
so deploying the service cannot accidentally execute stale plans.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from typing import Any

from binance_common import load_env, load_policy, skill_root


STATE_REL = "auto_trade_executor_state.json"
MODES = ("monitor_only", "paper", "confirm", "auto_restricted", "auto_guarded")


def now_ms() -> int:
    return int(time.time() * 1000)


def sha_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def load_state(path: Path) -> dict[str, Any]:
    if not path.exists():
        return {"prematch_hashes": {}, "intent_hashes": {}, "events": []}
    try:
        state = json.loads(path.read_text(encoding="utf-8"))
    except json.JSONDecodeError:
        state = {}
    state.setdefault("prematch_hashes", {})
    state.setdefault("intent_hashes", {})
    state.setdefault("events", [])
    return state


def save_state(path: Path, state: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    # Keep only recent event audit entries; processed hashes remain durable.
    state["events"] = state.get("events", [])[-300:]
    path.write_text(json.dumps(state, ensure_ascii=False, indent=2), encoding="utf-8")


def audit(state: dict[str, Any], kind: str, status: str, detail: str) -> None:
    rec = {"ts": now_ms(), "kind": kind, "status": status, "detail": detail}
    state.setdefault("events", []).append(rec)
    print(f"[{kind}] {status}: {detail}", flush=True)


def env_flag(env: dict[str, str], name: str) -> bool:
    value = os.environ.get(name, env.get(name, ""))
    return str(value).strip().lower() in {"1", "true", "yes", "on"}


def real_prematch_gate(args: argparse.Namespace, env: dict[str, str], policy: dict[str, Any]) -> tuple[bool, str]:
    missing: list[str] = []
    if policy.get("trade_mode") != "auto_guarded":
        missing.append("policy trade_mode is not auto_guarded")
    if not bool(policy.get("executor", {}).get("real_money_enabled", False)):
        missing.append("policy executor.real_money_enabled is not true")
    if not args.allow_real:
        missing.append("missing --allow-real")
    if not env_flag(env, "AUTO_TRADE_ALLOW_REAL"):
        missing.append("AUTO_TRADE_ALLOW_REAL is not 1")
    return (not missing, "; ".join(missing) if missing else "prematch real gate open")


def real_inplay_gate(args: argparse.Namespace, env: dict[str, str], auto_policy: dict[str, Any], live_policy: dict[str, Any]) -> tuple[bool, str]:
    missing: list[str] = []
    if live_policy.get("trade_mode_in_play") != "auto_guarded":
        missing.append("live policy trade_mode_in_play is not auto_guarded")
    if not bool(auto_policy.get("executor", {}).get("real_money_enabled", False)):
        missing.append("policy executor.real_money_enabled is not true")
    if not args.allow_real:
        missing.append("missing --allow-real")
    if not env_flag(env, "AUTO_TRADE_ALLOW_REAL"):
        missing.append("AUTO_TRADE_ALLOW_REAL is not 1")
    if not args.allow_real_inplay:
        missing.append("missing --allow-real-inplay")
    if not env_flag(env, "AUTO_TRADE_ALLOW_INPLAY_REAL"):
        missing.append("AUTO_TRADE_ALLOW_INPLAY_REAL is not 1")
    return (not missing, "; ".join(missing) if missing else "in-play real gate open")


def prematch_state_key(path: Path, mode: str) -> str:
    return f"{path.resolve()}:{mode}"


def intent_state_key(path: Path, raw: str, mode: str) -> str:
    return f"{path.resolve()}:{mode}:{sha_text(raw)}"


def run_binance_place(args: list[str], cwd: Path) -> tuple[int, str]:
    proc = subprocess.run(
        [sys.executable, str(cwd / "binance_place_order.py"), *args],
        cwd=str(cwd),
        text=True,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        timeout=90,
        check=False,
    )
    return proc.returncode, proc.stdout.strip()


def effective_mode(mode: str | None, fallback: str) -> str:
    return (mode or fallback or "monitor_only").strip()


MODE_RANK = {"monitor_only": 0, "paper": 1, "confirm": 2, "auto_restricted": 3, "auto_guarded": 4}


def no_upgrade_mode(requested: str | None, fallback: str) -> str:
    """Respect producer mode; CLI may only keep or downgrade, never upgrade."""
    base = effective_mode(fallback, "monitor_only")
    if not requested:
        return base
    req = effective_mode(requested, base)
    return req if MODE_RANK.get(req, 0) <= MODE_RANK.get(base, 0) else base


def plan_is_fresh(plan: dict[str, Any], max_age_seconds: float) -> tuple[bool, str]:
    generated = float(plan.get("generated_at") or 0)
    if generated <= 0:
        return False, "missing generated_at"
    age_s = max(0.0, (now_ms() - generated) / 1000.0)
    if age_s > max_age_seconds:
        return False, f"plan age {age_s:.1f}s > {max_age_seconds:.1f}s"
    return True, f"plan age {age_s:.1f}s"


def duplicate_order_anchors(orders: list[dict[str, Any]]) -> list[str]:
    seen: set[tuple[str, str]] = set()
    dup: list[str] = []
    for order in orders:
        key = (str(order.get("match", "")).strip().lower(), str(order.get("outcome", "")).strip().lower())
        if key in seen:
            dup.append(f"{order.get('match')} / {order.get('outcome')}")
        seen.add(key)
    return dup


def duplicate_moneyline_yes_matches(orders: list[dict[str, Any]]) -> list[str]:
    seen: set[str] = set()
    dup: list[str] = []
    for order in orders:
        if str(order.get("market_type", "")).strip().lower() != "moneyline":
            continue
        outcome = str(order.get("outcome", "")).strip().lower()
        if outcome != "yes" and not outcome.endswith(" yes"):
            continue
        match = str(order.get("match", "")).strip().lower()
        if match in seen:
            dup.append(str(order.get("match", "")))
        seen.add(match)
    return dup


def execute_plan(
    plan_path: Path,
    mode: str,
    scripts_dir: Path,
    state: dict[str, Any],
    *,
    allow_real: bool,
    allow_real_detail: str,
    allow_confirm_yes: bool,
) -> bool:
    """Execute one prematch plan if its mode permits it.

    Returns True when the artifact should be marked processed.
    """
    if mode == "monitor_only":
        audit(state, "prematch", "monitor_only", f"{plan_path.name}: no order")
        return True
    if mode == "paper":
        rc, out = run_binance_place(["--plan", str(plan_path), "--dry-run"], scripts_dir)
        audit(state, "prematch", "paper_ok" if rc == 0 else "paper_failed", out[-1200:])
        return rc == 0
    if mode == "confirm":
        audit(state, "prematch", "blocked", "confirm mode is disabled in daemon; run binance_place_order.py interactively or use auto_guarded")
        return False
    if mode == "auto_restricted":
        audit(state, "prematch", "restricted", "auto_restricted blocks new BUY plans; sell/de-risk manager may run separately")
        return True
    if mode == "auto_guarded":
        if not allow_real:
            audit(state, "prematch", "blocked", f"auto_guarded requested but real gate is not open: {allow_real_detail}")
            return False
        rc, out = run_binance_place(["--plan", str(plan_path), "--mode", "auto_guarded", "--allow-real-buy"], scripts_dir)
        audit(state, "prematch", "auto_ok" if rc == 0 else "auto_failed", out[-1200:])
        return rc == 0
    audit(state, "prematch", "blocked", f"unknown mode={mode}")
    return False


def normalize_intent_to_plan(intent: dict[str, Any], mode: str, default_grade: str) -> dict[str, Any] | None:
    if intent.get("action") != "BUY":
        return None
    token = str(intent.get("token_id") or "")
    if not token:
        return None
    price = float(intent.get("price") or 0)
    amount = float(intent.get("amount_usdt") or 0)
    if price <= 0 or amount <= 0:
        return None
    order = {
        "token_id": token,
        "market_title": intent.get("market_title", intent.get("market_type", "")),
        "outcome": intent.get("outcome", ""),
        "market_type": intent.get("market_type", "moneyline"),
        "semantic_market_type": intent.get("semantic_market_type", intent.get("market_type", "moneyline")),
        "semantic_confirmed": intent.get("semantic_confirmed", True),
        "topic_title": intent.get("topic_title", intent.get("market_topic_title", "")),
        "topic_question": intent.get("topic_question", intent.get("market_topic_question", "")),
        "specialty_script": intent.get("specialty_script", False),
        "grade": intent.get("grade", default_grade),
        "amount_usdt": amount,
        "price": price,
        "price_cap": float(intent.get("price_cap") or min(0.95, price * 1.08)),
        "slippage_bps": int(intent.get("slippage_bps") or 200),
        "strategy_script": intent.get("strategy_script", intent.get("reason", "")),
        "exit_plan": intent.get("exit_plan", intent.get("invalidation", "")),
        "allow_mechanical_stop": intent.get("allow_mechanical_stop", False),
        "signal_sources": intent.get("signal_sources", ["inplay", "strategy_script"]),
    }
    return {
        "match": intent.get("match", intent.get("slug", "inplay")),
        "mode": mode,
        "generated_at": int(intent.get("ts") or now_ms()),
        "orders": [order],
        "source": "inplay_intent",
    }


def execute_intent(
    intent: dict[str, Any],
    mode: str,
    scripts_dir: Path,
    state: dict[str, Any],
    *,
    allow_real: bool,
    allow_real_detail: str,
    default_grade: str,
) -> bool:
    if intent.get("action") != "BUY":
        audit(state, "inplay", "ignored", f"{intent.get('action')}: {intent.get('reason', '')[:160]}")
        return True
    if mode == "monitor_only":
        audit(state, "inplay", "monitor_only", f"{intent.get('match')} {intent.get('outcome')} {intent.get('amount_usdt')}U")
        return True
    plan = normalize_intent_to_plan(intent, mode, default_grade)
    if not plan:
        audit(state, "inplay", "invalid", json.dumps(intent, ensure_ascii=False)[:300])
        return True
    with tempfile.NamedTemporaryFile("w", encoding="utf-8", suffix=".json", delete=False) as tmp:
        json.dump(plan, tmp, ensure_ascii=False, indent=2)
        tmp_path = Path(tmp.name)
    try:
        if mode == "paper":
            rc, out = run_binance_place(["--plan", str(tmp_path), "--dry-run"], scripts_dir)
            audit(state, "inplay", "paper_ok" if rc == 0 else "paper_failed", out[-1200:])
            return rc == 0
        if mode == "confirm":
            audit(state, "inplay", "blocked", "confirm mode is interactive; in-play daemon only supports paper/auto_guarded")
            return False
        if mode == "auto_restricted":
            audit(state, "inplay", "restricted", "auto_restricted blocks new BUY intents")
            return True
        if mode == "auto_guarded":
            if not allow_real:
                audit(state, "inplay", "blocked", f"in-play auto_guarded requested but in-play real gate is not open: {allow_real_detail}")
                return False
            rc, out = run_binance_place(["--plan", str(tmp_path), "--mode", "auto_guarded", "--allow-real-buy"], scripts_dir)
            audit(state, "inplay", "auto_ok" if rc == 0 else "auto_failed", out[-1200:])
            return rc == 0
        audit(state, "inplay", "blocked", f"unknown mode={mode}")
        return False
    finally:
        try:
            tmp_path.unlink()
        except OSError:
            pass


def mark_existing(plan_path: Path, data_dir: Path, state: dict[str, Any]) -> None:
    if plan_path.exists():
        digest = sha_text(plan_path.read_text(encoding="utf-8"))
        for mode in MODES:
            state["prematch_hashes"][prematch_state_key(plan_path, mode)] = digest
    intents_dir = data_dir / "inplay_intents"
    for path in sorted(intents_dir.glob("*.jsonl")):
        for line in path.read_text(encoding="utf-8").splitlines():
            if line.strip():
                for mode in MODES:
                    state["intent_hashes"][intent_state_key(path, line, mode)] = True
    audit(state, "bootstrap", "seen", f"existing artifacts marked as seen for actual plan/data paths; use --process-existing to override")


def run_once(args: argparse.Namespace, state: dict[str, Any]) -> None:
    skill_dir = skill_root()
    scripts_dir = skill_dir / "scripts"
    data_dir = args.data_dir
    env = load_env(args.env)
    auto_policy = load_policy(args.policy)
    live_policy = load_policy(args.live_policy)
    prematch_mode = auto_policy.get("trade_mode", "monitor_only")
    inplay_mode = effective_mode(args.inplay_mode, live_policy.get("trade_mode_in_play", "monitor_only"))
    allow_real, allow_real_detail = real_prematch_gate(args, env, auto_policy)
    allow_real_inplay, allow_real_inplay_detail = real_inplay_gate(args, env, auto_policy, live_policy)

    latest = args.plan or (skill_dir / "reports" / "trade_plans" / "latest.json")
    if latest.exists():
        text = latest.read_text(encoding="utf-8")
        digest = sha_text(text)
        try:
            plan = json.loads(text)
        except json.JSONDecodeError as exc:
            audit(state, "prematch", "invalid_json", f"{latest}: {exc}")
        else:
            mode = no_upgrade_mode(args.mode, plan.get("mode") or prematch_mode)
            old = state["prematch_hashes"].get(prematch_state_key(latest, mode))
            if old != digest:
                blocked_plan = False
                max_orders = int(auto_policy.get("executor", {}).get("max_orders_per_cycle", 2) or 2)
                max_plan_age = float(auto_policy.get("executor", {}).get("max_plan_age_seconds", 60) or 60)
                order_count = len(plan.get("orders", []) or [])
                fresh, fresh_detail = plan_is_fresh(plan, max_plan_age)
                if not fresh:
                    audit(state, "prematch", "blocked", fresh_detail)
                    blocked_plan = True
                duplicates = duplicate_order_anchors(plan.get("orders", []) or [])
                if duplicates:
                    audit(state, "prematch", "blocked", "duplicate anchors: " + "；".join(duplicates))
                    blocked_plan = True
                moneyline_dups = duplicate_moneyline_yes_matches(plan.get("orders", []) or [])
                if moneyline_dups:
                    audit(state, "prematch", "blocked", "mutually exclusive moneyline Yes: " + "；".join(moneyline_dups))
                    blocked_plan = True
                if mode == "auto_guarded" and order_count > max_orders:
                    audit(state, "prematch", "blocked", f"orders={order_count} > max_orders_per_cycle={max_orders}")
                    blocked_plan = True
                if not blocked_plan and execute_plan(
                    latest,
                    mode,
                    scripts_dir,
                    state,
                    allow_real=allow_real,
                    allow_real_detail=allow_real_detail,
                    allow_confirm_yes=args.allow_confirm_yes,
                ):
                    state["prematch_hashes"][prematch_state_key(latest, mode)] = digest

    intents_dir = data_dir / "inplay_intents"
    max_inplay_orders = int(auto_policy.get("executor", {}).get("max_orders_per_cycle", 2) or 2)
    inplay_orders_this_cycle = 0
    for path in sorted(intents_dir.glob("*.jsonl")):
        for line in path.read_text(encoding="utf-8").splitlines():
            raw = line.strip()
            if not raw:
                continue
            try:
                intent = json.loads(raw)
            except json.JSONDecodeError:
                audit(state, "inplay", "invalid_json", f"{path.name}: {raw[:200]}")
                state["intent_hashes"][f"{path.resolve()}:invalid:{sha_text(raw)}"] = True
                continue
            mode = no_upgrade_mode(args.inplay_mode, intent.get("mode") or inplay_mode)
            key = intent_state_key(path, raw, mode)
            if state["intent_hashes"].get(key):
                continue
            if mode == "auto_guarded" and intent.get("action") == "BUY":
                if inplay_orders_this_cycle >= max_inplay_orders:
                    audit(state, "inplay", "blocked", f"cycle BUY limit reached: {max_inplay_orders}")
                    continue
                inplay_orders_this_cycle += 1
            if execute_intent(
                intent,
                mode,
                scripts_dir,
                state,
                allow_real=allow_real_inplay,
                allow_real_detail=allow_real_inplay_detail,
                default_grade=args.default_inplay_grade,
            ):
                state["intent_hashes"][key] = True


def main() -> int:
    parser = argparse.ArgumentParser(description="Consume prematch plans and in-play intents server-side.")
    parser.add_argument("--watch", action="store_true")
    parser.add_argument("--once", action="store_true")
    parser.add_argument("--interval", type=int, default=20)
    parser.add_argument("--process-existing", action="store_true", help="Allow processing artifacts that existed before first service start")
    parser.add_argument("--allow-real", action="store_true", help="Open real BUY gate only if AUTO_TRADE_ALLOW_REAL=1 is also set")
    parser.add_argument("--allow-real-inplay", action="store_true", help="Open in-play real BUY gate only if AUTO_TRADE_ALLOW_INPLAY_REAL=1 and --allow-real are both set")
    parser.add_argument("--allow-confirm-yes", action="store_true", help="Deprecated/no effect: daemon confirm mode is blocked; use interactive binance_place_order.py")
    parser.add_argument("--mode", choices=["monitor_only", "paper", "confirm", "auto_restricted", "auto_guarded"])
    parser.add_argument("--inplay-mode", choices=["monitor_only", "paper", "confirm", "auto_restricted", "auto_guarded"])
    parser.add_argument("--default-inplay-grade", default="A")
    parser.add_argument("--plan", type=Path)
    parser.add_argument("--policy", type=Path, default=skill_root() / "templates" / "auto_trade_policy.yaml")
    parser.add_argument("--live-policy", type=Path, default=skill_root() / "templates" / "live_trade_policy.yaml")
    parser.add_argument("--data-dir", type=Path, default=skill_root() / "data")
    parser.add_argument("--state", type=Path, default=skill_root() / "data" / STATE_REL)
    parser.add_argument("--env", type=Path, default=None)
    args = parser.parse_args()

    state = load_state(args.state)
    latest = args.plan or (skill_root() / "reports" / "trade_plans" / "latest.json")
    if not args.process_existing and (not state.get("_bootstrapped") or state.get("_schema") != 2):
        mark_existing(latest, args.data_dir, state)
        state["_bootstrapped"] = True
        state["_schema"] = 2
        save_state(args.state, state)

    interval = max(10, args.interval)
    if args.once or not args.watch:
        run_once(args, state)
        save_state(args.state, state)
        return 0

    print(f"# auto_trade_executor watch interval={interval}s state={args.state}", flush=True)
    try:
        while True:
            run_once(args, state)
            save_state(args.state, state)
            time.sleep(interval)
    except KeyboardInterrupt:
        save_state(args.state, state)
        return 0


if __name__ == "__main__":
    raise SystemExit(main())

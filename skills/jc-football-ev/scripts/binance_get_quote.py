#!/usr/bin/env python3
"""Phase 5 helper: get a Binance prediction quote.

POST /sapi/v1/w3w/wallet/prediction/trade/get-quote (signed). Returns a
quoteId that must be used by place-order within expireAt. amountIn is in wei
(18 decimals); MARKET minimum is ~1.5 USDT.

amountIn 语义（官方 get-quote 文档）：amountIn 永远是“输入 token 的 wei(18 位)”。
  - BUY  → 输入的是 USDT 金额（--amount-usdt）。
  - SELL → 输入的是“要卖出的 outcome 份额 shares”（--shares），不是 USDT；
            卖出所得 USDT 在响应的 amountOut/minReceive 里。
两者都是 18 位小数代币，换算同为 ×1e18（见 binance_common.shares_to_wei）。
本脚本只做只读报价，绝不执行下单/卖出。
"""

from __future__ import annotations

import argparse
import json
import sys
import time
from pathlib import Path
from typing import Any

from binance_common import (
    GET_QUOTE_PATH,
    BinanceError,
    load_env,
    load_policy,
    shares_to_wei,
    signed_request,
    skill_root,
    usdt_to_wei,
)


def get_quote(env: dict[str, str], token_id: str, side: str, amount_usdt: float, order_type: str, slippage_bps: int, chain_id: str, fee_rate_bps: int, funding_source: str, price_limit: str | None) -> dict[str, Any]:
    # 官方文档（POST /sapi/v1/w3w/wallet/prediction/trade/get-quote）：
    # 必填字段仅 walletAddress / tokenId / side / amountIn / orderType / slippageBps。
    # walletId 是 place-order-bundle 和转账接口才需要的，Get Quote 一定不要传。
    # tokenId / chainId 必须以 STRING 形式发送（77 位大整数禁止科学计数法）。
    # MARKET 单不能携带 priceLimit（None / 0 / 空串都不可），仅 LIMIT 时附加。
    # amountIn = 输入 token 的 wei(18 位)。BUY 时 amount_usdt 是 USDT 金额；
    # SELL 时 amount_usdt 承载的是“要卖出的份额 shares”（语义不同、换算同为 ×1e18）。
    side_u = str(side).upper()
    amount_in = shares_to_wei(amount_usdt) if side_u == "SELL" else usdt_to_wei(amount_usdt)
    params: dict[str, Any] = {
        "walletAddress": str(env.get("BINANCE_PREDICTION_WALLET_ADDRESS", "")),
        "tokenId": str(token_id),
        "side": side_u,
        "amountIn": amount_in,
        "orderType": str(order_type).upper(),
        "slippageBps": int(slippage_bps),
        "chainId": str(chain_id),
        "feeRateBps": int(fee_rate_bps),
        "fundingSource": str(funding_source).upper(),
    }
    if params["orderType"] == "LIMIT":
        if not price_limit:
            raise BinanceError("LIMIT 单必须提供 --price-limit")
        params["priceLimit"] = str(price_limit)
    if not params["walletAddress"]:
        raise BinanceError("missing BINANCE_PREDICTION_WALLET_ADDRESS (.env not configured)")
    try:
        quote = signed_request("POST", GET_QUOTE_PATH, params, env)
        if isinstance(quote, dict):
            quote["_receivedAt"] = int(time.time() * 1000)
        return quote
    except BinanceError as exc:
        if "-3026" in str(exc):
            raise BinanceError(
                f"{exc}\n提示：-3026 多数情况下是 walletAddress 与该 API key 名下注册的预测钱包不一致。"
                "请用 GET /sapi/v1/w3w/wallet/prediction/wallet/list 核对真实 walletAddress/walletId，"
                "再更新 .env 中的 BINANCE_PREDICTION_WALLET_ADDRESS。"
            ) from exc
        raise


def main() -> int:
    parser = argparse.ArgumentParser(description="Get a Binance prediction quote.")
    parser.add_argument("--token-id", required=True)
    parser.add_argument("--side", default="BUY", choices=["BUY", "SELL"])
    parser.add_argument("--amount-usdt", type=float, default=None, help="BUY: 买入 USDT 金额；SELL 未给 --shares 时回退把它当份额")
    parser.add_argument("--shares", type=float, default=None, help="SELL: 要卖出的份额 shares（amountIn 单位，不是 USDT）")
    parser.add_argument("--order-type", default="MARKET", choices=["MARKET", "LIMIT"])
    parser.add_argument("--slippage-bps", type=int, default=None)
    parser.add_argument("--price-limit", default=None)
    parser.add_argument("--policy", type=Path, default=skill_root() / "templates" / "auto_trade_policy.yaml")
    parser.add_argument("--out", type=Path, help="Write the quote JSON to this path")
    parser.add_argument("--env", type=Path, default=None)
    args = parser.parse_args()

    env = load_env(args.env)
    policy = load_policy(args.policy)
    qd = policy.get("quote_defaults", {})
    slippage = args.slippage_bps if args.slippage_bps is not None else int(qd.get("default_slippage_bps", 200))

    side = args.side.upper()
    if side == "SELL":
        amount = args.shares if args.shares is not None else args.amount_usdt
        if amount is None:
            print("error: SELL 需要 --shares（要卖出的份额 shares）。", file=sys.stderr)
            return 2
        if args.shares is None:
            print("warning: SELL 未提供 --shares，已把 --amount-usdt 当作份额 shares 处理。", file=sys.stderr)
        if args.order_type == "MARKET":
            print("note: SELL 的 amountIn 是份额 shares；MARKET 最小成交额约 1.5 USDT 由 amountOut(卖出所得) 决定。", file=sys.stderr)
    else:
        amount = args.amount_usdt
        if amount is None:
            print("error: BUY 需要 --amount-usdt（买入 USDT 金额）。", file=sys.stderr)
            return 2
        if args.order_type == "MARKET" and amount < 1.5:
            print("warning: MARKET 买入最小约 1.5 USDT，可能返回 -9000。", file=sys.stderr)

    try:
        quote = get_quote(
            env,
            args.token_id,
            side,
            amount,
            args.order_type,
            slippage,
            str(qd.get("chain_id", "56")),
            int(qd.get("fee_rate_bps", 200)),
            str(qd.get("funding_source", "MPC")),
            args.price_limit,
        )
    except BinanceError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2

    if args.out:
        args.out.parent.mkdir(parents=True, exist_ok=True)
        args.out.write_text(json.dumps(quote, ensure_ascii=False, indent=2), encoding="utf-8")
    keys = ("quoteId", "side", "averagePrice", "lastPrice", "priceImpact", "amountIn", "amountOut", "minReceive", "expireAt")
    print(json.dumps({k: quote.get(k) for k in keys}, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

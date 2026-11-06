"""最小额实单冒烟测试：验证「下单 → 成交 → 持仓回读 → reduceOnly 平仓 → 归零」全链路。

⚠️ 会真的向 Binance **合约模拟盘**（`demo-fapi.binance.com`）发单。**无真实资金。**

为什么需要它
------------
`live_runner.py --live-check` 只**计算并打印**意图，即使加 `--confirm-orders` 也不发单
（`live_check()` 在打印后直接 return）。本脚本补上真正的执行路径，并用**最小可成交量**
把「下单/成交/回读/平仓」四个环节各走一遍。

安全约束（全部硬编码，不依赖调用方自觉）
----------------------------------------
1. **只操作 `--symbol`** —— 账户里可能有别的仓位（历史上曾有 XAUUSDT），绝不遍历。
2. **已有非零持仓则拒绝执行**（`--allow-existing` 可覆盖）—— 防止在别人的仓上叠加。
3. **名义上限** `--max-notional`（默认 100 USDT）—— 超过直接报错退出，不发单。
4. **平仓用 `reduceOnly=True`** —— 即使算错方向也不会开出新仓。
5. **默认不发单**，必须显式 `--confirm`。
6. 每笔带 `newClientOrderId`（`smoke{ts}{seq}`）—— 重试时交易所靠它去重。

用法
----
    # 1) 先看计划（只读，不发单）
    /usr/local/bin/python3 smoke_order.py --symbol BTCUSDT
    # 2) 真发（最小额往返）
    /usr/local/bin/python3 smoke_order.py --symbol BTCUSDT --confirm
    # 3) 只开不平（保留仓位供人工查看）
    /usr/local/bin/python3 smoke_order.py --symbol BTCUSDT --confirm --keep
"""

from __future__ import annotations

import argparse
import math
import time
from pathlib import Path

from binance_futures_demo import DEFAULT_CREDS, BinanceFuturesDemoClient, BinanceFuturesError


def _round_step(value: float, step: float) -> float:
    if step <= 0:
        return value
    return round(int(value / step + 1e-9) * step, 12)


def minimal_qty(price: float, f: dict, cushion: float = 1.15) -> float:
    """算出「刚过 minNotional」的最小可成交量（向上取整到 stepSize）。

    `cushion` 留一点余量 —— 标记价在发单瞬间会动，卡在 minNotional 边缘容易被拒。
    """
    by_notional = f["minNotional"] * cushion / price
    qty = _round_step(by_notional, f["stepSize"])
    # 向上取整：_round_step 是四舍五入，可能落在下方
    while qty * price < f["minNotional"]:
        qty = _round_step(qty + f["stepSize"], f["stepSize"])
    if qty < f["minQty"]:
        qty = _round_step(f["minQty"], f["stepSize"])
    return qty


def wait_filled(c: BinanceFuturesDemoClient, symbol: str, cid: str,
                tries: int = 10, gap: float = 0.5) -> dict:
    """MARKET 单在 Demo 上偶尔先返回 NEW，轮询到终态。

    实现已**上收到 `BinanceFuturesDemoClient.wait_filled()`**（`live_runner` 发单也要用），
    这里只保留薄封装，避免两处实现漂移。
    """
    return c.wait_filled(symbol, client_order_id=cid, tries=tries, gap=gap)


def send_one(c: BinanceFuturesDemoClient, symbol: str, side: str, qty: float,
             seq: int, reduce_only: bool, confirm: bool) -> dict:
    cid = f"smoke{int(time.time())}{seq}"
    tag = "平仓" if reduce_only else "开仓"
    print(f"\n  [{tag}] {side} {qty} {symbol}"
          f"{'  reduceOnly=true' if reduce_only else ''}  cid={cid}")
    if not confirm:
        print("        （dry：未发单）")
        return {}
    r = c.order(symbol, side, qty, client_order_id=cid, reduce_only=reduce_only)
    print(f"        响应：orderId={r.get('orderId')} status={r.get('status')} "
          f"executedQty={r.get('executedQty')} avgPrice={r.get('avgPrice')}")
    if r.get("status") != "FILLED":
        r = wait_filled(c, symbol, cid)
        print(f"        轮询终态：status={r.get('status')} "
              f"executedQty={r.get('executedQty')} avgPrice={r.get('avgPrice')}")
    return r


def main() -> None:
    ap = argparse.ArgumentParser(description="合约模拟盘最小额实单冒烟测试")
    ap.add_argument("--symbol", default="BTCUSDT")
    ap.add_argument("--creds", default=str(DEFAULT_CREDS))
    ap.add_argument("--confirm", action="store_true", help="⚠️ 真的发单（不加则只打印计划）")
    ap.add_argument("--keep", action="store_true", help="开仓后不平，保留仓位供人工查看")
    ap.add_argument("--close-only", action="store_true",
                    help="跳过开仓，只把当前持仓 reduceOnly 平掉")
    ap.add_argument("--allow-existing", action="store_true",
                    help="账户已有该 symbol 持仓时仍执行（默认拒绝）")
    ap.add_argument("--max-notional", type=float, default=100.0,
                    help="名义上限 USDT，超过直接退出（默认 100）")
    args = ap.parse_args()

    c = BinanceFuturesDemoClient(args.creds)
    sym = args.symbol

    print("=" * 68)
    print(f"合约模拟盘冒烟测试  symbol={sym}  "
          f"模式={'⚠️ 真实发单' if args.confirm else 'dry（只打印）'}")
    print("=" * 68)

    acct = c.account()
    print(f"账户：钱包 {acct['totalWalletBalance']}  可用 {acct['availableBalance']} "
          f"未实现 {acct['totalUnrealizedProfit']}")
    others = [(p["symbol"], p["positionAmt"]) for p in acct["positions"]
              if float(p["positionAmt"]) != 0 and p["symbol"] != sym]
    if others:
        print(f"  ⚠️ 另有 {len(others)} 个仓位（{'、'.join(s for s, _ in others)}）"
              f"—— 本脚本只碰 {sym}")

    f = c.symbol_filters(sym)
    price = c.price(sym)
    qty = minimal_qty(price, f)
    notional = qty * price
    print(f"\n过滤规则：stepSize={f['stepSize']}  minQty={f['minQty']}  "
          f"minNotional={f['minNotional']}")
    print(f"标记价 {price:,.1f} ⇒ 最小可成交量 {qty} {f['baseAsset']} "
          f"≈ {notional:,.2f} USDT")

    # --- 硬约束 ---
    if notional > args.max_notional:
        raise SystemExit(f"❌ 名义 {notional:,.2f} 超过上限 {args.max_notional:,.2f}，拒绝执行")
    cur = c.position_amt(sym)
    print(f"当前 {sym} 持仓：{cur}")

    if args.close_only:
        if cur == 0:
            raise SystemExit(f"❌ --close-only 但 {sym} 无持仓，无事可做")
        print(f"\n--close-only：只平掉现有持仓 {cur} {f['baseAsset']}")
        send_one(c, sym, "BUY" if cur < 0 else "SELL", abs(cur), 1,
                 reduce_only=True, confirm=args.confirm)
        time.sleep(0.6)
        after = c.position_amt(sym)
        print(f"        持仓回读：{after}")
        print("\n" + ("✅ 已归零" if abs(after) < 1e-12 else f"⚠️ 仍有持仓 {after}"))
        return

    if cur != 0 and not args.allow_existing:
        raise SystemExit(f"❌ {sym} 已有持仓 {cur}，拒绝叠加（--allow-existing 可覆盖）")

    seq = 0
    t0 = time.time()

    # ---- 1. 开仓：市价卖出 = 做空（单向模式下 positionAmt 变负）----
    seq += 1
    open_r = send_one(c, sym, "SELL", qty, seq, reduce_only=False, confirm=args.confirm)
    time.sleep(0.6)
    after_open = c.position_amt(sym)
    print(f"        持仓回读：{after_open}")

    if not args.confirm:
        print("\n（dry 结束。加 --confirm 才会真的发单。）")
        return

    if float(open_r.get("executedQty") or 0) == 0:
        raise SystemExit("❌ 开仓未成交（executedQty=0），终止")

    if args.keep:
        print(f"\n✅ 开仓成功，已按 --keep 保留持仓 {after_open} {f['baseAsset']}")
        print(f"   平掉它：{Path(__file__).name} --symbol {sym} --confirm --close-only")
        return

    # ---- 2. 平仓：reduceOnly 买入 ----
    seq += 1
    close_qty = abs(after_open)
    close_r = send_one(c, sym, "BUY", close_qty, seq, reduce_only=True, confirm=True)
    time.sleep(0.6)
    after_close = c.position_amt(sym)
    print(f"        持仓回读：{after_close}")

    # ---- 3. 汇总 ----
    print("\n" + "=" * 68)
    print("成交明细")
    print("=" * 68)
    for tag, r in (("开仓", open_r), ("平仓", close_r)):
        eq = float(r.get("executedQty") or 0)
        px = float(r.get("avgPrice") or 0)
        print(f"  {tag}：{eq} {f['baseAsset']} @ {px:,.2f}  "
              f"名义 {eq * px:,.2f} USDT  status={r.get('status')}")
    cr = c.commission_rate(sym)
    filled_notional = sum(float(r.get("cumQuote") or 0) for r in (open_r, close_r))
    est_fee = filled_notional * cr["taker_bp"] / 10_000
    print(f"\n  预估手续费：{est_fee:.6f} USDT"
          f"（成交名义 {filled_notional:,.2f} × taker {cr['taker_bp']:.0f} bp）")

    a2 = c.account()
    print(f"  账户：钱包 {a2['totalWalletBalance']}  可用 {a2['availableBalance']} "
          f"未实现 {a2['totalUnrealizedProfit']}")

    ok = abs(after_close) < 1e-12
    print("\n" + ("✅ 全链路通过：下单 → 成交 → 持仓回读 → reduceOnly 平仓 → 归零"
                  if ok else f"⚠️ 平仓后仍有持仓 {after_close}，请人工检查"))
    print(f"   耗时 {time.time() - t0:.1f}s")
    if not ok:
        raise SystemExit(1)


if __name__ == "__main__":
    try:
        main()
    except BinanceFuturesError as e:
        print(f"\n❌ 交易所报错：{e}")
        raise SystemExit(1)

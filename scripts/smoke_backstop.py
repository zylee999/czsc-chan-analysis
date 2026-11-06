"""交易所侧**兜底保护单**的实盘冒烟测试（`STOP_MARKET` + `closePosition`）。

⚠️ 会真的向 Binance **合约模拟盘**（`demo-fapi.binance.com`）挂/撤条件单。**无真实资金。**

为什么需要它
------------
单测覆盖不到这一层，而它的失效模式全是**静默**的：

1. 本策略的止损原本是**纯进程内**检查 ⇒ 进程一停持仓就裸奔
   （2026-10-05 实测停机约 40 分钟，`openAlgoOrders` 返回 `[]`，一张保护单都没有）。
2. 条件单在 **2025-12-09** 被币安从 `/fapi/v1/order` 迁到 `/fapi/v1/algoOrder`，
   旧端点现在返回 `-4120`。第三方迁移文档还有两处是**错的**
   （说 `closePosition` 不支持 —— 实测支持）。
3. 撤单没有批量端点，撤不干净会撞 `-4045`（每 symbol 上限 10 张）。

⇒ 本脚本把「挂上 → 从交易所读回 → 撤净 → 重挂幂等 → 再撤净」五个环节各走一遍。

安全约束（硬编码，不依赖调用方自觉）
------------------------------------
1. **只操作 `--symbol`**；账户里可能有别的仓位（历史上曾有 XAUUSDT），绝不遍历。
2. **止损价挂到远低于现价**（默认 `--offset-pct 15`）—— 这是冒烟测试，不是交易。
   正常行情下不可能触发；万一触发也只是平掉 `--symbol` 自己的仓。
3. **结束时一定撤净**（`finally` 块），无论中途是否异常。
4. **默认不发单**，必须显式 `--confirm`。
5. 每张单带 `clientAlgoId`（`smoke{ts}{seq}`）便于事后对账。

用法
----
    # 1) 先看计划（只读，不挂单）
    /usr/local/bin/python3 smoke_backstop.py --symbol BTCUSDT
    # 2) 真挂真撤
    /usr/local/bin/python3 smoke_backstop.py --symbol BTCUSDT --confirm
"""

from __future__ import annotations

import argparse
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from live_runner import BinanceFuturesDemoBroker, _round_step  # noqa: E402


def _dump(orders: list) -> None:
    if not orders:
        print("    （无挂单）")
        return
    for o in orders:
        print(f"    {o.get('orderType')} trigger={o.get('triggerPrice')} "
              f"status={o.get('algoStatus')} id={o.get('algoId')} "
              f"closePosition={o.get('closePosition')} qty={o.get('quantity')}")


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--symbol", default="BTCUSDT")
    ap.add_argument("--offset-pct", type=float, default=15.0,
                    help="兜底止损挂到现价下方/上方此百分比（默认 15，绝不可能触发）")
    ap.add_argument("--confirm", action="store_true", help="真的挂单（否则只打印计划）")
    ap.add_argument("--keep", action="store_true",
                    help="结束时**保留**挂单（默认撤净）—— 仅用于人工去 App 里看")
    args = ap.parse_args()

    b = BinanceFuturesDemoBroker(args.symbol, notional=900.0, dry=False,
                                 capital=4_500.0, log=lambda m: print(f"    {m}"))
    price = b.client.price(args.symbol)
    pos = b.sync_from_exchange(price)
    amt = b.client.position_amt(args.symbol)
    entry = b.entry_price() or price
    tick = b.f["tickSize"]

    long = pos > 0 or (pos == 0 and True)          # 空仓时按「多头」算，只为演示
    raw = entry * (1 - args.offset_pct / 100) if long else entry * (1 + args.offset_pct / 100)
    stop = _round_step(raw, tick)

    print(f"标的 {args.symbol}  现价 {price:,.2f}  开仓价 {entry:,.2f}")
    print(f"持仓 {amt:+.8f} BTC（归一化 {pos:+.4f}）  方向 {'多' if pos > 0 else ('空' if pos < 0 else '空仓')}")
    print(f"\n计划：挂 STOP_MARKET @ {stop:,.2f}"
          f"（距开仓价 {args.offset_pct:.1f}%，closePosition=true）")

    if not args.confirm:
        print("\n（dry：未发单。加 --confirm 才真挂）")
        return 0

    # 先把现场清干净，否则「读回恰好 1 张」的断言会被历史残留单干扰
    stale = b.client.cancel_all_algo_orders(args.symbol)
    if stale:
        print(f"\n先清掉 {stale} 张历史残留 algo 单")

    ok = False
    try:
        print("\n[1] 挂兜底止损")
        msg = b.sync_protective_orders(stop, 0.0, pos)
        print(f"    → {msg}")
        if msg.startswith("❌"):
            print(f"\n❌ 挂单失败：{msg}")
            return 1

        print("\n[2] 从交易所读回 openAlgoOrders（证明不是本地自嗨）")
        open_now = b.client.open_algo_orders(args.symbol)
        _dump(open_now)
        assert len(open_now) == 1, f"应恰好 1 张，实得 {len(open_now)}"
        got = float(open_now[0]["triggerPrice"])
        assert abs(got - stop) < tick, f"触发价不符：{got} vs {stop}"
        assert open_now[0].get("closePosition") is True, "必须是全平语义"

        print("\n[3] 撤单并确认清空")
        n = b.client.cancel_all_algo_orders(args.symbol)
        left = b.client.open_algo_orders(args.symbol)
        print(f"    撤了 {n} 张，剩余 {len(left)} 张")
        assert n >= 1 and left == [], f"没清干净：{left}"

        print("\n[4] 重挂两次（同价）⇒ 必须幂等，不能累积到撞 -4045")
        b.sync_protective_orders(stop, 0.0, pos)
        b.sync_protective_orders(stop, 0.0, pos)
        again = b.client.open_algo_orders(args.symbol)
        print(f"    挂单数 {len(again)}")
        assert len(again) == 1, f"重挂累积了：{len(again)}"

        print("\n[5] 空仓语义 ⇒ 传 0 必须撤净")
        b.sync_protective_orders(0.0, 0.0, 0.0)
        assert b.client.open_algo_orders(args.symbol) == [], "最后必须清空"
        ok = True
    finally:
        if not args.keep:
            b.client.cancel_all_algo_orders(args.symbol)
        else:
            print("\n（--keep：保留挂单，请自行去 App 撤掉）")

    if ok:
        print("\n✅ 全部通过；已恢复「无挂单」状态"
              if not args.keep else "\n✅ 全部通过（挂单已保留）")
        print(f"   最终持仓 {b.client.position_amt(args.symbol):+.8f} BTC（全程未被触碰）")
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())

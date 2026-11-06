"""`live_loop.tick()` 的**交易序列**对账 —— 补 `live_parity_test.py` 的盲区。

为什么要单独一个脚本
--------------------
`live_parity_test.py` 对账的是**信号层**（`backtest()` vs 增量 `CzscTrader.update()`），
它**根本不经过 `live_loop.tick()`**。于是执行层的顺序错误可以长期潜伏：

2026-10-03 实测到两个：
1. `state.target` 曾在 `trader.update()` **之前**读取 ⇒ 每次调仓晚一根 K 线。
2. 风控闸曾被排在 `if not new: return` **之后** ⇒ 信号不变时完全没有风控。

第 1 个在真实数据上的影响是**实质性**的（BTCUSDT 120分钟：权益差 1,885 USDT，
≈ 账户的 42%），但**方向不一致**（ETH 上反而更差）——
所以它不是「偏差」而是「另一个错位的信号」，**光看收益率是发现不了的**，
必须逐笔对账。

做法
----
用同一份 K 线、同一个 broker，跑两条路径并逐笔比对：

  参考路径：`trader.update(bar)` → 读目标 → `broker.rebalance()`   （顺序正确）
  被测路径：`LiveLoop.tick()`，把 `_fetch` 换成滚动窗口               （真实生产代码）

**风控闸被中性化**（阈值拉到极大），因为本脚本只验「信号 → 调仓」的顺序一致性；
风控本身由 `tests/test_risk.py` + `tests/test_live_loop.py` 覆盖。

用法
----
    python3 live_loop_parity.py --csv btc_30m.csv --freq 120分钟 --symbol BTCUSDT

退出码 0 = 逐笔一致；非 0 = 顺序或状态有问题，先查清再用。
"""

from __future__ import annotations

import argparse
import sys
import tempfile
from pathlib import Path

import pandas as pd

sys.path.insert(0, str(Path(__file__).resolve().parent))

from crypto_adapter import build_bars, resolve_freq  # noqa: E402
from live_loop import LiveLoop, LoopState  # noqa: E402
from live_runner import WARMUP_BARS, DryRunBroker, build_trader, target_of  # noqa: E402
from risk import RiskLimits, RiskManager, check_bars_continuity  # noqa: E402


def _neutral_limits() -> RiskLimits:
    """把闸阈值拉到极大 —— 本脚本只验顺序，不验风控。"""
    big = 10 ** 9
    return RiskLimits(max_drawdown_pct=big, max_loss_per_trade_pct=big,
                      max_trades_per_day=big, max_notional_pct=big,
                      daily_loss_cap_pct=big, degrade_after_losses=big)


def reference_trades(bars: list, freq: str, warm: int, equity: float,
                     lag: bool = False) -> list[tuple]:
    """参考路径：**先推进状态机、再读目标**。等价于 `live_runner.run_loop`。

    比对键是**K 线序号**，不是时间戳 —— `tick()` 里成交时间戳记的是
    `datetime.now()`（下单那一刻的本地时间），与 K 线的 UTC 时间戳天然不同。
    比序号才能验「在第几根 K 线上做了什么决策」。

    `lag=True` 复刻**旧的错误行为**（目标在 `trader.update()` 之前读），
    用来做**灵敏度自检** —— 一个抓不到已知 bug 的对账脚本等于没有。
    """
    trader = build_trader("X", freq, freq, max_count=len(bars) + 10)
    for b in bars[:warm]:
        trader.update(b)
    broker = DryRunBroker(initial_equity=equity)
    broker.sync_to(bars[warm - 1].dt, target_of(trader, freq), bars[warm - 1].close)

    out: list[tuple] = []
    prev = target_of(trader, freq)
    for i in range(warm, len(bars)):
        b = bars[i]
        trader.update(b)
        broker.mark(b.close)
        tgt = prev if lag else target_of(trader, freq)
        if tgt != broker.position():
            for f in broker.rebalance(b.dt, tgt, b.close):
                out.append((i, f.side, round(f.qty, 10)))
        prev = target_of(trader, freq)
    return out


def loop_trades(bars: list, freq: str, warm: int, equity: float,
                state_dir: Path) -> list[tuple]:
    """被测路径：驱动真实的 `LiveLoop.tick()`，只把行情来源换成滚动窗口。"""
    trader = build_trader("X", freq, freq, max_count=len(bars) + 10)
    for b in bars[:warm]:
        trader.update(b)

    lp = LiveLoop.__new__(LiveLoop)          # 跳过 __init__（它要连交易所）
    lp.args = argparse.Namespace(sizing="fixed", equity=equity)
    lp.log = lambda *a, **k: None
    lp.err_log = lambda *a, **k: None
    lp.state_dir = state_dir
    lp.step_sec = int((bars[1].dt - bars[0].dt).total_seconds())
    lp.freq = freq
    lp.symbol = "X"
    lp.notional = equity
    lp.trader = trader
    lp.broker = DryRunBroker(initial_equity=equity)
    lp.risk = RiskManager(limits=_neutral_limits(), initial_equity=equity,
                          log=lambda *a, **k: None)
    lp.state = LoopState(last_bar_dt=bars[warm - 1].dt.isoformat(sep=" "))

    # 初始持仓必须与参考路径一致：两条路都从「预热末根的目标仓位」起步。
    # （生产里冷启动是空仓、首根新 K 线才建仓；这里为了让 A/B 只差「顺序」，
    #   把起点对齐到同一个位置 —— 否则比的是两件不同的事。）
    lp.broker.restore_local(target_of(trader, freq), bars[warm - 1].close)

    cursor = [warm]                            # 指向「当前已收盘的最后一根」
    lp._fetch = lambda n: bars[max(0, cursor[0] - n + 1):cursor[0] + 1]

    out: list[tuple] = []
    for i in range(warm, len(bars)):
        cursor[0] = i
        action = lp.tick()
        if action == "blocked":
            raise RuntimeError(f"第 {i} 根窗口不连续，无法对账")
        for f in lp.broker.fills:
            out.append((i, f.side, round(f.qty, 10)))
        lp.broker.fills.clear()                # 只取本轮新增的成交
    return out


def main() -> None:
    ap = argparse.ArgumentParser(description="live_loop.tick() 交易序列对账")
    ap.add_argument("--csv", required=True)
    ap.add_argument("--freq", default="120分钟")
    ap.add_argument("--symbol", default="BTCUSDT")
    ap.add_argument("--equity", type=float, default=4_500.0)
    ap.add_argument("--lag", action="store_true",
                    help="灵敏度自检：让参考路径复刻旧的「晚一根 K 线」行为，"
                         "此时**必须**报不一致，否则说明本脚本抓不到该类 bug")
    args = ap.parse_args()

    freq, warn = resolve_freq(args.freq)
    if warn:
        print(f"⚠️  {warn}")

    df = pd.read_csv(args.csv)
    bars, _ = build_bars(df, freq)
    print(f"{args.symbol} {freq}：{len(bars)} 根 K 线")

    step = int((bars[1].dt - bars[0].dt).total_seconds())
    d = check_bars_continuity([b.dt for b in bars], step)
    if not d.allow:
        raise SystemExit(f"❌ 原始 K 线不连续，先修数据：{d.reason}")

    warm = min(WARMUP_BARS, len(bars) // 2)
    if len(bars) - warm < 20:
        raise SystemExit(f"❌ 预热后只剩 {len(bars) - warm} 根，不足以对账")

    with tempfile.TemporaryDirectory() as td:
        got = loop_trades(bars, freq, warm, args.equity, Path(td))
    want = reference_trades(bars, freq, warm, args.equity, lag=args.lag)

    print(f"  参考路径 {len(want)} 笔 / tick 路径 {len(got)} 笔"
          f"（预热 {warm} 根，比对 {len(bars) - warm} 根"
          f"{'，参考已注入 --lag' if args.lag else ''}）")

    if want == got:
        if args.lag:
            print("❌ 自检失败：注入了「晚一根」的参考路径，本脚本却报一致 "
                  "⇒ 对账逻辑本身没有分辨力")
            raise SystemExit(2)
        print("✅ 逐笔完全一致（K 线序号 / 方向 / 数量）")
        raise SystemExit(0)

    n = max(len(want), len(got))
    bad = [(i, want[i] if i < len(want) else None, got[i] if i < len(got) else None)
           for i in range(n)
           if (want[i] if i < len(want) else None) != (got[i] if i < len(got) else None)]

    if args.lag:
        # 注入旧行为后**必须**报差异 —— 否则本脚本没有分辨力。
        print(f"✅ 自检通过：成功检出 {len(bad)}/{n} 处错位")
        raise SystemExit(0)

    print(f"❌ 有 {len(bad)}/{n} 处不一致，前 5 处（序号 / 参考 / tick）：")
    for i, w, g in bad[:5]:
        print(f"   #{i}  参考 {w}    tick {g}")
    print("   ⇒ 查 `LiveLoop.tick()` 里「读目标仓位的时机」与「风控/信号的分层顺序」")
    raise SystemExit(1)


if __name__ == "__main__":
    main()

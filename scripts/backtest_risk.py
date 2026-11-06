"""带**风控层**的 CSV 回放回测 —— 回答「开了 trail 之后策略变好还是变坏」。

为什么不能用 `live_runner.py --replay`
------------------------------------
`--replay` 走 `run_loop()`，**完全不经过 `risk.py`**：没有止损、没有回撤熔断、
没有日亏损上限。而 `trail_pct` / `breakeven_after_pct` / `take_profit_pct`
只存在于风控层 ⇒ 「开了 trail 的对照」只能在 `LiveLoop.tick()` 上跑。

做法
----
把 `LiveLoop.tick()` 的行情来源换成 CSV 滚动窗口，其余（风控顺序、调仓、
记账）**一行不改** —— 与 `live_loop_parity.py` 同一套手法。

四处替换，都不改变交易逻辑：
1. `datetime.now()` → **当前 K 线的 dt**。否则所有 K 线都落在真实「今天」，
   `RiskManager._roll_day()` 不跨日 ⇒ `--max-trades-day` 与 `--daily-loss-cap`
   两个闸完全失真（整段历史被当成一天，交易够 12 笔就永久停摆）。
2. `fut = False` ⇒ `_sync_protection()` 首行直接返回，不碰交易所。
   兜底单**比策略止损更宽**，正常路径永不触发，排除它不影响结果。
3. `_save_snapshot()` → no-op（只影响落盘，不影响交易）。
4. 冷启动**空仓**（与生产一致：`rebuild()` 之后 `state.pos = 0`）。

⚠️ 与实盘不可比的地方（必须知道）
- **仓位规模**：`--sizing fixed`（默认）= 权益全仓，与 czsc 回测口径一致；
  `--sizing risk` = `权益 × risk% ÷ 止损%`（1%/5% ⇒ 只有 1/5），**实盘服务用的是这个**。
  两种口径的收益率**不可比**（后者约为前者的 1/5），但各自内部的 A/B 是干净的。
- **手续费**：`DryRunBroker` 用 5 bp/往返；币安合约实测 taker 8 bp/往返。
- **不建模**：滑点、资金费率、强平。

用法
----
    python3 backtest_risk.py --csv btc_30m.csv --freq 120分钟 --trail 0
    python3 backtest_risk.py --csv btc_30m.csv --freq 120分钟 --trail 5 --json
"""

from __future__ import annotations

import argparse
import json
import sys
import tempfile
from datetime import datetime
from pathlib import Path

import pandas as pd

sys.path.insert(0, str(Path(__file__).resolve().parent))

import live_loop as ll                                        # noqa: E402
from crypto_adapter import build_bars, resolve_freq           # noqa: E402
from czsc import RawBar                                       # noqa: E402
from live_loop import LiveLoop, LoopState                     # noqa: E402
from live_runner import (                                     # noqa: E402
    WARMUP_BARS,
    DryRunBroker,
    build_trader,
)
from risk import (                                            # noqa: E402
    RiskLimits,
    RiskManager,
    check_bars_continuity,
    risk_first_notional,
)


class _Clock(datetime):
    """`datetime.now()` 返回**当前 K 线的 dt**（见模块 docstring 第 1 条）。"""

    _now: datetime | None = None

    @classmethod
    def now(cls, tz=None):
        return cls._now


_BAR_FIELDS = ("symbol", "dt", "freq", "id", "open", "close", "high", "low",
               "vol", "amount")


def _bar_at(bar, close: float):
    """复制一根 K 线但换掉 `close` —— 用于在同一根 K 线内注入盘中采样价。

    `RawBar` 是 PyO3 原生类，只能按构造字段重建（`to_dict()` 多出的
    `solid` / `upper` / `lower` 是派生属性，传回去会 `TypeError`）。
    """
    d = {k: getattr(bar, k) for k in _BAR_FIELDS}
    d["close"] = float(close)
    return RawBar(**d)


def _path(bar, ticks: str, order: str = "hl") -> list[float]:
    """一根 K 线内要喂给 `tick()` 的价格序列。

    `close`（默认）：只喂收盘价 —— **零假设**，且与生产一致
    （`tick()` 里 `price = bars[-1].close`）。缺点是 `best_price` 只按收盘价推进，
    会**低估**移动止损在实盘中的收紧程度（实盘每 60s 采样一次，2 小时 120 个点）。

    `ohlc`：`[close, high, low]`（或 `--path lh` 交换后两点）—— 先按收盘价做决策
    （**成交价与 `close` 模式一致**，避免把「成交价」和「盘中极值」两个变量混在一起），
    再补两个盘中采样点更新 `best_price` 并重判止损。

    ⚠️ **H/L 的先后顺序会改变结果，且对不同方向的作用相反**：
    `hl`（先高后低）对**多头**是悲观的（高点先抬高 `best_price`，低点再打止损），
    对**空头**是乐观的（低点来得晚，止损价还没跟上）。`lh` 反之。
    ⇒ 两种都跑，把 trail 的影响夹在上下界之间；单跑一种会被质疑「顺序是挑过的」。
    """
    if ticks == "close":
        return [float(bar.close)]
    a, b = (bar.high, bar.low) if order == "hl" else (bar.low, bar.high)
    return [float(bar.close), float(a), float(b)]


def replay(csv_path: str, freq: str, equity: float, ticks: str, sizing: str,
           limits_kw: dict, warm_bars: int = WARMUP_BARS,
           order: str = "hl") -> dict:
    df = pd.read_csv(csv_path)
    bars, base = build_bars(df, freq)
    step = int((bars[1].dt - bars[0].dt).total_seconds())
    d = check_bars_continuity([b.dt for b in bars], step)
    if not d.allow:
        raise SystemExit(f"❌ K 线不连续，先修数据：{d.reason}")

    warm = min(warm_bars, len(bars) // 2)
    if len(bars) - warm < 20:
        raise SystemExit(f"❌ 预热后只剩 {len(bars) - warm} 根，不足以回放")

    # 单笔仓位规模：`fixed` = 权益全仓（与 czsc 回测口径一致）；
    # `risk` = 权益 × risk% ÷ 止损%（实盘服务用的就是这个）。
    # ⚠️ 两者的收益率**不可比**，但各自内部的 A/B 是干净的。
    sz = risk_first_notional(equity, limits_kw["risk_pct"],
                             limits_kw["max_loss_per_trade_pct"] / 100)
    notional = equity if sizing == "fixed" else sz.notional

    trader = build_trader("X", freq, freq, max_count=len(bars) + 10)
    for b in bars[:warm]:
        trader.update(b)

    # ---- 组装 LiveLoop：跳过 __init__（它要连交易所），其余属性照生产填 ----
    lp = LiveLoop.__new__(LiveLoop)
    lp.args = argparse.Namespace(sizing=sizing, equity=equity,
                                 max_loss=limits_kw["max_loss_per_trade_pct"])
    lp.log = lambda *a, **k: None
    lp.err_log = lambda *a, **k: None
    lp.freq = freq
    lp.symbol = "X"
    lp.step_sec = step
    lp.notional = notional
    lp.sizing = None if sizing == "fixed" else sz
    lp.fut = False                       # ⇒ `_sync_protection()` 直接返回
    lp.backstop_mult = 1.5
    lp._protect_key = None
    lp._protect_tick = 0
    lp.trader = trader
    lp.broker = DryRunBroker(initial_equity=notional, capital=equity)
    lp.risk = RiskManager(limits=RiskLimits(**limits_kw), initial_equity=equity,
                          log=lambda *a, **k: None)
    lp.state = LoopState(last_bar_dt=bars[warm - 1].dt.isoformat(sep=" "))
    lp.state_dir = Path(tempfile.mkdtemp())
    lp._save_snapshot = lambda: None     # 只影响落盘

    # 平仓盈亏序列 —— 直接用风控自己的记账入口，不另算一套口径
    closes: list[float] = []
    _orig_on_close = lp.risk.on_close

    def _on_close(dt, pnl):
        closes.append(float(pnl))
        _orig_on_close(dt, pnl)

    lp.risk.on_close = _on_close

    cursor = [warm - 1]
    _px = [float(bars[warm].close)]

    def _fetch(n: int) -> list:
        j = cursor[0]
        return bars[max(0, j - n + 1):j] + [_bar_at(bars[j], _px[0])]

    lp._fetch = _fetch

    eq_curve: list[float] = [equity]
    actions: dict[str, int] = {}
    old_clock = ll.datetime
    ll.datetime = _Clock
    try:
        for i in range(warm, len(bars)):
            cursor[0] = i
            _Clock._now = bars[i].dt
            for p in _path(bars[i], ticks, order):
                _px[0] = p
                act = lp.tick()
                actions[act] = actions.get(act, 0) + 1
                eq_curve.append(lp.broker.equity())
    finally:
        ll.datetime = old_clock

    eq = lp.broker.equity()
    peak, mdd = equity, 0.0
    for e in eq_curve:
        peak = max(peak, e)
        mdd = max(mdd, (peak - e) / peak * 100)

    stops = {"初始": 0, "保本": 0, "移动": 0}
    kinds: dict[str, int] = {}
    for ev in lp.risk.events:
        kinds[ev.kind] = kinds.get(ev.kind, 0) + 1
        if ev.kind == "stop_loss":
            for k in stops:
                if k in ev.detail:
                    stops[k] += 1
                    break

    return {
        "freq": freq, "base_freq": base, "ticks": ticks, "sizing": sizing,
        "notional": notional, "leverage": None if sizing == "fixed" else sz.leverage,
        "bars": len(bars), "warm": warm, "replayed": len(bars) - warm,
        "equity0": equity, "equity1": eq,
        "return_pct": (eq / equity - 1) * 100,
        "max_dd_pct": mdd,
        "fills": len(lp.broker.fills),
        "closes": len(closes),
        "win_pct": (sum(1 for c in closes if c > 0) / len(closes) * 100
                    if closes else 0.0),
        "avg_pnl": (sum(closes) / len(closes)) if closes else 0.0,
        "pnl_sum": sum(closes),
        "fees": lp.broker.fees_paid,
        "stops": stops,
        "n_stops": sum(stops.values()),
        "halted": lp.risk.halted,
        "events": kinds,
        "actions": actions,
    }


def _limits(a) -> dict:
    return {
        "max_drawdown_pct": a.max_drawdown,
        "max_loss_per_trade_pct": a.max_loss,
        "max_trades_per_day": a.max_trades_day,
        "max_notional_pct": a.max_notional_pct,
        "risk_pct": a.risk_pct,
        "daily_loss_cap_pct": a.daily_loss_cap,
        "degrade_after_losses": a.degrade_after_losses,
        "degrade_factor": a.degrade_factor,
        "take_profit_pct": a.take_profit,
        "breakeven_after_pct": a.breakeven_after,
        "trail_pct": a.trail,
        "fee_buffer_pct": a.fee_buffer,
        "reentry_cooldown_min": a.reentry_cooldown,
    }


def main() -> None:
    ap = argparse.ArgumentParser(description="带风控层的 CSV 回放回测")
    ap.add_argument("--csv", required=True)
    ap.add_argument("--freq", default="120分钟")
    ap.add_argument("--equity", type=float, default=4_500.0)
    ap.add_argument("--warm", type=int, default=WARMUP_BARS)
    ap.add_argument("--ticks", choices=["close", "ohlc"], default="close",
                    help="每根 K 线喂几个价：close（零假设）/ ohlc（补盘中极值）")
    ap.add_argument("--path", choices=["hl", "lh"], default="hl",
                    help="ohlc 模式下 H/L 的先后顺序（对多空的作用相反，两种都跑可夹出上下界）")
    ap.add_argument("--sizing", choices=["fixed", "risk"], default="fixed",
                    help="fixed = 权益全仓（与 czsc 回测口径一致）；"
                         "risk = 权益 × risk%% ÷ 止损%%（实盘服务用的就是这个）")
    # 与 live_loop.py 同名同默认，保证「同一个配置」可以在两边复现
    ap.add_argument("--max-drawdown", type=float, default=20.0)
    ap.add_argument("--max-loss", type=float, default=5.0)
    ap.add_argument("--max-trades-day", type=int, default=12)
    ap.add_argument("--max-notional-pct", type=float, default=100.0)
    ap.add_argument("--risk-pct", type=float, default=1.0)
    ap.add_argument("--daily-loss-cap", type=float, default=5.0)
    ap.add_argument("--degrade-after-losses", type=int, default=3)
    ap.add_argument("--degrade-factor", type=float, default=0.5)
    ap.add_argument("--take-profit", type=float, default=0.0)
    ap.add_argument("--breakeven-after", type=float, default=0.0)
    ap.add_argument("--trail", type=float, default=0.0)
    ap.add_argument("--fee-buffer", type=float, default=0.12)
    ap.add_argument("--reentry-cooldown", type=float, default=0.0)
    ap.add_argument("--json", action="store_true", help="末尾多打一行机器可读 JSON")
    args = ap.parse_args()

    freq, warn = resolve_freq(args.freq)
    if warn:
        print(f"⚠️  {warn}")

    r = replay(args.csv, freq, args.equity, args.ticks, args.sizing,
               _limits(args), args.warm, args.path)

    lev = f"  杠杆 {r['leverage']}×" if r["leverage"] else ""
    print(f"{args.csv}  {freq}  ticks={r['ticks']}"
          f"{'/' + args.path if args.ticks == 'ohlc' else ''}  sizing={r['sizing']}"
          f"（名义 {r['notional']:,.0f}{lev}）")
    print(f"  预热 {r['warm']} 根 / 回放 {r['replayed']} 根")
    print(f"  trail={args.trail}%  保本={args.breakeven_after}%  "
          f"止盈={args.take_profit}%  冷却={args.reentry_cooldown}min")
    print(f"  末权益 {r['equity1']:,.2f}（初始 {r['equity0']:,.0f}）"
          f"  收益率 {r['return_pct']:+.2f}%  最大回撤 {r['max_dd_pct']:.2f}%")
    print(f"  成交 {r['fills']} 笔 / 平仓 {r['closes']} 次  "
          f"胜率 {r['win_pct']:.1f}%  平均每笔 {r['avg_pnl']:+,.2f}"
          f"  手续费合计 {r['fees']:,.2f}")
    print(f"  止损 {r['n_stops']} 次"
          f"（初始 {r['stops']['初始']} / 保本 {r['stops']['保本']}"
          f" / 移动 {r['stops']['移动']}）  熔断={'是' if r['halted'] else '否'}")
    print(f"  风控事件 {r['events']}")
    print(f"  tick 动作 {r['actions']}")

    if args.json:
        print("JSON " + json.dumps(r, ensure_ascii=False))


if __name__ == "__main__":
    main()

"""上线前必过：实盘路径一致性检验。

为什么必须做
------------
czsc 的回测与实盘走**两条不同的代码路径**：

  backtest()  →  czsc-trader::engine_v2::UnifiedExecEngine
                  其中硬编码 `const INIT_N: usize = 500`
                  （crates/czsc-trader/src/engine_v2/runtime/executor.rs:119）
                  ⇒ **前 500 根 K 线只做预热，不产生任何信号**，Python 侧无法调小。

  实盘/增量   →  CzscTrader.update(bar) 逐根推进，没有 INIT_N 限制。

后果：两条路径产出**不同的交易序列**，回测数字不能直接当作实盘预期。
实测（BTCUSDT 120分钟，2025-09-30 → 2026-09-30）：
    回测 348 笔 / 增量 392 笔；按开仓时间对齐后 347/347 逐笔完全相同
    ⇒ 差异纯粹是「回测丢掉了前 500 根 K 线对应的 45 笔」，信号逻辑本身一致。

本脚本把这套检验自动化，并额外验证三项实盘必需的工程属性。

用法
----
    python3 live_parity_test.py --csv btc_30m.csv --freq 120分钟 --symbol BTCUSDT

退出码 0 表示信号层一致（可上线）；非 0 表示存在不一致，先查清再上线。
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

import numpy as np
import pandas as pd
import pyarrow.ipc as ipc

sys.path.insert(0, str(Path(__file__).resolve().parent))

from czsc import (  # noqa: E402
    BarGenerator,
    CzscStrategyBase,
    CzscTrader,
    Event,
    Position,
    derive_signals_config,
)
from crypto_adapter import build_bars, crypto_position_params, resolve_freq  # noqa: E402

FEE_BP = 5.0


def make_pos(symbol: str, freq: str) -> Position:
    interval, timeout = crypto_position_params(freq)
    return Position(
        name=f"{freq}笔非多即空", symbol=symbol,
        opens=[
            Event.load({"operate": "开多",
                        "signals_all": [f"{freq}_D1_表里关系V230101_向上_任意_任意_0"]}),
            Event.load({"operate": "开空",
                        "signals_all": [f"{freq}_D1_表里关系V230101_向下_任意_任意_0"]}),
        ],
        exits=[], interval=interval, timeout=timeout, stop_loss=1000,
    )


def norm(df: pd.DataFrame) -> pd.DataFrame:
    """统一类型后取可比字段。

    Position.pairs 走 Python 通道时时间戳是字符串、方向带引号；
    backtest() 走 Arrow 通道是真正的 Timestamp —— 必须先统一再比较。
    """
    keep = [c for c in ("开仓时间", "平仓时间", "交易方向", "开仓价格", "平仓价格",
                        "盈亏比例", "持仓K线数") if c in df.columns]
    out = df[keep].copy()
    for c in ("开仓时间", "平仓时间"):
        if c in out.columns:
            out[c] = pd.to_datetime(out[c].astype(str).str.strip('"'))
    if "交易方向" in out.columns:
        out["交易方向"] = out["交易方向"].astype(str).str.strip('"')
    for c in ("开仓价格", "平仓价格", "盈亏比例", "持仓K线数"):
        if c in out.columns:
            out[c] = pd.to_numeric(out[c], errors="coerce").astype(float).round(4)
    return out.sort_values("开仓时间").reset_index(drop=True)


def metrics(pairs: pd.DataFrame, label: str) -> dict:
    g = pairs["盈亏比例"].to_numpy()
    n = g - FEE_BP
    w, l = n[n > 0], n[n <= 0]
    cum = np.cumsum(n) / 100.0
    peak = np.maximum.accumulate(cum)
    return {"口径": label, "n": len(n), "胜率_毛%": round(100.0 * (g > 0).mean(), 2),
            "盈亏比": round(w.mean() / abs(l.mean()), 2) if len(l) else None,
            "毛期望_bp": round(g.mean(), 2), "净期望_bp": round(n.mean(), 2),
            "单利累计%": round(float(cum[-1]), 2),
            "最大回撤%": round(float(np.max(peak - cum)), 2)}


def main() -> None:
    ap = argparse.ArgumentParser(description="实盘路径一致性检验")
    ap.add_argument("--csv", required=True, help="基础周期行情 CSV（如 btc_30m.csv）")
    ap.add_argument("--freq", default="120分钟", help="策略目标周期")
    ap.add_argument("--symbol", default="BTCUSDT")
    args = ap.parse_args()

    freq, warn = resolve_freq(args.freq)
    if warn:
        print(f"⚠️  {warn}")

    df = pd.read_csv(args.csv)
    target_bars, base = build_bars(df, freq)
    print(f"数据：{len(df)} 根 {base} → {len(target_bars)} 根 {freq}")
    print()

    # ---------- 基准：批量回测 ----------
    class ChanStrategy(CzscStrategyBase):
        @property
        def positions(self) -> list[Position]:
            return [make_pos(self.symbol, freq)]

    st = ChanStrategy(symbol=args.symbol)
    with ipc.open_file(st.backtest(target_bars, sdt=None).pairs_arrow) as reader:
        bt = norm(reader.read_all().to_pandas())

    # ---------- T1：增量路径（实盘同源） ----------
    pos = make_pos(args.symbol, freq)
    conf = derive_signals_config(pos.unique_signals)
    bg = BarGenerator(base_freq=freq, freqs=[freq], max_count=len(target_bars) + 10)
    trader = CzscTrader(bg, [pos], conf)
    flips = 0
    for bar in target_bars:
        trader.update(bar)
        if trader.pos_changed:
            flips += 1
    lp = trader.get_position(f"{freq}笔非多即空")
    live = norm(pd.DataFrame(lp.pairs)) if lp else pd.DataFrame()

    # ---------- 对齐比较 ----------
    m = bt.merge(live, on="开仓时间", suffixes=("_bt", "_live"))
    cols = [c for c in ("平仓时间", "开仓价格", "平仓价格", "盈亏比例") if c in m.columns]
    ok = all((m[f"{c}_bt"] == m[f"{c}_live"]).all() for c in cols) and len(m) > 0
    only_bt = sorted(set(bt["开仓时间"]) - set(live["开仓时间"]))
    only_live = sorted(set(live["开仓时间"]) - set(bt["开仓时间"]))

    print("=" * 84)
    print("T1  增量路径（实盘同源） vs 批量回测")
    print("=" * 84)
    print(pd.DataFrame([metrics(bt, "backtest()"), metrics(live, "CzscTrader 增量")])
          .to_string(index=False))
    print()
    print(f"  回测 {len(bt)} 笔 / 增量 {len(live)} 笔 / pos_changed {flips} 次")
    print(f"  按开仓时间对齐 {len(m)} 笔，四个字段逐笔相同：{'是 ✅' if ok else '否 ❌'}")
    print(f"  仅回测有 {len(only_bt)} 笔" + (f"（最早 {only_bt[0]}）" if only_bt else ""))
    print(f"  仅增量有 {len(only_live)} 笔" + (f"（最早 {only_live[0]}）" if only_live else ""))
    if ok and len(only_live) > 0 and len(only_bt) <= 1:
        print("  ⇒ 信号逻辑一致；差异来自回测硬编码的 500 根预热（INIT_N）✅")
    print()

    # ---------- T2：热启动 ----------
    half = len(target_bars) // 2
    bg2 = BarGenerator(base_freq=freq, freqs=[freq], max_count=len(target_bars) + 10)
    t2 = CzscTrader(bg2, [make_pos(args.symbol, freq)], derive_signals_config(
        make_pos(args.symbol, freq).unique_signals))
    for bar in target_bars[:half]:
        t2.update(bar)
    snap = t2.dump_state()
    t3 = CzscTrader.restore_state(snap)
    for bar in target_bars[half:]:
        t3.update(bar)
    p3 = t3.get_position(f"{freq}笔非多即空")
    hot = norm(pd.DataFrame(p3.pairs)) if p3 else pd.DataFrame()

    bg3 = BarGenerator(base_freq=freq, freqs=[freq], max_count=len(target_bars) + 10)
    t4 = CzscTrader(bg3, [make_pos(args.symbol, freq)], derive_signals_config(
        make_pos(args.symbol, freq).unique_signals))
    for bar in target_bars:
        t4.update(bar)
    p4 = t4.get_position(f"{freq}笔非多即空")
    plain = norm(pd.DataFrame(p4.pairs)) if p4 else pd.DataFrame()

    print("=" * 84)
    print("T2  dump_state / restore_state 热启动（断线重启用）")
    print("=" * 84)
    print(f"  快照大小 {len(snap):,} bytes；续跑 {len(hot)} 笔，一次性喂完 {len(plain)} 笔")
    print(f"  两者一致：{'是 ✅（零重放热启动可用）' if plain.equals(hot) else '否 ❌'}")
    print()

    # ---------- T3：幂等 ----------
    bg5 = BarGenerator(base_freq=freq, freqs=[freq], max_count=len(target_bars) + 10)
    t5 = CzscTrader(bg5, [make_pos(args.symbol, freq)], derive_signals_config(
        make_pos(args.symbol, freq).unique_signals))
    for bar in target_bars:
        t5.update(bar)
        t5.update(bar)   # 模拟断线重连时重复推送同一根
    p5 = t5.get_position(f"{freq}笔非多即空")
    dup = norm(pd.DataFrame(p5.pairs)) if p5 else pd.DataFrame()

    print("=" * 84)
    print("T3  重复喂同一根 K 线（断线重连重放）")
    print("=" * 84)
    print(f"  每根喂 2 次 → {len(dup)} 笔，与正常喂法一致："
          f"{'是 ✅（幂等，可安全重放）' if plain.equals(dup) else '否 ❌（需自己去重）'}")

    sys.exit(0 if ok else 1)


if __name__ == "__main__":
    main()

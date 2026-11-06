"""跨标的一致性验证 —— 判断「某个周期的正期望」是策略性质还是单标的偶然。

用法：
    python3 cross_asset_validation.py --symbols BTCUSDT,ETHUSDT,SOLUSDT \
        --periods 30分钟,60分钟,120分钟,日线 --sdt 20250930 --edt 20260930 \
        --outdir ./cross --fee-bp 5

为什么必须做这一步：
    单标的回测的点估计极易假阳性（多重比较 + 厚尾）。跨标的复现是最便宜的
    证伪手段 —— 只要有一个标的同周期反向，就不能称为「策略有效」。

数据源：czsc 自带 ccxt connector（币安 U 本位合约）。按目标周期自动选最省请求的
基础周期：日线用 1d，其余用 30m（30m 可整除合成 60/120/240分钟）。

输出：
    <outdir>/<symbol>_<周期>.csv   每个组合的交易明细
    <outdir>/summary.csv           全部组合的指标
    标准输出                        分币明细 + 合并三币的 t 检验 / bootstrap CI
"""

from __future__ import annotations

import argparse
import sys
from datetime import datetime, timedelta
from pathlib import Path

import numpy as np
import pandas as pd
import pyarrow.ipc as ipc
from scipy import stats

sys.path.insert(0, str(Path(__file__).resolve().parent))

from czsc import CzscStrategyBase, Event, Position  # noqa: E402
from czsc.connectors import ccxt_connector as cc  # noqa: E402
from crypto_adapter import (  # noqa: E402
    _FREQ_SECONDS,
    build_bars,
    crypto_position_params,
    resolve_freq,
)

# ★ 实测规律：回测预热期恒为 500 根 K 线（不分周期）。
#   对应 max_bi_num=50 笔 × 约 10 根/笔。不足 500 根时**静默返回 0 笔交易，不报错**。
#   实测（BTC，同一信号）：30分钟 首笔在数据起点后 10.4 天 / 60分钟 20.9 天 /
#   120分钟 41.7 天 / 日线 500.0 天 —— 换算成 K 线数分别是 500/500/501/500。
WARMUP_BARS = 500
# 拉数据时按 WARMUP_BARS × 该系数准备总量，保证扣掉预热后仍有足够可交易区间。
# （日线 500×2.5=1250 天 ≈ 3.4 年，扣掉 500 天预热剩约 750 根可交易日线）
_TOTAL_BARS_FACTOR = 2.5

_DAILY_FREQS = {"日线", "周线", "月线"}
_FREQ_BASE = {f: ("1d" if f in _DAILY_FREQS else "30m")
              for f in ("30分钟", "60分钟", "120分钟", "日线", "周线", "月线")}


def _base_period_for(freq: str) -> str:
    if freq in _FREQ_BASE:
        return _FREQ_BASE[freq]
    sec = {"15分钟": 900, "5分钟": 300, "1分钟": 60}.get(freq)
    return "5m" if sec else "30m"


def _warmup_days(freq: str) -> int:
    """为跨过 500 根预热、并留出等量可交易区间，所需的最少自然日（7×24 市场）。"""
    sec = _FREQ_SECONDS.get(freq)
    if not sec:
        return 0
    return int(np.ceil(WARMUP_BARS * _TOTAL_BARS_FACTOR * sec / 86400))


def _effective_sdt(freq: str, sdt: str, edt: str) -> tuple[str, str | None]:
    """若请求窗口不足以跨过 500 根预热，自动向前扩展起点。"""
    need = _warmup_days(freq)
    if need == 0:
        return sdt, None
    fmt = "%Y%m%d"
    edt_dt = datetime.strptime(edt, fmt)
    req_dt = datetime.strptime(sdt, fmt)
    earliest = edt_dt - timedelta(days=need)
    if req_dt > earliest:
        return earliest.strftime(fmt), (
            f"{freq} 回测有 500 根 K 线预热期，请求窗口太短会静默返回 0 笔交易。"
            f"已把起点从 {sdt} 自动提前到 {earliest.strftime(fmt)}"
        )
    return sdt, None


def load_or_fetch(symbol: str, period: str, sdt: str, edt: str, cache: Path) -> pd.DataFrame:
    cache.mkdir(parents=True, exist_ok=True)
    p = cache / f"{symbol.lower()}_{period}_{sdt}_{edt}.csv"
    if p.exists():
        return pd.read_csv(p)
    df = cc.get_raw_bars(symbol, period, sdt, edt, exchange="币安期货")
    df.to_csv(p, index=False)
    print(f"[FETCH] {p.name} shape={df.shape} {df['dt'].min()} -> {df['dt'].max()}", flush=True)
    return df


def run_backtest(df: pd.DataFrame, symbol: str, freq: str) -> pd.DataFrame:
    freq, _ = resolve_freq(freq)
    interval, timeout = crypto_position_params(freq)
    bars, _ = build_bars(df, freq)

    def build_pos(sym: str) -> Position:
        return Position(
            name=f"{freq}笔非多即空", symbol=sym,
            opens=[
                Event.load({"operate": "开多",
                            "signals_all": [f"{freq}_D1_表里关系V230101_向上_任意_任意_0"]}),
                Event.load({"operate": "开空",
                            "signals_all": [f"{freq}_D1_表里关系V230101_向下_任意_任意_0"]}),
            ],
            exits=[], interval=interval, timeout=timeout, stop_loss=1000,
        )

    class ChanStrategy(CzscStrategyBase):
        @property
        def positions(self) -> list[Position]:
            return [build_pos(self.symbol)]

    res = ChanStrategy(symbol=symbol).backtest(bars, sdt=None)
    with ipc.open_file(res.pairs_arrow) as reader:
        return reader.read_all().to_pandas()


def metrics(pairs: pd.DataFrame, fee_bp: float) -> dict:
    gross = pairs["盈亏比例"].to_numpy()
    net = gross - fee_bp
    win, loss = net[net > 0], net[net <= 0]
    cum = np.cumsum(net) / 100.0
    peak = np.maximum.accumulate(cum)
    return {
        "n": len(net),
        "胜率_毛%": 100.0 * (gross > 0).mean(),
        "胜率_净%": 100.0 * (net > 0).mean(),
        "盈亏比": (win.mean() / abs(loss.mean())) if len(loss) else np.nan,
        "毛期望_bp": gross.mean(),
        "净期望_bp": net.mean(),
        "单利累计%": cum[-1],
        "最大回撤%": float(np.max(peak - cum)),
        "首笔": pairs["开仓时间"].min(),
        "末笔": pairs["开仓时间"].max(),
    }


def boot_ci(x: np.ndarray, n_boot: int = 20_000, alpha: float = 0.05, seed: int = 20260930):
    rng = np.random.default_rng(seed)
    idx = rng.integers(0, len(x), size=(n_boot, len(x)))
    return np.percentile(x[idx].mean(axis=1), [100 * alpha / 2, 100 * (1 - alpha / 2)])


def main() -> None:
    ap = argparse.ArgumentParser(description="跨标的缠论信号一致性验证")
    ap.add_argument("--symbols", default="BTCUSDT,ETHUSDT,SOLUSDT")
    ap.add_argument("--periods", default="30分钟,60分钟,120分钟,日线")
    ap.add_argument("--sdt", default="20250930")
    ap.add_argument("--edt", default="20260930")
    ap.add_argument("--fee-bp", type=float, default=5.0, help="单笔往返手续费（基点）")
    ap.add_argument("--outdir", default="./cross")
    ap.add_argument("--cache", default=None, help="基础周期行情 CSV 缓存目录，默认 <outdir>/_cache")
    args = ap.parse_args()

    symbols = [s.strip().upper() for s in args.symbols.split(",") if s.strip()]
    periods = [p.strip() for p in args.periods.split(",") if p.strip()]
    outdir = Path(args.outdir)
    outdir.mkdir(parents=True, exist_ok=True)
    cache = Path(args.cache) if args.cache else outdir / "_cache"

    all_rows: list[dict] = []
    for freq in periods:
        target, warn = resolve_freq(freq)
        if warn:
            print(f"⚠️  {warn}")
        base_period = _base_period_for(target)
        fetch_sdt, widen = _effective_sdt(target, args.sdt, args.edt)
        if widen:
            print(f"⚠️  {widen}")
        rows, pooled = [], []
        print()
        print("=" * 110)
        print(f"周期 {target}（数据源 {base_period}，拉取 {fetch_sdt} → {args.edt}）")
        print("=" * 110)
        for sym in symbols:
            try:
                df = load_or_fetch(sym, base_period, fetch_sdt, args.edt, cache)
                pairs = run_backtest(df, sym, target)
            except Exception as e:  # 单标的失败不阻断整批
                print(f"  [ERR] {sym}: {type(e).__name__}: {str(e)[:70]}")
                continue
            if pairs.empty:
                print(f"  [SKIP] {sym}: 无交易产生 —— 多半是数据不足 "
                      f"{WARMUP_BARS} 根 K 线预热期（当前 {len(df)} 根 {base_period}，"
                      f"合成后不足）。加长 --sdt 或改用更细周期。")
                continue
            m = metrics(pairs, args.fee_bp)
            m.update({"标的": sym, "周期": target})
            rows.append(m)
            all_rows.append(m)
            pairs.to_csv(outdir / f"{sym}_{target}.csv", index=False)
            pooled.append((sym, pairs["盈亏比例"].to_numpy() - args.fee_bp))

        if not rows:
            continue
        cols = ["标的", "周期", "n", "胜率_毛%", "盈亏比", "毛期望_bp", "净期望_bp",
                "单利累计%", "最大回撤%", "首笔", "末笔"]
        print(pd.DataFrame(rows)[cols].to_string(index=False,
                                                 float_format=lambda v: f"{v:,.2f}"))
        if len(pooled) < 2:
            continue
        allnet = np.concatenate([x for _, x in pooled])
        t, p2 = stats.ttest_1samp(allnet, 0.0)
        p1 = p2 / 2 if t > 0 else 1 - p2 / 2
        lo, hi = boot_ci(allnet)
        same_sign = len({np.sign(x.mean()) for _, x in pooled}) == 1
        detail = "  ".join(f"{s}:{x.mean():+.2f}(n={len(x)})" for s, x in pooled)
        print(f"\n  分标的净期望  {detail}")
        print(f"  合并 n={len(allnet)}  净期望={allnet.mean():+.2f} bp  "
              f"胜率_净={100.0 * (allnet > 0).mean():.2f}%")
        print(f"  t={t:.3f} p(单尾)={p1:.4f} → {'显著' if p1 < 0.05 else '不显著'}")
        print(f"  bootstrap 95% CI=[{lo:.2f}, {hi:.2f}] bp → "
              f"{'跨 0，不显著' if lo < 0 < hi else '不跨 0，显著'}")
        print(f"  全部标的同号？{'是' if same_sign else '否 —— 不可称为策略有效'}")

    if all_rows:
        summary = pd.DataFrame(all_rows)
        summary.to_csv(outdir / "summary.csv", index=False)
        print(f"\n汇总已保存：{outdir / 'summary.csv'}")


if __name__ == "__main__":
    main()

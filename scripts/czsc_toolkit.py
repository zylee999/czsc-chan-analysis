"""czsc 缠论分析工具集 —— fetch / analyze / backtest / scan

用法：
    python3 czsc_toolkit.py fetch    --symbol BTCUSDT --period 1d --sdt 20240101 --edt 20260930
    python3 czsc_toolkit.py analyze  --csv btc_daily.csv --freq 日线
    python3 czsc_toolkit.py backtest --csv btc_30m.csv --freq 30分钟 --fee-bp 5
    python3 czsc_toolkit.py scan     --symbols BTCUSDT,ETHUSDT,SOLUSDT --period 1d --sdt 20240101 --edt 20260930

周期写法统一由 `crypto_adapter.resolve_freq` 处理：ccxt 代码（1d/4h）、
czsc 中文名（日线/120分钟）、中文别名（4小时）都能接受；
czsc 无法在 7×24 市场使用的 4h/6h 会自动降级到 120分钟并给出警告。

「数据周期」与「目标周期」由 `crypto_adapter.build_bars` 区分处理：
数据比目标更细时用 BarGenerator 真正合成，而不是把原始 K 线贴上目标标签。
默认从时间戳自动推断数据周期，也可用 `--base-freq` 显式声明。
"""

from __future__ import annotations

import argparse

import pandas as pd
import pyarrow.ipc as ipc

from czsc import CZSC, CzscStrategyBase, Event, Position
from czsc.connectors import ccxt_connector as cc

from crypto_adapter import build_bars, crypto_position_params, resolve_freq, to_ccxt_period


def _echo_warn(warn: str | None) -> None:
    if warn:
        print(f"⚠️  {warn}\n")


def _echo_resample(base: str, target: str, n_raw: int, n_out: int) -> None:
    if base != target:
        print(f"数据周期 {base} → 合成 {target}：{n_raw} 根 → {n_out} 根\n")


def cmd_fetch(args: argparse.Namespace) -> None:
    # 降级时同步降级拉取周期，保证拿到的数据能直接喂给 czsc 分析
    period, warn = to_ccxt_period(args.period)
    _echo_warn(warn)
    df = cc.get_raw_bars(args.symbol, period, args.sdt, args.edt, exchange=args.exchange)
    out = args.output or f"{args.symbol}_{period}.csv"
    df.to_csv(out, index=False)
    print(f"已保存 {out}  shape={df.shape}  {df['dt'].min()} -> {df['dt'].max()}")


def cmd_analyze(args: argparse.Namespace) -> None:
    freq, warn = resolve_freq(args.freq)
    _echo_warn(warn)

    df = pd.read_csv(args.csv)
    bars, base = build_bars(df, freq, args.base_freq)
    _echo_resample(base, freq, len(df), len(bars))

    c = CZSC(bars)
    print(f"K线 {len(c.bars_raw)}  分型 {len(c.fx_list)}  笔 {len(c.bi_list)}  中枢 {len(c.zs_list)}")

    print("\n最近 5 笔：")
    for bi in c.bi_list[-5:]:
        print(
            f"  {bi.direction.value} {bi.sdt:%Y-%m-%d %H:%M} -> {bi.edt:%Y-%m-%d %H:%M}  "
            f"{bi.change:+7.2%}  {bi.length:>3}根  SNR={bi.SNR:.2f}"
        )

    if c.zs_list:
        print("\n最近 3 个中枢：")
        for zs in c.zs_list[-3:]:
            print(
                f"  [{zs.sdt:%Y-%m-%d} -> {zs.edt:%Y-%m-%d}]  "
                f"[{zs.zd:,.0f}, {zs.zg:,.0f}]  中轴 {zs.zz:,.0f}"
            )

    ubi = c.ubi
    if ubi:
        print(
            f"\n未完成笔：方向={ubi.get('direction')}  "
            f"高={ubi.get('high'):,.0f}  低={ubi.get('low'):,.0f}"
        )


def cmd_backtest(args: argparse.Namespace) -> None:
    freq, warn = resolve_freq(args.freq)
    _echo_warn(warn)

    interval, timeout = crypto_position_params(freq)
    interval = args.interval if args.interval is not None else interval
    timeout = args.timeout if args.timeout is not None else timeout

    df = pd.read_csv(args.csv)
    bars, base = build_bars(df, freq, args.base_freq)
    _echo_resample(base, freq, len(df), len(bars))

    def build_pos(symbol: str) -> Position:
        opens = [
            Event.load(
                {
                    "operate": "开多",
                    "signals_all": [f"{freq}_D1_表里关系V230101_向上_任意_任意_0"],
                }
            ),
            Event.load(
                {
                    "operate": "开空",
                    "signals_all": [f"{freq}_D1_表里关系V230101_向下_任意_任意_0"],
                }
            ),
        ]
        return Position(
            name=f"{freq}笔非多即空",
            symbol=symbol,
            opens=opens,
            exits=[],
            interval=interval,
            timeout=timeout,
            stop_loss=1000,
        )

    class ChanStrategy(CzscStrategyBase):
        @property
        def positions(self) -> list[Position]:
            return [build_pos(self.symbol)]

    res = ChanStrategy(symbol=args.symbol).backtest(bars, sdt=args.sdt)

    with ipc.open_file(res.pairs_arrow) as reader:
        pairs = reader.read_all().to_pandas()

    p = pairs["盈亏比例"]
    n = len(p)
    if n == 0:
        print("无交易产生（检查 sdt 与数据范围是否重叠）")
        return

    wins, losses = p[p > 0], p[p <= 0]
    net = p.sum() - n * args.fee_bp
    print(f"周期            : {freq}   (interval={interval}s, timeout={timeout})")
    print(f"交易次数        : {n}")
    print(f"胜率            : {(p > 0).mean():.2%}  ({len(wins)} 胜 / {len(losses)} 负)")
    print(f"盈亏比          : {abs(wins.mean() / losses.mean()):.2f}")
    print(f"单笔期望        : {p.mean():+.2f} bp")
    print(f"平均持仓        : {pairs['持仓天数'].mean():.2f} 天")
    print(f"累计（未计费）  : {p.sum() / 100:+.2f}%")
    print(f"累计（扣 {args.fee_bp}bp/笔）: {net / 100:+.2f}%")

    if args.output:
        pairs.to_csv(args.output, index=False)
        print(f"明细已保存      : {args.output}")


def cmd_scan(args: argparse.Namespace) -> None:
    """多币种批量结构扫描 —— 加密场景最常用的入口。"""
    freq = resolve_freq(args.period)[0]
    period, warn = to_ccxt_period(args.period)
    _echo_warn(warn)

    symbols = [s.strip().upper() for s in args.symbols.split(",") if s.strip()]
    if not symbols:
        raise SystemExit("--symbols 不能为空")

    print(f"扫描 {len(symbols)} 个标的  周期={freq}（ccxt: {period}）  {args.sdt} → {args.edt}\n")
    rows = []
    for sym in symbols:
        try:
            df = cc.get_raw_bars(sym, period, args.sdt, args.edt)
            # 不传 base_freq：让 build_bars 从时间戳推断。拉取周期若与推断
            # 不符说明数据有问题，此时报错比静默分析更有价值。
            bars, _ = build_bars(df, freq)
            c = CZSC(bars)
            last = c.bi_list[-1] if c.bi_list else None
            ubi = c.ubi or {}
            rows.append(
                {
                    "标的": sym,
                    "K线": len(c.bars_raw),
                    "分型": len(c.fx_list),
                    "笔": len(c.bi_list),
                    "中枢": len(c.zs_list),
                    "最后笔": last.direction.value if last else "-",
                    "最后笔幅度": f"{last.change:+.2%}" if last else "-",
                    "未完成笔": ubi.get("direction", "-"),
                }
            )
        except Exception as e:  # 单个标失败不阻断整批
            rows.append({"标的": sym, "K线": f"ERR: {str(e)[:32]}"})

    out = pd.DataFrame(rows)
    print(out.to_string(index=False))

    if args.output:
        out.to_csv(args.output, index=False)
        print(f"\n已保存 {args.output}")


def main() -> None:
    parser = argparse.ArgumentParser(description="czsc 缠论分析工具集")
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_fetch = sub.add_parser("fetch", help="拉取真实行情并保存 CSV")
    p_fetch.add_argument("--symbol", default="BTCUSDT")
    p_fetch.add_argument("--period", default="1d", help="1m/5m/15m/30m/1h/2h/4h/1d")
    p_fetch.add_argument("--sdt", default="20240101")
    p_fetch.add_argument("--edt", default="20260930")
    p_fetch.add_argument("--exchange", default="币安期货", choices=["币安期货", "币安现货"])
    p_fetch.add_argument("-o", "--output")
    p_fetch.set_defaults(func=cmd_fetch)

    p_an = sub.add_parser("analyze", help="缠论结构 + 中枢分析")
    p_an.add_argument("--csv", required=True)
    p_an.add_argument("--freq", default="日线", help="目标周期，如 30分钟/120分钟/日线；4h 会降级为 120分钟")
    p_an.add_argument(
        "--base-freq",
        default=None,
        help="CSV 数据自身的周期；默认从时间戳推断，比目标细时自动合成",
    )
    p_an.set_defaults(func=cmd_analyze)

    p_bt = sub.add_parser("backtest", help="缠论信号回测")
    p_bt.add_argument("--csv", required=True)
    p_bt.add_argument("--freq", default="30分钟")
    p_bt.add_argument(
        "--base-freq",
        default=None,
        help="CSV 数据自身的周期；默认从时间戳推断，比目标细时自动合成",
    )
    p_bt.add_argument("--symbol", default="BTCUSDT")
    p_bt.add_argument("--sdt", default=None, help="回测起始，如 2025-10-01")
    p_bt.add_argument("--interval", type=int, default=None, help="同向开仓最小间隔（秒），默认按周期推断")
    p_bt.add_argument("--timeout", type=int, default=None, help="持仓超时（根数），默认按周期推断")
    p_bt.add_argument("--fee-bp", type=int, default=5, help="单笔往返手续费（基点），默认 5")
    p_bt.add_argument("-o", "--output", help="交易明细 CSV 落盘路径")
    p_bt.set_defaults(func=cmd_backtest)

    p_sc = sub.add_parser("scan", help="多币种批量结构扫描")
    p_sc.add_argument("--symbols", required=True, help="逗号分隔，如 BTCUSDT,ETHUSDT,SOLUSDT")
    p_sc.add_argument("--period", default="1d")
    p_sc.add_argument("--sdt", default="20240101")
    p_sc.add_argument("--edt", default="20260930")
    p_sc.add_argument("-o", "--output")
    p_sc.set_defaults(func=cmd_scan)

    args = parser.parse_args()
    try:
        args.func(args)
    except ValueError as e:
        # 周期/数据不匹配是用户输入问题，给一行可读信息而非 traceback
        raise SystemExit(f"错误: {e}") from None


if __name__ == "__main__":
    main()

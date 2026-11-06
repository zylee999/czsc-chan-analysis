"""资金费率成本：回测里**完全没算过**的一项成本。

为什么必须算
------------
本技能的回测数据来自 `ccxt_connector`，其默认 `exchange="币安期货"`（binanceusdm）
⇒ 用的是**合约价格**，却按**现货口径**记账：不扣资金费率。
实测（2026-10-01）：`btc_30m.csv` 的 close 与主网合约 30m K 线逐字段吻合，与现货不吻合。

永续合约每 8 小时（UTC 00:00 / 08:00 / 16:00）收付一次资金费：
  - 费率 > 0 时**多头付、空头收**
  - 持仓跨越几个结算点就收付几次

对本策略尤其致命：120分钟 平均持仓 0.93 天、日线 10.2 天，会跨越多个结算点。
且「涨了做空、跌了做多」的形态天然容易站在**付费**的一侧。

⚠️ 时区陷阱
-----------
回测 CSV 的时间戳是 **K 线收盘时间、以 UTC+8 表示**（实测：与主网合约 openTime 的
偏移恒为 −8.5h = −8h 时区 − 0.5h 的 30 分钟 K 线长度）。
而资金费率结算点是 **UTC** 的 00/08/16 点。⇒ 必须先 `t_utc = t_csv − 8h`。

用法
----
    /usr/local/bin/python3 funding_cost.py --dir <含 cross_final 的目录> [--fee 8]
"""

from __future__ import annotations

import argparse
import json
import ssl
import time
import urllib.error
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

import numpy as np
import pandas as pd

CACHE = Path.home() / ".czsc" / "funding_cache"
CST_TO_UTC_HOURS = 8          # CSV 时间戳是 UTC+8
FREQS = ["30分钟", "60分钟", "120分钟", "日线"]
SYMBOLS = ["BTCUSDT", "ETHUSDT", "SOLUSDT"]


def _ctx() -> ssl.SSLContext:
    try:
        import certifi
        return ssl.create_default_context(cafile=certifi.where())
    except ImportError:
        return ssl.create_default_context()


def fetch_funding(symbol: str, sdt: str = "20240601", edt: str = "20261001") -> pd.DataFrame:
    """拉取资金费率历史（分页，主网公开端点，无需凭证）。结果缓存到磁盘。"""
    CACHE.mkdir(parents=True, exist_ok=True)
    cache = CACHE / f"{symbol}_{sdt}_{edt}.json"
    if cache.exists():
        recs = json.loads(cache.read_text())
    else:
        ctx, out = _ctx(), []
        cur = int(datetime.strptime(sdt, "%Y%m%d").replace(tzinfo=timezone.utc).timestamp() * 1000)
        end = int(datetime.strptime(edt, "%Y%m%d").replace(tzinfo=timezone.utc).timestamp() * 1000)
        while cur < end:
            url = (f"https://fapi.binance.com/fapi/v1/fundingRate?symbol={symbol}"
                   f"&startTime={cur}&endTime={end}&limit=500")
            try:
                with urllib.request.urlopen(url, timeout=25, context=ctx) as r:
                    batch = json.loads(r.read())
            except urllib.error.HTTPError as e:
                raise RuntimeError(f"{symbol} 拉资金费率失败: {e.read().decode()}") from None
            if not batch:
                break
            out += batch
            nxt = batch[-1]["fundingTime"] + 1
            if nxt <= cur:
                break
            cur = nxt
            time.sleep(0.25)
        recs = out
        cache.write_text(json.dumps(recs))
    df = pd.DataFrame(recs)
    df["t"] = pd.to_datetime(df["fundingTime"], unit="ms", utc=True).dt.tz_localize(None)
    df["rate"] = df["fundingRate"].astype(float)
    return df[["t", "rate"]].drop_duplicates("t").sort_values("t").reset_index(drop=True)


def funding_bp(times: np.ndarray, cum: np.ndarray, a: np.ndarray, b: np.ndarray) -> np.ndarray:
    """每个区间 (a, b] 内的资金费率之和（小数）。times/cum 是结算点与其累积和。"""
    hi = np.searchsorted(times, b, side="right")
    lo = np.searchsorted(times, a, side="right")
    return cum[hi] - cum[lo]


def load_pairs(path: Path) -> pd.DataFrame:
    d = pd.read_csv(path)
    d["方向"] = d["交易方向"].astype(str).str.strip('"')
    d["g"] = pd.to_numeric(d["盈亏比例"], errors="coerce")
    for c in ("开仓时间", "平仓时间"):
        # CSV 是 UTC+8 的收盘时间 ⇒ 减 8 小时还原成 UTC
        d[c + "_utc"] = pd.to_datetime(d[c].astype(str).str.strip('"')) - pd.Timedelta(hours=CST_TO_UTC_HOURS)
    d["持仓天数"] = (d["平仓时间_utc"] - d["开仓时间_utc"]).dt.total_seconds() / 86400
    return d.dropna(subset=["g"])


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--dir", default=".")
    ap.add_argument("--fee", type=float, default=8.0, help="往返手续费 bp（合约 taker 默认 8）")
    args = ap.parse_args()
    src = Path(args.dir) / "cross_final"

    print("拉取资金费率（主网 fapi 公开端点）…")
    fund = {s: fetch_funding(s) for s in SYMBOLS}
    for s, f in fund.items():
        print(f"  {s}: {len(f)} 个结算点  {f['t'].min():%Y-%m-%d} → {f['t'].max():%Y-%m-%d}"
              f"  均值 {f['rate'].mean() * 10000:+.4f} bp/8h")

    rows = []
    for freq in FREQS:
        acc: list[pd.DataFrame] = []
        for sym in SYMBOLS:
            p = src / f"{sym}_{freq}.csv"
            if not p.exists():
                continue
            d = load_pairs(p)
            f = fund[sym]
            times = f["t"].to_numpy()
            cum = np.concatenate([[0.0], np.cumsum(f["rate"].to_numpy())])
            tot = funding_bp(times, cum, d["开仓时间_utc"].to_numpy(), d["平仓时间_utc"].to_numpy())
            # 多头付、空头收：多头 +，空头 −
            d["资金费_bp"] = np.where(d["方向"] == "多头", tot, -tot) * 10_000
            d["标的"] = sym
            d["周期"] = freq
            acc.append(d)
        if not acc:
            continue
        all_ = pd.concat(acc, ignore_index=True)
        g = all_["g"].to_numpy()
        fu = all_["资金费_bp"].to_numpy()
        rows.append({
            "周期": freq, "n": len(all_),
            "毛期望_bp": round(g.mean(), 2),
            "持仓均值_天": round(all_["持仓天数"].mean(), 2),
            "资金费均值_bp": round(fu.mean(), 2),
            "资金费中位_bp": round(float(np.median(fu)), 2),
            "资金费为负占比%": round(100 * (fu < 0).mean(), 1),
            f"净@{args.fee:.0f}bp+资金费": round(g.mean() - args.fee - fu.mean(), 2),
            f"净@{args.fee:.0f}bp（不含资金费）": round(g.mean() - args.fee, 2),
        })

    df = pd.DataFrame(rows)
    print(f"\n=== 资金费率成本（{args.fee:.0f} bp 往返手续费口径）===")
    print(df.to_string(index=False))
    print("\n注：「资金费为负占比」> 50% 说明策略整体站在**收**资金费的一侧（有利）。")


if __name__ == "__main__":
    main()

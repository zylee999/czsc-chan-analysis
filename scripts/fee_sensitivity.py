"""手续费敏感性：把回测的「5 bp/往返」假设换成交易所**实际**费率，看结论还剩多少。

实测费率（2026-10-01，Demo 账户）
--------------------------------
- 现货 `/api/v3/account` → `commissionRates = {"maker":"0.001","taker":"0.001"}`
  ⇒ **10 bp/边、往返 20 bp**
- 合约 `/fapi/v1/commissionRate` → `makerCommissionRate="0.0002"`、`takerCommissionRate="0.0004"`
  ⇒ **maker 2 bp/边（往返 4 bp）、taker 4 bp/边（往返 8 bp）**

合约费率只有现货的 1/5 ~ 1/2.5，且**合约能做空**（现货不能）。

用法
----
    /usr/local/bin/python3 fee_sensitivity.py --dir <含 cross_final 的目录>
"""

from __future__ import annotations

import argparse
from pathlib import Path

import numpy as np
import pandas as pd

# (往返 bp, 标签)。前两档是合约实测，后两档是现货实测。
FEE_LEVELS: list[tuple[float, str]] = [
    (4.0, "合约maker"),
    (8.0, "合约taker"),
    (10.0, "现货BNB抵扣"),
    (20.0, "现货VIP0"),
]
FREQS = ["30分钟", "60分钟", "120分钟", "日线"]
SYMBOLS = ["BTCUSDT", "ETHUSDT", "SOLUSDT"]


def load(path: Path) -> pd.DataFrame:
    df = pd.read_csv(path)
    df["g"] = pd.to_numeric(df["盈亏比例"], errors="coerce")
    df["方向"] = df["交易方向"].astype(str).str.strip('"')
    return df.dropna(subset=["g"])


def t_stat(x: np.ndarray) -> float:
    if len(x) < 2:
        return float("nan")
    se = x.std(ddof=1) / np.sqrt(len(x))
    return float(x.mean() / se) if se else float("nan")


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--dir", default=".", help="含 cross_final/ 的目录")
    args = ap.parse_args()
    src = Path(args.dir) / "cross_final"

    rows, side_rows = [], []
    for freq in FREQS:
        pooled: list[np.ndarray] = []
        for sym in SYMBOLS:
            f = src / f"{sym}_{freq}.csv"
            if not f.exists():
                continue
            d = load(f)
            g = d["g"].to_numpy()
            pooled.append(g)
            rows.append({"范围": sym, "周期": freq, "n": len(g), "毛期望_bp": round(g.mean(), 2),
                         **{lab: round(g.mean() - fee, 2) for fee, lab in FEE_LEVELS}})
            for side, sub in d.groupby("方向"):
                side_rows.append({"周期": freq, "方向": side, "n": len(sub),
                                  "毛期望_bp": round(sub["g"].mean(), 2)})
        if pooled:
            allg = np.concatenate(pooled)
            rows.append({"范围": "三币合并", "周期": freq, "n": len(allg),
                         "毛期望_bp": round(allg.mean(), 2), "t": round(t_stat(allg), 2),
                         **{lab: round(allg.mean() - fee, 2) for fee, lab in FEE_LEVELS}})

    df = pd.DataFrame(rows)
    cols = ["范围", "周期", "n", "毛期望_bp", "t"] + [lab for _, lab in FEE_LEVELS]
    df = df.reindex(columns=[c for c in cols if c in df.columns])
    print("=== 净期望（bp），列名即往返手续费口径 ===")
    print(df.to_string(index=False))

    sd = pd.DataFrame(side_rows)
    piv = sd.pivot_table(index="周期", columns="方向", values="毛期望_bp",
                         aggfunc="mean").reindex(FREQS)
    print("\n=== 多空拆解（毛期望 bp，三币平均）—— 合约能做空，现货不能 ===")
    print(piv.to_string())

    pooled_only = df[df["范围"] == "三币合并"]
    print("\n判据：净期望 > 0 且 |t| > 2 才算「有戏」。")
    for fee, lab in FEE_LEVELS:
        n_pos = int((pooled_only[lab] > 0).sum())
        print(f"  {lab:>12}（往返 {fee:>4.0f} bp）：{n_pos}/{len(pooled_only)} 个周期净期望为正"
              + ("  ← 全部为负" if n_pos == 0 else ""))


if __name__ == "__main__":
    main()

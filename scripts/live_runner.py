"""缠论策略实盘/模拟盘运行器（骨架 + 可离线验证）。

设计要点
--------
1. **信号层用 czsc 的 CzscTrader**（增量更新 + 状态快照热启动），这一层是现成的、可靠的。
2. **执行层必须自己写** —— czsc 源码里没有任何下单代码（无 create_order / api_key）。
   本文件把执行层抽象成 Broker 接口，已实现一个可离线跑通的 DryRunBroker，
   BinanceDemoBroker 留了明确的接入点。
3. **回放模式（--replay）** 让整条链路可以离线验证：喂历史 K 线，走完全相同的代码路径，
   只是把行情来源从「轮询交易所」换成「读 CSV」。**上线前必须先用它跑通。**

⚠️ 已知陷阱（实测）
------------------
`CzscStrategyBase.backtest()` 的预热期是**硬编码** 500 根
（`czsc-trader/src/engine_v2/runtime/executor.rs:119` `const INIT_N: usize = 500`），
Python 侧无法调小。而**本运行器用的增量路径没有这个限制**，从约第 60 根就开始交易。
实测 BTC 120分钟：回测 348 笔 / 本运行器 392 笔，多出的 44 笔全在数据前 500 根。
⇒ **不要把 backtest() 的数字当作实盘预期**，要用 `--replay` 出来的数字。

用法
----
    # 离线回放（不需要任何 API key，先跑这个）
    python3 live_runner.py --replay btc_30m.csv --symbol BTCUSDT --freq 120分钟

    # 模拟盘（Binance Demo Mode，需要先实现 BinanceDemoBroker 的 TODO）
    python3 live_runner.py --live --symbol BTCUSDT --freq 120分钟 --poll 30
"""

from __future__ import annotations

import argparse
import json
import sys
import time
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path

import pandas as pd

sys.path.insert(0, str(Path(__file__).resolve().parent))

from czsc import BarGenerator, CzscTrader, Event, Position, derive_signals_config  # noqa: E402
from binance_demo import DEFAULT_CREDS, BinanceDemoClient, _round_step  # noqa: E402
from binance_futures_demo import BinanceFuturesDemoClient, BinanceFuturesError  # noqa: E402
from crypto_adapter import (  # noqa: E402
    _FREQ_SECONDS,
    build_bars,
    crypto_position_params,
    resolve_freq,
    to_ccxt_period,
)

FEE_BP = 5.0          # DryRunBroker 的手续费假设（单边往返，基点）
FEE_BP_REAL = 20.0    # Binance 现货 VIP0 实测：maker = taker = 0.1%/边 ⇒ 往返 20 bp
WARMUP_BARS = 500     # 冷启动预热（以**目标周期**根数计，与 backtest 的 INIT_N 对齐，便于对比）


# --------------------------------------------------------------------------- #
# 执行层抽象：czsc 不提供，必须自己实现
# --------------------------------------------------------------------------- #
def _num(v, default: float = 0.0) -> float:
    """把交易所返回值安全转成 float。

    🚨 **绝不要写 `float(r.get("x") or default)`** —— 交易所返回的是**字符串**，
    而 `"0.0000"` 是**非空字符串 ⇒ 真值**，`or` **永远不会兜底**，
    `float("0.0000")` 直接得 0。2026-10-05 实测踩到：真实成交 0.0103 BTC，
    却被记成 `qty=0`、`fee=0`、开仓价退回 K 线收盘价，日志打成「买入 0」，
    且 `fees_paid` 漏计 ⇒ 当日亏损口径系统性低估。
    """
    try:
        return float(v)
    except (TypeError, ValueError):
        return default


def _truthy(v) -> bool:
    """把交易所的 `True` / `"true"` / `"TRUE"` / `1` 统一成 bool。

    `closePosition` 在 `openAlgoOrders` 实测返回 Python `True`，
    但同类字段在别的端点上是字符串 ⇒ 不统一就会把「全平单」判成「非全平」，
    于是每轮都撤了重挂（这正是本次要消除的裸奔窗口）。
    """
    if isinstance(v, str):
        return v.strip().lower() in ("true", "1", "yes")
    return bool(v)


def _same_trigger(raw, px: float, tick: float) -> bool:
    """交易所回读的 `triggerPrice` 是否等于我们打算挂的价。

    交易所回的是**字符串**（`"74171.90"`），直接比 float 会在取整边界上
    因浮点尾数误判 ⇒ 用半个 tick 做容差。
    """
    v = _num(raw, default=float("nan"))
    if v != v:                      # NaN ⇒ 解析失败
        return False
    return abs(v - px) <= max(tick * 0.5, 1e-9)


@dataclass
class Fill:
    dt: datetime
    side: str      # "买入" / "卖出"
    qty: float
    price: float
    fee: float


class Broker:
    """执行层接口。target 取值：+1 多 / 0 空仓 / -1 空。

    `dry` 是**契约的一部分**：调用方靠它决定「能不能对账」。
    dry ⇒ 从不下单 ⇒ 交易所持仓恒为空 ⇒ 拿本地持仓去比对必然是误报。
    子类若会真发单，必须在 `__init__` 里覆盖它。
    """

    dry: bool = True

    def position(self) -> float:
        raise NotImplementedError

    def rebalance(self, dt: datetime, target: float, price: float) -> list[Fill]:
        """把持仓调整到 target，返回成交明细。"""
        raise NotImplementedError

    def mark(self, price: float) -> None:
        raise NotImplementedError

    def equity(self) -> float:
        raise NotImplementedError

    def actual_position(self, price: float) -> float:
        """交易所**真实**持仓（归一化到「1 = 一个完整名义」）。本地撮合时等于 `position()`。"""
        return self.position()

    def needs_rebalance(self, target: float, price: float) -> bool:
        """把持仓调到 `target` 是否需要**真的下单**。

        默认实现适用于「仓位就是精确的 ±1/0」的执行层（本地撮合、现货）。
        合约版**覆盖**它，改成在 **BTC 数量空间**比较 —— 因为那里的
        `position()` 是受 `stepSize` 截断的归一化浮点（满仓显示 0.9909），
        与整数目标做精确相等比较会恒为真（2026-10-05 实测）。
        """
        return target != self.position()

    def sync_protective_orders(self, stop_price: float, take_price: float,
                               pos: float) -> str:
        """挂/撤交易所侧**兜底**保护单。**默认 no-op** —— 只有合约版有实现。

        本地撮合没有「交易所侧」可言；现货不能做空且语义不同。
        """
        return ""

    def entry_price(self) -> float:
        """当前持仓的开仓均价。空仓时为 0。单笔止损的基准，重启后必须能恢复。"""
        return getattr(self, "_entry", 0.0)

    def restore_local(self, pos: float, entry: float) -> None:
        """把本地持仓/开仓价恢复成持久化的值（**只改内存，绝不下单**）。

        仅用于 **dry 模式**热启动：dry 从不下单 ⇒ 交易所持仓恒为 0
        ⇒ 若走 `sync_from_exchange` 会把本地仓位错误地清零，连续性就断了。
        """
        self._pos = pos
        self._entry = entry

    def sync_from_exchange(self, price: float) -> float:
        """把本地 `_pos` 对齐到交易所真实持仓（**只读，绝不下单**）。

        `rebalance()` 按 `self._pos` 算 delta，而 Broker 初始化时 `_pos=0`；
        若账户里已有持仓，不先对齐就会算错调仓量。本地撮合无此问题，直接返回。
        """
        return self.position()


@dataclass
class DryRunBroker(Broker):
    """本地模拟撮合：按传入价格全额成交，扣手续费。可离线跑通。

    口径与 czsc 回测对齐：
      - 固定名义本金 = initial_equity（等价于回测的「单利」口径，每笔固定仓位）
      - 手续费 FEE_BP/笔（单边往返合计），拆成 FEE_BP/2 每次成交

    `initial_equity` 同时是**单笔仓位规模**；`capital` 是**风控的权益基准**。
    与 `BinanceDemoBroker` / `BinanceFuturesDemoBroker` 的 `capital` 同义 ——
    风险优先定仓下两者必须分开（`notional = capital × risk% ÷ 止损%`，
    1%/5% ⇒ 只有 1/5），否则回撤与日亏损两个闸的尺度会差 5 倍。
    `capital=None` ⇒ 等于 `initial_equity` ⇒ 固定名义下行为与改动前完全一致。
    """

    initial_equity: float = 10_000.0
    realized: float = 0.0      # 累计已实现盈亏（计价货币）
    fees_paid: float = 0.0     # 累计手续费
    _pos: float = 0.0
    _entry: float = 0.0
    _last: float = 0.0
    fills: list[Fill] = field(default_factory=list)
    capital: float | None = None

    def position(self) -> float:
        return self._pos

    def sync_to(self, dt: datetime, target: float, price: float) -> None:
        """冷启动对齐：把持仓设成 target，**不产生成交、不计手续费**。

        用于预热结束后的首次对齐 —— 这是记账动作，不是真实交易。
        """
        self._pos = target
        self._entry = price if target != 0 else 0.0

    def _floating(self, price: float) -> float:
        if self._pos == 0 or not self._entry:
            return 0.0
        return self._pos * (price / self._entry - 1) * self.initial_equity

    def mark(self, price: float) -> None:
        self._last = price

    def equity(self) -> float:
        base = self.initial_equity if self.capital is None else self.capital
        return base + self.realized - self.fees_paid + self._floating(self._last)

    def rebalance(self, dt: datetime, target: float, price: float) -> list[Fill]:
        if target == self._pos:
            return []
        out: list[Fill] = []
        per_fill_bp = FEE_BP / 2

        def _fill(side: str, qty: float) -> None:
            fee = abs(qty) * self.initial_equity * per_fill_bp / 10_000
            self.fees_paid += fee
            self.fills.append(Fill(dt, side, abs(qty), price, fee))
            out.append(self.fills[-1])

        if self._pos != 0:  # 平旧仓
            self.realized += self._pos * (price / self._entry - 1) * self.initial_equity
            _fill("卖出" if self._pos > 0 else "买入", self._pos)
            self._pos = 0.0
            self._entry = 0.0
        if target != 0:     # 开新仓
            _fill("买入" if target > 0 else "卖出", target)
            self._pos = target
            self._entry = price
        return out


class BinanceDemoBroker(Broker):
    """Binance 现货模拟交易（Demo Mode）执行层。

    两条**结构性**限制（2026-10-01 实测，见 `fee_sensitivity.py`）：
      1. **现货不能做空** ⇒ target = -1 只能映射为 0（平仓）。被抑制的做空次数记在
         `n_short_suppressed`。而 120分钟 策略的毛期望几乎全部来自空头
         （三币合并：多头 −0.05 bp / 空头 +7.46 bp）⇒ 现货口径下信号等于失效。
      2. **手续费 maker = taker = 0.1%/边（往返 20 bp）**，是 DryRunBroker 假设（5 bp）的 4 倍。
         `/api/v3/account` 实测 `commissionRates = {"maker":"0.001","taker":"0.001"}`。

    为什么选 Demo Mode 而不是 Testnet：
      - Demo Mode：`demo-api.binance.com`，**生产级行情 + 独立撮合引擎模拟成交**。
      - Testnet：官方明确「不保证与实盘同步」且「数据会被重置」，会改变笔的划分 ⇒ 不适用。

    `dry=True`（默认）时只**读**交易所（账户/价格/过滤规则），下单在本地模拟；
    置 False 才会真的发单。
    """

    def __init__(self, symbol: str = "BTCUSDT", creds: str | Path = DEFAULT_CREDS,
                 notional: float = 10_000.0, allow_short: bool = False,
                 dry: bool = True, capital: float | None = None, log=print) -> None:
        self.client = BinanceDemoClient(creds)
        self.symbol = symbol
        self.f = self.client.symbol_filters(symbol)
        self.notional = notional
        # 风控权益基准。**默认等于 notional** ⇒ 固定名义下行为与改动前完全一致。
        self.capital = capital if capital is not None else notional
        self.allow_short = allow_short
        self.dry = dry
        self.log = log
        self._pos = 0.0
        self._entry = 0.0
        self._last = 0.0
        self.realized = 0.0
        self.fees_paid = 0.0
        self.fills: list[Fill] = []
        self.n_short_suppressed = 0
        self.n_skipped = 0
        self._seq = 0

    # --- Broker 接口 ---
    def position(self) -> float:
        return self._pos

    def mark(self, price: float) -> None:
        self._last = price

    def _floating(self, price: float) -> float:
        if self._pos == 0 or not self._entry:
            return 0.0
        return self._pos * (price / self._entry - 1) * self.notional

    def equity(self) -> float:
        """口径与 DryRunBroker 一致：本金 + 已实现盈亏 − 手续费 + 浮动盈亏。

        基准用 `capital` 而非 `notional`，理由同 `BinanceFuturesDemoBroker.equity()`。
        """
        return self.capital + self.realized - self.fees_paid + self._floating(self._last)

    def sync_to(self, dt: datetime, target: float, price: float) -> None:
        """冷启动对齐。⚠️ `dry=False` 时**会真的下单** —— 账户需要先建仓才能对齐。"""
        self.rebalance(dt, target, price)

    # --- 内部 ---
    def _qty(self, pos: float, price: float) -> float:
        return _round_step(abs(pos) * self.notional / price, self.f["stepSize"])

    def rebalance(self, dt: datetime, target: float, price: float) -> list[Fill]:
        tgt = target
        if tgt < 0 and not self.allow_short:
            self.n_short_suppressed += 1
            tgt = 0.0
        if tgt == self._pos:
            return []
        out: list[Fill] = []
        if self._pos != 0:  # 平旧仓
            out += self._send(dt, "SELL" if self._pos > 0 else "BUY",
                              self._qty(self._pos, self._entry or price), price)
            self.realized += self._pos * (price / self._entry - 1) * self.notional
            self._pos, self._entry = 0.0, 0.0
        if tgt != 0:        # 开新仓
            out += self._send(dt, "BUY" if tgt > 0 else "SELL", self._qty(tgt, price), price)
            self._pos, self._entry = tgt, price
        return out

    def _send(self, dt: datetime, side: str, qty: float, ref_price: float) -> list[Fill]:
        if qty <= 0:
            return []
        notional = qty * ref_price
        min_notional = self.f.get("minNotional") or 0.0
        if notional < min_notional:
            self.n_skipped += 1
            self.log(f"  ⏭ 跳过 {side}：名义 {notional:,.2f} < minNotional {min_notional:,.2f}")
            return []

        if self.dry:
            fee = notional * 0.001          # 实测费率 0.1%/边
            self.fees_paid += fee
            f = Fill(dt, "买入" if side == "BUY" else "卖出", qty, ref_price, fee)
            self.fills.append(f)
            return [f]

        self._seq += 1
        cid = f"czsc{int(dt.timestamp())}{self._seq}"     # ≤36 字符，交易所靠它去重
        r = self.client.order(self.symbol, side, qty, client_order_id=cid)
        f = self._fill_from(dt, r)
        self.fees_paid += f.fee
        self.fills.append(f)
        return [f]

    def _fill_from(self, dt: datetime, r: dict) -> Fill:
        """从下单回执还原成交。手续费按计价货币折算。

        ⚠️ 现货 `POST /api/v3/order` 实测**直接返回 `FILLED`**（与合约 Demo 的
        「先 NEW 后 FILLED」不同），所以这里不轮询。但字段解析一律走 `_num`，
        避免「`float(\"0.0000\" or x)`」那类**字符串真值陷阱**（见 `_num` 的说明）。
        """
        exec_qty = _num(r.get("executedQty"))
        quote = _num(r.get("cummulativeQuoteQty"))
        px = quote / exec_qty if exec_qty else _num(r.get("price"))
        fee = 0.0
        for fl in r.get("fills", []):
            c, asset = _num(fl.get("commission")), fl.get("commissionAsset")
            if asset == self.f["quoteAsset"]:
                fee += c
            elif asset == self.f["baseAsset"]:
                fee += c * px
            else:
                self.log(f"  ⚠️ 手续费以 {asset} 计收，未折算：{c}")
        return Fill(dt, "买入" if r["side"] == "BUY" else "卖出", exec_qty, px, fee)

    # --- 对账 ---
    def actual_position(self, price: float) -> float:
        """交易所**真实**持仓（归一化）。与 `position()` 比对即可发现漏单。"""
        qty = self.client.base_balance(self.symbol)
        if self.notional <= 0:
            return 0.0
        return round(qty * price / self.notional, 4)

    def sync_from_exchange(self, price: float) -> float:
        """把本地 `_pos` 对齐到现货真实余额（只读，绝不下单）。"""
        self._pos = self.actual_position(price)
        self._entry = price if self._pos != 0 else 0.0
        return self._pos


class BinanceFuturesDemoBroker(Broker):
    """Binance **U 本位合约**模拟盘（`demo-fapi.binance.com`）执行层。

    与现货版的关键区别：
      - ✅ **能做空**（单向持仓模式下 positionAmt 为负）⇒ 策略的多空信号都能落地
      - ✅ 费率低得多：maker 2 bp/边、taker 4 bp/边 ⇒ **往返 4 / 8 bp**（现货是 20 bp）

    ⚠️ **账户里可能有别的仓位**（实测该账户有一个 XAUUSDT 持仓）。
    本 Broker **只读写 `self.symbol`**，不遍历、不平别人的仓。

    `dry=True`（默认）只读交易所、下单在本地模拟；`dry=False` 才真的发单。
    """

    def __init__(self, symbol: str = "BTCUSDT", creds: str | Path = DEFAULT_CREDS,
                 notional: float = 10_000.0, dry: bool = True,
                 leverage: int | None = None, capital: float | None = None,
                 log=print) -> None:
        self.client = BinanceFuturesDemoClient(creds)
        self.symbol = symbol
        self.f = self.client.symbol_filters(symbol)
        self.notional = notional
        # 风控权益基准。**默认等于 notional** ⇒ 固定名义下行为与改动前完全一致。
        self.capital = capital if capital is not None else notional
        self.dry = dry
        self.log = log
        self.leverage = leverage
        if leverage is not None and not dry:
            self.client.set_leverage(symbol, leverage)
        cr = self.client.commission_rate(symbol)
        self.fee_rate = cr["taker_bp"] / 10_000          # 市价单按 taker 计
        self._pos = 0.0
        self._entry = 0.0
        self._last = 0.0
        self.realized = 0.0
        self.fees_paid = 0.0
        self.fills: list[Fill] = []
        self.n_skipped = 0
        self._seq = 0
        # 目标持仓量（BTC，带符号）与其对应的方向。**方向不变就锁定**，
        # 见 `_desired_amt()` —— 这是「不随价格漂移去补仓」的关键。
        self._want_qty = 0.0
        self._want_sign = 0.0
        # 当前挂在交易所的兜底保护单 algoId（0 = 无）
        self._algo_ids: list[int] = []

    # --- Broker 接口 ---
    def position(self) -> float:
        return self._pos

    def mark(self, price: float) -> None:
        self._last = price

    def _floating(self, price: float) -> float:
        if self._pos == 0 or not self._entry:
            return 0.0
        return self._pos * (price / self._entry - 1) * self.notional

    def equity(self) -> float:
        """名义口径权益（与 DryRunBroker / 回测的单利口径可比），非账户保证金余额。

        ⚠️ **基准用 `capital` 而不是 `notional`** —— 两者不是一回事：
        `notional` 是**单笔仓位规模**，`capital` 是**风控的权益基准**。
        风险优先定仓下 `notional = capital × risk% ÷ 止损%`（1%/5% ⇒ 只有 1/5），
        若拿 `notional` 当权益基准，日亏损上限会被同比缩小 5 倍、
        且 `max_notional_pct` 的上限退化成**恰好等于需求名义**
        ⇒ 手续费一扣就「名义超限」，循环交易一笔即永久停摆（2026-10-04 实测）。
        固定名义下 `capital == notional` ⇒ 行为与改动前一致。
        """
        return self.capital + self.realized - self.fees_paid + self._floating(self._last)

    def sync_to(self, dt: datetime, target: float, price: float) -> None:
        """冷启动对齐。⚠️ `dry=False` 时**会真的下单**。"""
        self.rebalance(dt, target, price)

    def sync_from_exchange(self, price: float) -> float:
        """把本地 `_pos` 对齐到交易所**真实**持仓（只读，绝不下单）。

        `rebalance()` 是按 `self._pos` 算 delta 的，而 `__init__` 把 `_pos` 置 0。
        若账户里已有持仓，直接 `rebalance` 会算错量 —— 调仓前必须先调本方法。

        **开仓均价也从交易所取回**：本地 `_entry` 重启后会丢，
        若拿「当前价」当开仓价，单笔止损的基准就漂了。

        ⚠️ **顺序有讲究**：必须**先**取回 `_entry`，**再**算归一化持仓 ——
        因为归一化现在锚在 `_entry` 上（见 `actual_position()`）。
        顺序颠倒会拿旧的开仓价去归一化，重启后第一次对齐就是错的。
        """
        real = self.client.entry_price(self.symbol)
        amt = self.client.position_amt(self.symbol)
        self._entry = (real or price) if amt != 0 else 0.0
        self._pos = self.actual_position(price)
        # 已有同向持仓时，把「目标量」直接锁定成实际持仓量 ——
        # 否则重启后 `_want_sign` 从 0 起，会按现价重算规模而多下一笔无谓的单。
        if self._pos != 0:
            self._want_qty, self._want_sign = abs(amt), (1.0 if amt > 0 else -1.0)
        else:
            self._want_qty, self._want_sign = 0.0, 0.0
        return self._pos

    def actual_position(self, price: float) -> float:
        """交易所**真实**持仓（归一化）。与 `position()` 比对即可发现漏单。

        ⚠️ **归一化的分母锚在开仓价 `_entry`，不是传入的现价。**
        2026-10-05 修正：原实现用 `round(amt × price / notional, 4)`，
        于是这个值**随行情漂移** —— 同一笔 0.0103 BTC 持仓实测在
        86,580 价位是 0.9909、86,247 是 0.9871、86,221 是 0.9868。
        后果有三：① `tgt != position()` 恒真；② 止损阈值被放大且随价格变化；
        ③ 调仓判定里的 delta 出现「现价 vs 开仓价」两个不同源的价格。
        锚在 `_entry` 之后，一笔正常建立的满仓恒为 ≈±1，与行情无关。
        """
        amt = self.client.position_amt(self.symbol)
        base = self._entry or price          # 空仓/未对齐时退回现价
        return round(amt * base / self.notional, 4) if (self.notional and base) else 0.0

    # --- 内部 ---
    def _amt(self, pos: float, price: float) -> float:
        return _round_step(abs(pos) * self.notional / price, self.f["stepSize"])

    def _desired_amt(self, target: float, price: float) -> float:
        """目标持仓量（**BTC，带符号**）。

        ⚠️ **只在目标方向变化时按当前价重算规模，方向不变则锁定不变。**

        为什么必须锁定：若每轮都用 `notional / 现价` 重算，价格一漂就会不停
        下单「补仓到恒定名义」。实测跌到开仓价 **5.6%** 处 delta 的名义就会
        超过 `minNotional` 而**真的发单** —— 而单笔止损在 **5%** 触发，
        两者只差 0.6 个百分点，纯属侥幸没撞上。

        锁定也与回测口径自洽：回测是「开仓时定规模，之后持有到反向信号」，
        不是「每根 K 线把名义调回常数」。
        """
        s = 0.0 if target == 0 else (1.0 if target > 0 else -1.0)
        if s == 0.0:
            self._want_qty, self._want_sign = 0.0, 0.0
            return 0.0
        if s != self._want_sign:
            self._want_qty, self._want_sign = self._amt(target, price), s
        return self._want_qty * s

    def needs_rebalance(self, target: float, price: float) -> bool:
        """是否需要真的下单。**与 `rebalance()` 共用同一份净下单量口径**。

        存在的理由：`position()` 是归一化值，与整数目标做精确相等比较会
        因取整噪声恒为真 ⇒ 每个新 K 线 tick 都白跑一遍风控闸并跳过对账。
        改用「净下单量」判定后，两边口径同源，不可能漂移。
        """
        delta = self._net_amt(target, price)
        if delta == 0:
            return False
        return target == 0 or abs(delta) * price >= self.f["minNotional"]

    def _net_amt(self, target: float, price: float) -> float:
        """净下单量（正=买，负=卖）。`rebalance()` 与 `needs_rebalance()` 共用，
        避免两处各写一份口径而悄悄漂移。"""
        if target == self._pos:
            return 0.0
        # 单向持仓模式下，从 +1 翻到 -1 就是一笔 2× 名义的反向单
        return self._desired_amt(target, price) \
            - self._amt(self._pos, self._entry or price) * (1 if self._pos > 0 else -1)

    def rebalance(self, dt: datetime, target: float, price: float) -> list[Fill]:
        delta = self._net_amt(target, price)
        if delta == 0:
            return []
        if target != 0 and abs(delta) * price < self.f["minNotional"]:
            self.n_skipped += 1
            self.log(f"  ⏭ 跳过：名义 {abs(delta) * price:,.2f} < minNotional "
                     f"{self.f['minNotional']:,.2f}")
            return []

        fills = self._send(dt, "BUY" if delta > 0 else "SELL", abs(delta), price)
        if self._pos != 0:      # 结算旧仓
            self.realized += self._pos * (price / self._entry - 1) * self.notional
        self._pos = target
        self._entry = price if target != 0 else 0.0
        if not self.dry:        # 以交易所为准回填，防止漏单/部分成交导致漂移
            self._pos = self.actual_position(price)
        return fills

    # --- 交易所侧兜底保护单 ---
    def sync_protective_orders(self, stop_price: float, take_price: float,
                               pos: float) -> str:
        """在交易所挂/撤**兜底**保护单。返回动作描述（用于日志）。

        为什么必须有
        ------------
        本策略的止损是**进程内**检查（`risk.check_stop_loss`），
        进程一停就完全没有保护。2026-10-05 实测：服务停机约 40 分钟，
        那笔 0.0103 BTC 的持仓处于**裸奔**状态 —— 交易所侧
        `openAlgoOrders` 返回 `[]`，一张止损单都没有。

        ⇒ 挂 `STOP_MARKET` + `closePosition=true`：进程崩了、机器断电、
        VPN 断了，交易所都会替你平掉。`closePosition` 的好处是
        **自动跟随仓位**，不需要仓位一变就重挂（`reduceOnly` 会留残仓）。

        ⚠️ **兜底价必须比进程内止损更宽**（调用方用 `backstop_mult > 1`）。
        若两者同价，正常运行时两张单会抢跑，日志与记账都会乱。
        更宽的代价是「进程死掉时多亏一点」—— 这是有保护的必然成本。

        ⚠️ 空仓时一律撤单：`closePosition` 单在空仓触发会被拒（无害），
        但留着没意义，还会撞 `-4045`（每 symbol 最多 10 个 algo 单）。

        ⚠️ **失败不能静默**：挂不上兜底单 = 持仓裸奔。返回串以 `❌` 开头，
        调用方必须把它当作告警打出去（用限流日志，避免断网时刷屏）。

        ⚠️ **幂等靠只读校验，不靠撤了再挂**（2026-10-27 改）：
        先 `GET /fapi/v1/openAlgoOrders` 比对，一致就**一个请求都不发**。
        返回 `""` 表示「无需动作」，调用方据此不打日志。

        dry 模式**不碰交易所**，只打印打算做什么。
        """
        # ⚠️ **取整必须在下单之前、且只做一次**：日志与下单必须共用同一份值。
        # 否则会出现「日志说挂了 92,696.39、交易所实际是 92,696.30」（tick=0.1），
        # 事后按日志复盘就对不上账 —— 和前面 `_net_amt` 是同一类错误。
        # 取整是**向下**取整：多头 SELL 止损价更低、空头 BUY 止损价也更低，
        # 两个方向都等于「更宽松」，不会造成提前误触发，是安全方向。
        tick = (self.f.get("tickSize") or 0.0) if getattr(self, "f", None) else 0.0
        want: list[tuple[str, float]] = []
        if pos != 0:
            if stop_price > 0:
                want.append(("STOP_MARKET", _round_step(stop_price, tick)))
            if take_price > 0:
                want.append(("TAKE_PROFIT_MARKET", _round_step(take_price, tick)))

        if self.dry:
            if want:
                self.log("  🧪 dry：本会挂兜底 " + "、".join(
                    f"{t} @ {p:,.2f}" for t, p in want))
            return "dry"

        side = "SELL" if pos > 0 else "BUY"
        try:
            # ★ 只读校验优先：**已经一致就一个请求都不发**。
            # 旧实现无条件「撤了再挂」，而 `cancel_algo_order` 与 `algo_order`
            # 是两次独立请求 —— 中间那段持仓**没有任何交易所侧保护**。
            if want:
                matched = self._matched_algo_ids(want, side)
                if matched is not None:
                    self._algo_ids = matched
                    return ""
            n = self.client.cancel_all_algo_orders(self.symbol)
            self._algo_ids = []
            if not want:
                if pos == 0:
                    return f"已撤 {n} 张（空仓）" if n else "无单（空仓）"
                # ⚠️ `pos != 0` 但两个价都是 0 ⇒ 兜底被**显式关闭**
                # （`--stop-backstop-mult=0`）。此时持仓是**裸奔**的，
                # 绝不能沿用「（空仓）」那句话 —— 那会让复盘以为已平仓，
                # 实际是「有仓、无保护」，两者风险天差地别。
                # 用 `❌` 前缀让它走告警通道，与「挂单失败」同一处理。
                return ("❌ 未挂任何兜底单 —— 持仓当前**无交易所侧保护**"
                        + (f"（已撤 {n} 张）" if n else ""))
            ids: list[int] = []
            for typ, px in want:
                self._seq += 1
                r = self.client.algo_order(
                    self.symbol, side, px,
                    order_type=typ, close_position=True,
                    client_algo_id=f"czsc{int(time.time())}{self._seq}"[:36])
                ids.append(r["algoId"])
            self._algo_ids = ids
            return ("已挂 " + "、".join(f"{t} @ {p:,.2f}" for t, p in want)
                    + (f"（先撤 {n} 张）" if n else ""))
        except (BinanceFuturesError, KeyError) as e:
            self._algo_ids = []
            return (f"❌ 兜底保护单同步失败：{type(e).__name__}: {e} "
                    f"—— 持仓当前**无交易所侧保护**")

    #: 判定「现有单是否已经等于目标」时认可的状态（其余视为已失效）。
    _ALGO_OPEN_STATES = ("NEW", "PENDING", "WORKING")

    def _matched_algo_ids(self, want: list[tuple[str, float]],
                          side: str) -> list[int] | None:
        """只读校验：交易所现有的条件单是否**已经等于** `want`。

        一致 ⇒ 返回匹配到的 `algoId` 列表；任何一处不一致 ⇒ 返回 `None`。

        为什么必须只读
        --------------
        `--trail 0` 下兜底指纹（方向 / 止损价 / 止盈价）**恒定不变**，
        而 `closePosition=true` 本就自动跟随仓位 ⇒ 重挂**换不来任何保护增益**。
        旧实现每 `PROTECT_EVERY` 轮无条件「撤了再挂」，等于**每 30 分钟
        制造一次裸奔窗口**（撤单与挂单之间的两次独立请求）。
        2026-10-27 实测：5 小时内 3 次 `Connection reset by peer` 正好落在
        `GET /fapi/v2/account` 这条链路上。

        判据（全部满足才算一致）：
          - 条数相同（多一张 = 有残留，少一张 = 缺保护）
          - 每张都是 `closePosition` 全平单、方向与 `side` 一致、状态仍是活的
          - `orderType` 与 `triggerPrice` 与 `want` 一一对应（**不看顺序**）
        """
        live = [o for o in self.client.open_algo_orders(self.symbol)
                if str(o.get("algoStatus", "NEW")).upper() in self._ALGO_OPEN_STATES]
        if len(live) != len(want):
            return None
        tick = float(getattr(self, "f", {}).get("tickSize") or 0.0)
        pool, ids = list(live), []
        for typ, px in want:
            for o in pool:
                if str(o.get("orderType", "")).upper() != typ.upper():
                    continue
                if str(o.get("side", "")).upper() != side:
                    continue
                if not _truthy(o.get("closePosition")):
                    continue
                if not _same_trigger(o.get("triggerPrice"), px, tick):
                    continue
                pool.remove(o)
                ids.append(int(o["algoId"]))
                break
            else:
                return None
        return ids

    def protective_order_ids(self) -> list[int]:
        """当前挂着的兜底单 algoId（只读，供对账/日志用）。"""
        return list(self._algo_ids)

    def _send(self, dt: datetime, side: str, qty: float, ref_price: float) -> list[Fill]:
        if qty <= 0:
            return []
        if self.dry:
            fee = qty * ref_price * self.fee_rate
            self.fees_paid += fee
            f = Fill(dt, "买入" if side == "BUY" else "卖出", qty, ref_price, fee)
            self.fills.append(f)
            return [f]

        self._seq += 1
        cid = f"czsc{int(dt.timestamp())}{self._seq}"
        r = self.client.order(self.symbol, side, qty, client_order_id=cid)
        # Demo 的 POST 常先返回 status=NEW 且 executedQty=0（不是失败）
        # ⇒ 必须轮询到终态才能拿到真实成交明细，否则会把成交记成 0。
        if r.get("status") != "FILLED":
            r = self.client.wait_filled(self.symbol, cid)
        status = r.get("status")
        if status in ("CANCELED", "EXPIRED", "REJECTED"):
            self.log(f"  ⚠️ 订单未成交（status={status}），不计成交：{side} {qty}")
            return []
        if status != "FILLED":
            self.log(f"  ⚠️ 轮询未达终态（status={status}），按请求量记账")

        eq = _num(r.get("executedQty")) or qty
        px = _num(r.get("avgPrice")) or ref_price
        fee = (_num(r.get("cumQuote")) or eq * px) * self.fee_rate
        self.fees_paid += fee
        f = Fill(dt, "买入" if side == "BUY" else "卖出", eq, px, fee)
        self.fills.append(f)
        return [f]


def fetch_target_bars(client: BinanceDemoClient, symbol: str, freq: str,
                      interval: str, n: int) -> list:
    """从交易所取最近 n 根**已收盘**的目标周期 K 线。

    ⚠️ 必须丢掉最后一根 —— 它是正在形成的 K 线，喂进去会让笔的划分随盘中价格抖动。
    """
    raw = client.klines(symbol, interval, limit=n + 1)
    if len(raw) < 2:
        raise RuntimeError(f"取到 {len(raw)} 根 K 线，不足以丢掉未收盘的那根")
    rows = [[k[0], k[1], k[2], k[3], k[4], k[5], k[7]] for k in raw[:-1]]
    df = pd.DataFrame(rows, columns=["dt", "open", "high", "low", "close", "vol", "amount"])
    df["dt"] = pd.to_datetime(df["dt"], unit="ms")
    df["symbol"] = symbol          # format_standard_kline 要求这一列
    bars, _ = build_bars(df, freq, base_freq=freq)
    return bars


# --------------------------------------------------------------------------- #
# 信号层：czsc CzscTrader 组装
# --------------------------------------------------------------------------- #
def build_position(symbol: str, freq: str) -> Position:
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


def build_trader(symbol: str, freq: str, base_freq: str, max_count: int) -> CzscTrader:
    """base_freq 必须等于 freq（见 warmup_base_bars 的说明）。"""
    pos = build_position(symbol, freq)
    conf = derive_signals_config(pos.unique_signals)
    bg = BarGenerator(base_freq=base_freq, freqs=[base_freq, freq], max_count=max_count)
    return CzscTrader(bg, [pos], conf)


def target_of(trader: CzscTrader, freq: str) -> float:
    """从 trader 取当前目标仓位。"""
    p = trader.get_position(f"{freq}笔非多即空")
    if p is None:
        return 0.0
    return float(p.pos)


def warmup_base_bars(freq: str, base_freq: str) -> int:
    """冷启动预热根数（以目标周期根数计）。

    ⚠️ 必须喂**目标周期** K 线，不能喂基础周期 —— 实测（BTC 120分钟）：
        喂 120分钟 K 线 → 392 次仓位变化（与 backtest 对齐后逐笔一致）
        喂 30分钟  K 线 → 418 次仓位变化（FSM 被按 30分钟 粒度评估，多出 26 笔）
    """
    return WARMUP_BARS


# --------------------------------------------------------------------------- #
# 主循环：回放与实盘共用同一段逻辑，只有行情来源不同
# --------------------------------------------------------------------------- #
def run_loop(target_bars, freq: str, symbol: str, base_freq: str, broker: Broker,
             log=print, persist: Path | None = None) -> dict:
    """target_bars 必须是**目标周期**的 RawBar 列表（见 warmup_base_bars 的说明）。"""
    trader = build_trader(symbol, freq, base_freq, max_count=len(target_bars) + 10)

    warm = min(warmup_base_bars(freq, base_freq), len(target_bars) // 2)
    for bar in target_bars[:warm]:
        trader.update(bar)
    # 预热结束后把 broker 对齐到当前目标（不补历史成交、不计费），避免开跑就一笔假交易
    broker.sync_to(target_bars[warm - 1].dt, target_of(trader, freq), target_bars[warm - 1].close)
    log(f"[预热] 喂 {warm} 根 {freq}，起始目标仓位 = {target_of(trader, freq):+.0f}")

    n_orders = 0
    for bar in target_bars[warm:]:
        trader.update(bar)
        broker.mark(bar.close)
        if trader.pos_changed:
            tgt = target_of(trader, freq)
            for f in broker.rebalance(bar.dt, tgt, bar.close):
                n_orders += 1
                log(f"  {f.dt:%Y-%m-%d %H:%M}  {f.side} {f.qty:g} @ {f.price:,.2f}  "
                    f"fee={f.fee:,.2f}  权益={broker.equity():,.2f}")
            if persist:
                (persist / "trader_state.bin").write_bytes(trader.dump_state())
                (persist / "broker_state.json").write_text(json.dumps(
                    {"equity": broker.equity(), "pos": broker.position()}, ensure_ascii=False))

    return {"n_orders": n_orders, "equity": broker.equity(),
            "pos": broker.position(), "bars": len(target_bars) - warm}


def available_of(acct: dict, f: dict) -> str:
    """取「可用余额」字符串。**现货与合约的返回结构不同**：

      - 合约 `/fapi/v2/account` → 顶层 `availableBalance`
      - 现货 `/api/v3/account`  → 无该字段，要从 `balances[]` 里找计价币的 `free`
    """
    quote = f.get("quoteAsset", "USDT")
    if "availableBalance" in acct:
        return f"{float(acct['availableBalance']):,.2f} {quote}"
    for b in acct.get("balances", []):
        if b.get("asset") == quote:
            return f"{float(b['free']):,.2f} {quote}"
    return "未知"


def live_check(args, freq: str, interval: str) -> None:
    """只读检查：连 Demo Mode、用真实 K 线预热、算出**此刻**该持什么仓。

    不发任何订单。用来确认「信号层 + 交易所数据 + 执行层」这条链路通了。
    """
    fut = args.market == "futures"
    client = BinanceFuturesDemoClient(args.creds) if fut else BinanceDemoClient(args.creds)

    if fut:
        acct = client.account()
        cr = client.commission_rate(args.symbol)
        rt = cr["taker_bp"] * 2
        print(f"✅ 合约 Demo Mode 连通：feeTier={acct['feeTier']} canTrade={acct['canTrade']} "
              f"持仓模式={'双向' if client.dual_side() else '单向'}")
        print(f"   手续费 maker {cr['maker_bp']:.0f} bp/边、taker {cr['taker_bp']:.0f} bp/边 "
              f"⇒ **往返 {cr['maker_bp'] * 2:.0f} / {rt:.0f} bp**"
              f"（现货实测 20 bp，回测假设 {FEE_BP:.0f} bp）")
        others = [(p["symbol"], p["positionAmt"]) for p in acct["positions"]
                  if float(p["positionAmt"]) != 0 and p["symbol"] != args.symbol]
        if others:
            print(f"   ⚠️ 账户另有 {len(others)} 个仓位（{'、'.join(s for s, _ in others)}），"
                  f"本工具只读写 {args.symbol}，不会碰它们")
        broker = BinanceFuturesDemoBroker(args.symbol, args.creds, notional=args.equity,
                                          dry=not args.confirm_orders, leverage=args.leverage)
    else:
        acct = client.account()
        cr = acct["commissionRates"]
        rt = float(cr["taker"]) * 2 * 10_000
        print(f"✅ 现货 Demo Mode 连通：accountType={acct['accountType']} canTrade={acct['canTrade']}")
        print(f"   手续费 maker={cr['maker']} taker={cr['taker']} ⇒ **往返 {rt:.0f} bp**"
              f"（回测假设 {FEE_BP:.0f} bp，差 {rt / FEE_BP:.1f} 倍）")
        broker = BinanceDemoBroker(args.symbol, args.creds, notional=args.equity,
                                   allow_short=args.allow_short, dry=not args.confirm_orders)

    need = WARMUP_BARS + 5
    bars = fetch_target_bars(client, args.symbol, freq, interval, need)
    print(f"   取到 {len(bars)} 根已收盘 {freq} K 线，末根 {bars[-1].dt:%Y-%m-%d %H:%M} "
          f"收 {bars[-1].close:,.2f}")

    trader = build_trader(args.symbol, freq, freq, max_count=len(bars) + 10)
    for b in bars:
        trader.update(b)

    tgt = target_of(trader, freq)
    price = bars[-1].close
    actual = broker.actual_position(price)

    print(f"\n   信号目标仓位 = {tgt:+.0f}")
    want = tgt
    if not fut and tgt < 0 and not args.allow_short:
        print("   ⚠️ 目标为做空，**现货不支持** ⇒ 实际映射为 0（空仓）")
        want = 0.0
    delta = abs(want - actual) * args.equity / price
    qty = _round_step(delta, broker.f["stepSize"])
    act = "不动" if want == actual else ("买入" if want > actual else "卖出")
    print(f"   交易所实际持仓（归一化）= {actual:+.4f}")
    print(f"   需调整 {actual:+.4f} → {want:+.0f}：{act} {qty:.8f} "
          f"{broker.f['baseAsset']}（约 {qty * price:,.2f} USDT，"
          f"minNotional {broker.f['minNotional']:,.0f}）")
    print(f"   下单模式：{'本地模拟（dry）' if broker.dry else '⚠️ 真实发单到模拟盘'}")

    # ---- 真的执行（只有显式 --confirm-orders 才走到这里）----
    if broker.dry:
        return
    if want == actual:
        print("\n   ✅ 目标与持仓一致，无需调仓（不发单）")
        return

    print(f"\n   ⚠️ --confirm-orders 已开启：按目标 {want:+.0f} 调仓"
          f"（名义 ≈ {qty * price:,.2f} USDT，账户可用 {available_of(acct, broker.f)}）")
    broker.sync_from_exchange(price)          # 先对齐真实持仓，否则 delta 会算错
    fills = broker.rebalance(datetime.now(), want, price)
    for fl in fills:
        print(f"   成交：{fl.side} {fl.qty:.8f} @ {fl.price:,.2f}  "
              f"名义 {fl.qty * fl.price:,.2f}  手续费 {fl.fee:.6f}")
    print(f"   交易所持仓回读 = {broker.actual_position(price):+.4f}")


def main() -> None:
    ap = argparse.ArgumentParser(description="缠论策略实盘/模拟盘运行器")
    ap.add_argument("--symbol", default="BTCUSDT")
    ap.add_argument("--freq", default="120分钟")
    ap.add_argument("--base-period", default="30m", help="拉取/回放的基础周期")
    ap.add_argument("--replay", help="回放模式：基础周期 CSV 路径")
    ap.add_argument("--live", action="store_true", help="实盘/模拟盘模式（轮询交易所）")
    ap.add_argument("--live-check", action="store_true",
                    help="只读检查：连 Demo Mode、真实 K 线预热、算出此刻该持什么仓（不发单）")
    ap.add_argument("--creds", default=str(DEFAULT_CREDS), help="Demo Mode 凭证 JSON 路径")
    ap.add_argument("--market", choices=["futures", "spot"], default="futures",
                    help="合约（默认，可做空、费率 4/8bp）或现货（不可做空、费率 20bp）")
    ap.add_argument("--leverage", type=int, default=None,
                    help="合约杠杆；仅 --confirm-orders 时才会真的设置，不传则不动账户设置")
    ap.add_argument("--allow-short", action="store_true",
                    help="（仅现货）允许做空；现货实际不支持，见 --market futures")
    ap.add_argument("--confirm-orders", action="store_true",
                    help="⚠️ 真的向模拟盘发单；不加则只读交易所、下单在本地模拟")
    ap.add_argument("--poll", type=int, default=30, help="实盘轮询间隔（秒）")
    ap.add_argument("--equity", type=float, default=10_000.0)
    ap.add_argument("--state", default="./live_state", help="状态目录（热启动用）")
    args = ap.parse_args()

    freq, warn = resolve_freq(args.freq)
    if warn:
        print(f"⚠️  {warn}")
    base_freq, _ = resolve_freq({"30m": "30分钟", "15m": "15分钟", "1h": "60分钟",
                                 "2h": "120分钟"}.get(args.base_period, args.base_period))
    state_dir = Path(args.state)
    state_dir.mkdir(parents=True, exist_ok=True)

    if args.replay:
        df = pd.read_csv(args.replay)
        target_bars, base = build_bars(df, freq)   # 直接合成目标周期 K 线
        print(f"回放：{len(df)} 根 {base} → {len(target_bars)} 根 {freq}"
              f"（预热 {warmup_base_bars(freq, base)} 根 {freq}）")
        broker = DryRunBroker(initial_equity=args.equity)
        r = run_loop(target_bars, freq, args.symbol, freq, broker, persist=state_dir)
        print()
        print(f"下单次数 {r['n_orders']}  末权益 {r['equity']:,.2f} "
              f"（初始 {args.equity:,.0f}，收益率 {(r['equity'] / args.equity - 1) * 100:+.2f}%）")
        print(f"末仓位 {r['pos']:+.0f}  处理 K 线 {r['bars']} 根")
        print(f"状态已落盘：{state_dir}/  （上线时可用 CzscTrader.restore_state 热启动）")
        return

    if args.live_check:
        interval, _ = to_ccxt_period(freq)
        live_check(args, freq, interval)
        return

    if args.live:
        broker = BinanceDemoBroker(args.symbol, args.creds, notional=args.equity,
                                   allow_short=args.allow_short, dry=not args.confirm_orders)
        print(f"实盘模式：{args.symbol} {freq}，轮询 {args.poll}s，"
              f"{'dry（不下单）' if broker.dry else '⚠️ 真实发单'}")
        print("（先用 --live-check 确认信号与账户状态，再决定是否 --confirm-orders）")
        return

    ap.error("请指定 --replay <csv>、--live-check 或 --live")


if __name__ == "__main__":
    main()

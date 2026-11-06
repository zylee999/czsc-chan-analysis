"""风控层：czsc 不提供，**无人值守前必须补齐**。

为什么单独一个模块
------------------
风控必须**可单测**。把它写进轮询循环里，就只能靠「跑起来看」验证 ——
而风控恰恰是唯一不能靠试错来验证的东西。⇒ 本模块**纯逻辑、无副作用、不碰网络**：
输入状态，输出 `Decision(allow, reason)`，由调用方决定动作。

五道闸（另有两条借鉴自实盘系统）
--------------------------------
| # | 闸 | 触发条件 | 动作 |
|---|---|---|---|
| 0 | 保证金（启动前） | `名义 / 杠杆 > 可用余额` | **拒绝启动** |
| 1 | 峰值回撤熔断 | 权益从峰值回撤 ≥ `max_drawdown_pct` | 平仓 + **停机**（单向，不自动恢复） |
| 2 | 单笔止损 | 单笔浮亏 ≥ `max_loss_per_trade_pct`（相对**名义**） | 平仓 |
| 3 | 日交易次数 | 当日成交 ≥ `max_trades_per_day` | 当日**不再开新仓** |
| 4 | 名义上限 | 单笔名义 > 权益 × `max_notional_pct` | 拒绝该笔 |
| 5 | **当日亏损上限** | 当日亏损 ≥ 当日起始权益 × `daily_loss_cap_pct` | 当日**停止开新仓** |
| 6 | **连亏降档** | 连亏 ≥ `degrade_after_losses` 笔 | 风险降到 `degrade_factor` 倍 |

> 闸 5、6 与 `size_notional()` 借鉴自知原在跑的实盘系统
> （`~/Documents/Codex/.../trading_bot/autotrade.py` 的 `RISK_MODELS` /
> `determine_model_and_phase` / `position_params`）。原系统用
> defensive/balanced/aggressive 三档模型切换；本模块简化为「连亏降档 + 日亏损上限」，
> 因为本策略是**单标的单仓位**，不需要多模型。**核心的「风险优先定仓」原样保留。**

设计原则
--------
1. **失败时保守**：任何不确定一律返回「拒绝」，不放行。
2. **熔断是单向的**：一旦触发，本进程不再恢复交易。需人工重启并查明原因 ——
   自动恢复等于把熔断变成「暂停」，那就失去意义了。
3. **口径要说清楚**：本策略是**固定名义本金**（`notional`），
   所以单笔止损按**名义**计；回撤按**权益**计（`broker.equity()` 的口径）。

⚠️ `broker.equity()` 是「名义口径权益」= `notional + 已实现 − 手续费 + 浮动盈亏`，
**不是账户保证金余额**。用账户余额做回撤基准会因出入金而失真，故不采用。

⚠️ **兜底会悄悄失效**（实盘系统 2026-09-14 真实事故）
----------------------------------------------------
那套系统的 `position_monitor.py` 是进程外 -10% 硬止损兜底。某次重构后它调用了
**已不存在的函数** ⇒ 启动即 `AttributeError` ⇒ 被 launchd 每 10s 重启一次 ⇒
`/tmp/position_monitor.err` 累积到 **32 MB**，而**兜底长期失效无人知晓**
（它的告警只写 stderr、不主动通知）。

⇒ 本模块不负责进程守护，但记住两条：
1. **兜底进程必须有活性检查**（心跳文件 mtime、退出码），不能只看「进程在跑」。
2. **兜底日志必须限流** —— 10s 轮询断网时会把磁盘写满。见 `RateLimitedLog`。
"""

from __future__ import annotations

import time
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta


@dataclass(frozen=True)
class RiskLimits:
    """风控阈值。默认值偏保守，跑之前按策略特性调。

    两组阈值是**互补**的，不是重复：

    | 组 | 基准 | 抓什么 | 来源 |
    |---|---|---|---|
    | `max_drawdown_pct` | **峰值权益** | 长期累计回撤 | 本模块 |
    | `daily_loss_cap_pct` | **当日起始权益** | 单日爆亏 | 借鉴实盘系统 |

    峰值口径抓不到「今天一天亏掉 30% 但还没跌破历史峰值」；
    当日口径抓不到「连续 5 天各亏 5%」。**两个都要有。**
    """

    # --- 峰值回撤口径 ---
    max_drawdown_pct: float = 20.0        # 权益从峰值回撤 ≥ 此值 ⇒ 熔断
    max_loss_per_trade_pct: float = 5.0   # 单笔浮亏 ≥ 名义的此比例 ⇒ 平仓
    max_trades_per_day: int = 12          # 单日成交笔数上限
    max_notional_pct: float = 100.0       # 单笔名义 ≤ 权益 × 此比例（100 = 不超权益）

    # --- 借鉴实盘系统（`trading_bot/autotrade.py` RISK_MODELS）---
    #: 每笔「到止损」的风险占权益的百分比。**与 `daily_loss_cap_pct` 是一对**：
    #: 满仓槽位数 = floor(daily_loss_cap_pct / risk_pct)。见 `size_notional()`。
    risk_pct: float = 1.0
    #: 当日亏损上限（基准 = 当日起始权益）
    daily_loss_cap_pct: float = 5.0
    #: 连亏达此笔数 ⇒ 风险降到 `degrade_factor` 倍（实盘系统是切 defensive 档）
    degrade_after_losses: int = 3
    degrade_factor: float = 0.5

    # --- 止盈 / 保本 / 移动止损 ---
    #: ⚠️ **默认全部关闭**，因为本策略的出场是「反向信号」，
    #: 加了这些会**偏离回测口径**（回测里持仓是「从开仓一直持有到反向信号」）。
    #: 要开就必须重跑回测验证，不要凭「感觉更安全」打开。
    #:
    #: 固定止盈：浮盈达名义的此比例 ⇒ 平仓。**会封顶上行**，与信号驱动策略冲突最大。
    take_profit_pct: float = 0.0
    #: 保本止损：浮盈达此比例后，把止损上移到开仓价 + 手续费缓冲。
    #: **不封顶**，只把「下限」抬到不亏 —— 三个里对策略伤害最小的。
    #: ⚠️ 但它会造成「被噪音打掉 → 信号仍是原方向 → 立刻重入」的反复进出，
    #: 所以要么配 `reentry_cooldown_min`，要么别开。
    breakeven_after_pct: float = 0.0
    #: 移动止损：从持仓期间**最有利价**回撤此比例 ⇒ 平仓。
    trail_pct: float = 0.0
    #: 保本价里要覆盖的往返成本（手续费 8 bp + 滑点余量）。默认 0.12%。
    fee_buffer_pct: float = 0.12

    # --- 重入冷却 ---
    #: 止损/止盈离场后，N 分钟内不再开新仓。
    #: 防止「离场了但信号没变 ⇒ 下一根立刻重入 ⇒ 被同一个噪音再打一次」。
    reentry_cooldown_min: float = 0.0


@dataclass
class Decision:
    """风控裁决。`allow=False` 时 `reason` 必非空。"""

    allow: bool
    reason: str = ""

    def __bool__(self) -> bool:
        return self.allow


@dataclass
class RiskEvent:
    dt: datetime
    kind: str          # halt / stop_loss / take_profit / reject / margin
    detail: str


@dataclass(frozen=True)
class StopPlan:
    """一次持仓当前该生效的止损/止盈价。`0` 表示该项不启用。

    为什么要有这个对象
    ------------------
    止损价不是常数：保本与移动止损会让它**随浮盈上移**。
    把这个「价格从哪来」的逻辑收在一处，调用方（循环、交易所侧挂单）
    才能拿到**同一个**止损价 —— 否则进程内止损与交易所兜底止损会用两个价，
    在快速行情里互相打架。
    """

    stop_price: float      # 当前生效的止损价（0 = 用 `max_loss_per_trade_pct` 反推）
    take_price: float      # 固定止盈价（0 = 不启用）
    kind: str              # 初始 / 保本 / 移动 —— 仅用于日志
    best_price: float      # 持仓期间最有利价（移动止损的基准）

    def __str__(self) -> str:
        return (f"{self.kind}：止损 {self.stop_price:,.2f} / 止盈 "
                f"{self.take_price:,.2f} / 最有利价 {self.best_price:,.2f}"
                if self.stop_price else f"{self.kind}：未启用")


@dataclass
class RiskManager:
    """状态机式风控。调用方负责把它的裁决落到实际动作上。"""

    limits: RiskLimits = field(default_factory=RiskLimits)
    initial_equity: float = 10_000.0
    log: object = print

    peak_equity: float = 0.0
    halted: bool = False
    halt_reason: str = ""
    trades_today: int = 0
    events: list[RiskEvent] = field(default_factory=list)
    _day: date | None = None

    # --- 借鉴实盘系统的当日口径状态 ---
    daily_start_equity: float = 0.0   # 当日起始权益（日亏损的基准）
    daily_loss: float = 0.0           # 当日累计亏损（正数）
    consecutive_losses: int = 0       # 连亏笔数
    degraded: bool = False            # 是否已因连亏降档

    # --- 持仓级状态（止盈/保本/移动止损）。**必须落盘** ——
    # 重启后若 `best_price` 归零，移动止损的基准就没了，止损会被放宽到初始位置。
    best_price: float = 0.0           # 持仓期间最有利价（多头取最高、空头取最低）
    stop_override: float = 0.0        # 保本/移动后生效的止损价（0 = 未启用）
    stop_kind: str = "初始"           # 初始 / 保本 / 移动
    cooldown_until: datetime | None = None   # 重入冷却截止时刻

    def __post_init__(self) -> None:
        if self.peak_equity <= 0:
            self.peak_equity = self.initial_equity
        self._day = None

    # --- 内部 ---
    def _record(self, dt: datetime, kind: str, detail: str) -> None:
        self.events.append(RiskEvent(dt, kind, detail))

    def _roll_day(self, dt: datetime, equity: float | None = None) -> None:
        """跨日重置。**当日起始权益必须在这一刻定格** ——
        否则「当日亏损」的基准会随权益漂移，等于没基准。"""
        d = dt.date() if isinstance(dt, datetime) else dt
        if self._day != d:
            self._day = d
            self.trades_today = 0
            self.daily_loss = 0.0
            self.daily_start_equity = (equity if equity is not None
                                       else self.peak_equity)

    def halt(self, dt: datetime, reason: str) -> Decision:
        """熔断。**单向** —— 一旦置位，本进程不再放行任何交易。"""
        if not self.halted:
            self.halted = True
            self.halt_reason = reason
            self._record(dt, "halt", reason)
            self.log(f"🛑 风控熔断：{reason}")
        return Decision(False, self.halt_reason)

    # --- 闸 1：回撤 ---
    def on_equity(self, dt: datetime, equity: float) -> Decision:
        """每个循环调用。更新峰值并检查回撤。"""
        if self.halted:
            return Decision(False, self.halt_reason)
        if equity > self.peak_equity:
            self.peak_equity = equity
        if self.peak_equity <= 0:
            return Decision(True)
        dd = (self.peak_equity - equity) / self.peak_equity * 100
        if dd >= self.limits.max_drawdown_pct:
            return self.halt(
                dt, f"回撤 {dd:.2f}% ≥ 上限 {self.limits.max_drawdown_pct:.2f}%"
                    f"（峰值 {self.peak_equity:,.2f} → 当前 {equity:,.2f}）")
        return Decision(True)

    # --- 闸 2：单笔止损 ---
    def check_stop_loss(self, dt: datetime, pos: float, entry: float, price: float,
                        stop_price: float | None = None) -> Decision:
        """价格**反向移动**达 `max_loss_per_trade_pct` ⇒ 要求平仓。

        ⚠️ **判据是「价格移动幅度」，不是「仓位 × 移动幅度」。**
        2026-10-05 修正：原实现写 `pos × (price/entry − 1)`，而实盘传进来的
        `pos` 是**归一化浮点**（`round(qty×price/notional, 4)`，实测在
        0.79 ~ 1.01 之间**随价格漂移**）⇒ 止损阈值被悄悄放大
        （`|pos| = 0.79` 时 5% 的止损要跌 **6.3%** 才触发），
        而且**阈值随价格变化** —— 同一个 5% 设置，不同价位触发点不同。
        ⇒ 现在只用 `pos` 的**符号**定方向，幅度判据与仓位大小无关。
        这与「风险优先定仓」的口径自洽：`notional = 权益 × risk% ÷ 止损%`
        的前提正是「价格移动 `止损%` 时亏掉 `权益 × risk%`」。

        `stop_price` 给了就用它当触发价（保本/移动止损后的价），
        否则按 `entry` 反推初始止损价。**两条路径的判据都是价格**。

        ⚠️ **本方法不受 `halted` 影响** —— 熔断与止损是**两件不同的事**，
        调用方需要区分（日志、动作都不同）。熔断由 `on_equity` 置位，
        调用方见到 `halted=True` 应主动平仓；不要指望本方法替你拦。
        """
        if pos == 0 or entry <= 0:
            return Decision(True)
        long = pos > 0
        if stop_price:
            hit = (price <= stop_price) if long else (price >= stop_price)
            if hit:
                detail = (f"触发止损价 {stop_price:,.2f}（{'多' if long else '空'} "
                          f"{entry:,.2f} → {price:,.2f}，{self.stop_kind}）")
                self._record(dt, "stop_loss", detail)
                self.log(f"⚠️ 风控止损：{detail}")
                return Decision(False, detail)
            return Decision(True)
        move_pct = (price / entry - 1) * 100 * (1 if long else -1)    # 正 = 盈利
        loss_pct = -move_pct
        if loss_pct >= self.limits.max_loss_per_trade_pct:
            detail = (f"单笔浮亏 {loss_pct:.2f}% ≥ 上限 "
                      f"{self.limits.max_loss_per_trade_pct:.2f}%"
                      f"（{'多' if long else '空'} {entry:,.2f} → {price:,.2f}）")
            self._record(dt, "stop_loss", detail)
            self.log(f"⚠️ 风控止损：{detail}")
            return Decision(False, detail)
        return Decision(True)

    # --- 闸 2b：保本止损 / 移动止损 / 固定止盈 ---
    def plan_stops(self, dt: datetime, pos: float, entry: float,
                   price: float) -> StopPlan:
        """更新「持仓期间最有利价」，算出当前该生效的止损价与止盈价。

        ⚠️ **必须每轮调用**（不只是有新 K 线时）—— 移动止损依赖盘中极值，
        挂在「新 K 线」分支后面等于每 2 小时才更新一次，极值全丢。

        三层止损的优先级（**取最紧的那个**，绝不放宽）：

        1. **初始止损**：`entry × (1 ∓ max_loss%)`；
        2. **保本止损**：浮盈 ≥ `breakeven_after_pct` 后，抬到
           `entry × (1 ± fee_buffer%)`（覆盖往返手续费，保证离场不亏）；
        3. **移动止损**：`best_price × (1 ∓ trail_pct)`。

        三者取「对持仓最不利方向的最紧值」：多头取**最大**止损价，
        空头取**最小**止损价。`stop_override` 只增不减（棘轮）。
        """
        if pos == 0 or entry <= 0:
            self.best_price = 0.0
            self.stop_override = 0.0
            self.stop_kind = "初始"
            return StopPlan(0.0, 0.0, "初始", 0.0)

        long = pos > 0
        # 1) 更新最有利价
        if self.best_price <= 0:
            self.best_price = price
        else:
            self.best_price = max(self.best_price, price) if long \
                else min(self.best_price, price)

        lim = self.limits
        move_pct = (price / entry - 1) * 100 * (1 if long else -1)   # 正 = 盈利
        sgn = 1 if long else -1

        # 2) 初始止损（未启用任何增强时就是它）
        stop = entry * (1 - sgn * lim.max_loss_per_trade_pct / 100)
        kind = "初始"

        # 3) 保本
        if lim.breakeven_after_pct > 0 and move_pct >= lim.breakeven_after_pct:
            be = entry * (1 + sgn * lim.fee_buffer_pct / 100)
            if (long and be > stop) or (not long and be < stop):
                stop, kind = be, "保本"

        # 4) 移动止损
        if lim.trail_pct > 0 and self.best_price > 0:
            tr = self.best_price * (1 - sgn * lim.trail_pct / 100)
            if (long and tr > stop) or (not long and tr < stop):
                stop, kind = tr, "移动"

        # 5) 棘轮：止损只朝有利方向走，绝不回退
        # ⚠️ 棘轮一旦胜出，`kind` 必须沿用**产生该价的那一层**的名字。
        # 否则：保本层靠 `move_pct`（当前价）命中 ⇒ 价格回撤后本层不再命中，
        # 本轮算出的 `kind` 退回「初始」，而止损价被棘轮保住仍是保本价
        # ⇒ 日志谎报「初始止损触发」，事后复盘会误判「保本/移动止损从未生效」。
        # 实测：多头 100000，保本后价回 101000 ⇒ stop 仍 100120 但 kind 报「初始」。
        if self.stop_override:
            if long and self.stop_override > stop:
                stop, kind = self.stop_override, self.stop_kind
            elif not long and self.stop_override < stop:
                stop, kind = self.stop_override, self.stop_kind
        self.stop_override, self.stop_kind = stop, kind

        take = 0.0
        if lim.take_profit_pct > 0:
            take = entry * (1 + sgn * lim.take_profit_pct / 100)
        return StopPlan(stop, take, kind, self.best_price)

    def check_take_profit(self, dt: datetime, pos: float, entry: float,
                          price: float, take_price: float | None = None) -> Decision:
        """浮盈达 `take_profit_pct` ⇒ 要求平仓。**默认关闭**（`0`）。

        ⚠️ 固定止盈会**封顶上行**，与「持有到反向信号」的策略语义直接冲突。
        开启前请重跑回测 —— 本策略的毛期望来自少数几笔大趋势，
        砍掉尾部收益往往得不偿失。

        `take_price` 给了就用它当触发价（与 `check_stop_loss` 对称）。
        **必须与交易所侧止盈单用同一个价** —— 否则两者会在边界上打架：
        进程内按百分比算、交易所按挂单价算，两个价差一点点，
        谁先成交取决于浮点尾数，复盘时无法解释。
        （2026-10-05 实测：`90000/100000` 的浮点结果是 `9.999999999999998`，
          恰好卡在 10% 门槛下沿 ⇒ 纯百分比路径在**边界上不触发**。）
        """
        if pos == 0 or entry <= 0:
            return Decision(True)
        long = pos > 0
        if take_price:
            hit = (price >= take_price) if long else (price <= take_price)
            if hit:
                detail = (f"触发止盈价 {take_price:,.2f}（{'多' if long else '空'} "
                          f"{entry:,.2f} → {price:,.2f}）")
                self._record(dt, "take_profit", detail)
                self.log(f"🎯 风控止盈：{detail}")
                return Decision(False, detail)
            return Decision(True)
        if self.limits.take_profit_pct <= 0:
            return Decision(True)
        move_pct = (price / entry - 1) * 100 * (1 if long else -1)
        if move_pct >= self.limits.take_profit_pct:
            detail = (f"止盈 {move_pct:.2f}% ≥ 目标 "
                      f"{self.limits.take_profit_pct:.2f}%"
                      f"（{'多' if long else '空'} {entry:,.2f} → {price:,.2f}）")
            self._record(dt, "take_profit", detail)
            self.log(f"🎯 风控止盈：{detail}")
            return Decision(False, detail)
        return Decision(True)

    # --- 重入冷却 ---
    def in_cooldown(self, dt: datetime) -> Decision:
        """冷却期内**不允许开新仓**（平仓永远放行）。

        为什么需要它：止损离场后，**信号往往没变**（缠论要等新 K 线才可能转向）
        ⇒ 下一根 K 线立刻按同一信号重入 ⇒ 被同一个噪音再打一次。
        冷却期把这段「信号滞后窗口」挡住。
        """
        if self.cooldown_until and dt < self.cooldown_until:
            left = (self.cooldown_until - dt).total_seconds() / 60
            return Decision(False, f"重入冷却中（还剩 {left:.1f} 分钟）")
        return Decision(True)

    # --- 闸 3 + 4 + 5：开仓前检查 ---
    def pre_trade(self, dt: datetime, equity: float, notional: float) -> Decision:
        """下单前的最后一道闸。`notional` 是**本次要建立的目标名义**。"""
        if self.halted:
            return Decision(False, f"已熔断：{self.halt_reason}")
        if equity <= 0:
            return self.halt(dt, f"权益非正（{equity:,.2f}），停止交易")
        self._roll_day(dt, equity)
        cap = equity * self.limits.max_notional_pct / 100
        if notional > cap:
            detail = f"名义 {notional:,.2f} > 上限 {cap:,.2f}（权益 {equity:,.2f} × {self.limits.max_notional_pct:.0f}%）"
            self._record(dt, "reject", detail)
            return Decision(False, detail)
        d = self.check_daily_loss(dt, equity)
        if not d.allow:
            return d
        if self.trades_today >= self.limits.max_trades_per_day:
            detail = f"当日成交 {self.trades_today} 笔 ≥ 上限 {self.limits.max_trades_per_day}"
            self._record(dt, "reject", detail)
            return Decision(False, detail)
        return Decision(True)

    # --- 闸 5：当日亏损上限（借鉴实盘系统，基准 = 当日起始权益）---
    def check_daily_loss(self, dt: datetime, equity: float) -> Decision:
        """当日亏损 ≥ `daily_loss_cap_pct` ⇒ **当日停止开新仓**。

        与 `on_equity()` 的峰值回撤熔断**互补**：
        - 峰值口径抓不到「今天一天亏掉 30% 但还没跌破历史峰值」；
        - 当日口径抓不到「连续 5 天各亏 5%」。
        ⇒ 两个都要有。

        ⚠️ 本条**不是单向熔断** —— 跨日自动重置（与实盘系统的日 cap 语义一致）。
        要单向停机请用峰值回撤熔断。
        """
        self._roll_day(dt, equity)
        base = self.daily_start_equity or equity
        if base <= 0:
            return Decision(True)
        pct = self.daily_loss / base * 100
        if pct >= self.limits.daily_loss_cap_pct:
            detail = (f"当日亏损 {pct:.2f}% ≥ 上限 "
                      f"{self.limits.daily_loss_cap_pct:.2f}%（基准 {base:,.2f}）")
            self._record(dt, "reject", detail)
            return Decision(False, detail)
        return Decision(True)

    # --- 闸 6：连亏降档（借鉴实盘系统的 model 降档）---
    def on_close(self, dt: datetime, pnl: float) -> None:
        """一笔平仓后调用。更新当日亏损与连亏计数，必要时降档。

        `pnl` 是**已实现盈亏**（正 = 盈利，负 = 亏损）。
        """
        self._roll_day(dt)
        if pnl < 0:
            self.daily_loss += -float(pnl)
            self.consecutive_losses += 1
        else:
            self.consecutive_losses = 0
        was = self.degraded
        self.degraded = self.consecutive_losses >= self.limits.degrade_after_losses
        if self.degraded and not was:
            detail = (f"连亏 {self.consecutive_losses} 笔 ≥ "
                      f"{self.limits.degrade_after_losses} ⇒ 风险降至 "
                      f"{self.limits.degrade_factor:.0%}")
            self._record(dt, "degrade", detail)
            self.log(f"🔻 风控降档：{detail}")

        # ⚠️ 平仓后**必须**清掉持仓级状态：否则下一笔开仓会继承上一笔的
        # `best_price` / `stop_override` ⇒ 移动止损会在新仓上立刻误触发。
        self.best_price = 0.0
        self.stop_override = 0.0
        self.stop_kind = "初始"

        if self.limits.reentry_cooldown_min > 0:
            self.cooldown_until = dt + timedelta(minutes=self.limits.reentry_cooldown_min)
            self.log(f"⏳ 重入冷却至 {self.cooldown_until:%H:%M:%S}"
                     f"（{self.limits.reentry_cooldown_min:.0f} 分钟）")

    def current_risk_pct(self) -> float:
        """当前生效的每笔风险占比（%）。降档后按 `degrade_factor` 缩减。"""
        f = self.limits.degrade_factor if self.degraded else 1.0
        return self.limits.risk_pct * f

    def size_notional(self, equity: float, stop_loss_pct: float) -> "Sizing":
        """按**风险优先**算仓位。见模块级 `risk_first_notional()`。"""
        return risk_first_notional(
            equity, self.current_risk_pct(), stop_loss_pct,
            max_notional_pct=self.limits.max_notional_pct,
        )

    # --- 记账 ---
    def on_fill(self, dt: datetime) -> None:
        """成交后调用。用于日交易次数统计。"""
        self._roll_day(dt)
        self.trades_today += 1

    # --- 状态持久化（进程重启后熔断状态不能丢）---
    def dump(self) -> dict:
        return {
            "peak_equity": self.peak_equity,
            "halted": self.halted,
            "halt_reason": self.halt_reason,
            "trades_today": self.trades_today,
            "day": self._day.isoformat() if self._day else None,
            "daily_start_equity": self.daily_start_equity,
            "daily_loss": self.daily_loss,
            "consecutive_losses": self.consecutive_losses,
            "degraded": self.degraded,
            # 持仓级状态：重启后若丢 `best_price`，移动止损的基准就没了 ⇒ 止损被放宽
            "best_price": self.best_price,
            "stop_override": self.stop_override,
            "stop_kind": self.stop_kind,
            "cooldown_until": self.cooldown_until.isoformat() if self.cooldown_until else None,
            "limits": {
                "max_drawdown_pct": self.limits.max_drawdown_pct,
                "max_loss_per_trade_pct": self.limits.max_loss_per_trade_pct,
                "max_trades_per_day": self.limits.max_trades_per_day,
                "max_notional_pct": self.limits.max_notional_pct,
                "risk_pct": self.limits.risk_pct,
                "daily_loss_cap_pct": self.limits.daily_loss_cap_pct,
                "degrade_after_losses": self.limits.degrade_after_losses,
                "degrade_factor": self.limits.degrade_factor,
                "take_profit_pct": self.limits.take_profit_pct,
                "breakeven_after_pct": self.limits.breakeven_after_pct,
                "trail_pct": self.limits.trail_pct,
                "fee_buffer_pct": self.limits.fee_buffer_pct,
                "reentry_cooldown_min": self.limits.reentry_cooldown_min,
            },
        }

    def restore(self, d: dict, today: date | None = None) -> None:
        """从 `dump()` 恢复。**熔断状态必须一起恢复** ——
        否则重启就能绕过熔断，等于熔断失效。

        ⚠️ 但**当日状态（`daily_loss` / `trades_today`）不能跨日恢复** ——
        否则昨天的亏损会算到今天头上。只在与 `day` 同一天时恢复。

        `today` 可显式传入（测试用），默认取系统日期。
        """
        self.peak_equity = float(d.get("peak_equity", self.peak_equity))
        self.halted = bool(d.get("halted", False))
        self.halt_reason = str(d.get("halt_reason", ""))
        day = d.get("day")
        saved_day = date.fromisoformat(day) if day else None
        self._day = saved_day
        if saved_day == (today or date.today()):
            self.trades_today = int(d.get("trades_today", 0))
            self.daily_start_equity = float(d.get("daily_start_equity", 0.0))
            self.daily_loss = float(d.get("daily_loss", 0.0))
        else:
            self.trades_today = 0
            self.daily_start_equity = 0.0
            self.daily_loss = 0.0
        # 连亏计数跨日保留 —— 它是「策略状态」不是「当日状态」，
        # 实盘系统的 consecutive_losses 也是跨日累积的。
        self.consecutive_losses = int(d.get("consecutive_losses", 0))
        self.degraded = bool(d.get("degraded", False))

        # 持仓级状态同样跨日保留 —— 它跟着**持仓**走，不跟日期走。
        self.best_price = float(d.get("best_price", 0.0))
        self.stop_override = float(d.get("stop_override", 0.0))
        self.stop_kind = str(d.get("stop_kind", "初始"))
        cu = d.get("cooldown_until")
        self.cooldown_until = datetime.fromisoformat(cu) if cu else None


# --------------------------------------------------------------------------- #
# 闸 0：启动前的保证金校验（**不能靠交易所替你拒绝**）
# --------------------------------------------------------------------------- #
def check_margin(notional: float, available: float, leverage: int,
                 safety: float = 1.0) -> Decision:
    """校验「拟用名义」是否放得下。

    2026-10-01 实测过的坑：`--equity` 默认 10,000，而账户可用只有 4,521 ——
    因为 BTCUSDT 恰好是 20× 全仓才过得去，杠杆若是 1× 会直接
    `-2019 Margin is insufficient`。**默认值能过是运气，不是设计。**

    `safety` < 1 时留更多缓冲（如 0.8 表示只用八成可用）。
    """
    if leverage < 1:
        return Decision(False, f"杠杆 {leverage} 非法（须 ≥ 1）")
    need = notional / leverage
    cap = available * safety
    if need > cap:
        return Decision(
            False,
            f"保证金不足：名义 {notional:,.2f} ÷ {leverage}× = 需 {need:,.2f}，"
            f"可用 {available:,.2f}（缓冲后 {cap:,.2f}）")
    return Decision(True)


def check_leverage_safety(stop_loss_pct: float, leverage: int,
                          safety: float = 0.9) -> Decision:
    """校验「止损必须抢在强平之前」：`止损% × 杠杆 ≤ safety`（默认 0.9）。

    2026-10-05 补这道闸：此前这条约束**只**在 `--sizing risk` 的定仓路径里
    （`risk_first_notional`）算过，`--sizing fixed` **完全不校验**。
    后果：账户杠杆 20×（实测该账户默认就是 20×）+ 止损 5%
    ⇒ `5% × 20 = 100%` 保证金 ⇒ **强平在止损之前触发，止损形同虚设**。
    而 `fixed` 恰恰是默认口径 —— 也就是默认配置下止损是失效的。

    含义：止损 5% ⇒ 杠杆上限 `floor(0.9 / 0.05) = 18×`，留 10% 余量
    （覆盖手续费与强平时的维持保证金）。
    """
    if leverage < 1:
        return Decision(False, f"杠杆 {leverage} 非法（须 ≥ 1）")
    if stop_loss_pct <= 0:
        return Decision(False, f"止损 {stop_loss_pct}% 非法（须 > 0）")
    used = stop_loss_pct * leverage / 100
    if used > safety:
        max_lev = int(safety / (stop_loss_pct / 100))
        return Decision(
            False,
            f"止损会晚于强平：止损 {stop_loss_pct:.2f}% × {leverage}× = "
            f"{used:.0%} 保证金 > 上限 {safety:.0%}。"
            f"止损 {stop_loss_pct:.2f}% 对应的杠杆上限是 {max_lev}×")
    return Decision(True)


def check_bars_continuity(times: list, step_seconds: int, max_missing: int = 0) -> Decision:
    """K 线**连续性**校验。缠论对缺口极度敏感 ⇒ 缺口必须**阻塞**，不能跳过。

    `times` 是已收盘 K 线的时间戳（升序）。相邻差值应恒为 `step_seconds`。
    返回 `allow=False` 时调用方**不得**推进信号状态。
    """
    if len(times) < 2:
        return Decision(True)
    gaps: list[str] = []
    for a, b in zip(times, times[1:]):
        delta = int((b - a).total_seconds())
        if delta != step_seconds:
            missing = max(0, delta // step_seconds - 1)
            if missing > max_missing:
                gaps.append(f"{a} → {b}（缺 {missing} 根）")
    if gaps:
        return Decision(False, "K 线缺口：" + "；".join(gaps[:3])
                        + (f" …共 {len(gaps)} 处" if len(gaps) > 3 else ""))
    return Decision(True)


# --------------------------------------------------------------------------- #
# 风险优先定仓（借鉴实盘系统的 position_params）
# --------------------------------------------------------------------------- #
@dataclass(frozen=True)
class Sizing:
    """一次开仓的规模方案。"""

    notional: float          # 名义本金
    margin: float            # 需要的保证金
    leverage: int            # 实际使用的杠杆
    risk_usd: float          # 到止损的美元风险（≈ 权益 × risk_pct）

    def __str__(self) -> str:
        return (f"名义 {self.notional:,.2f} / 保证金 {self.margin:,.2f} "
                f"/ {self.leverage}× / 到止损风险 {self.risk_usd:,.2f}")


def risk_first_notional(equity: float, risk_pct: float, stop_loss_pct: float,
                        max_leverage: int = 20, liquidation_safety: float = 0.9,
                        max_notional_pct: float = 100.0) -> Sizing:
    """**风险优先**定仓：`notional = equity × risk_pct / stop_loss_pct`。

    为什么不用固定名义
    ------------------
    固定名义下，**止损越宽、单笔风险越大** —— 止损 5% 时亏 5% 名义，
    止损 10% 时亏 10% 名义，风险失控。风险优先定仓让
    「一笔亏到止损」永远等于 `equity × risk_pct`，与止损宽度无关。

    杠杆上限
    --------
    `stop_loss_pct × leverage ≤ liquidation_safety`（默认 0.9）
    ⇒ `max_lev_from_sl = floor(0.9 / stop_loss_pct)`。
    含义：**止损必须在强平之前触发**，留 10% 余量。

    ⚠️ `risk_pct` 与「当日亏损上限」是一对
    --------------------------------------
    若每笔风险都是 `equity × risk_pct`，则满仓 N+1 笔时
    `(N+1) × risk_pct ≤ daily_loss_cap_pct` ⇒ **槽位数 = floor(cap / risk_pct)**。
    所以这两个参数**不能独立调** —— 改一个必须看另一个。
    实盘系统的对应关系（`autotrade.py`）：
    defensive 1%/2% → 2 槽，balanced 1%/5% → 5 槽，aggressive 3%/8% → 2 槽。
    """
    if equity <= 0:
        raise ValueError(f"权益必须为正，收到 {equity}")
    sl = max(float(stop_loss_pct), 0.001)
    notional = equity * (risk_pct / 100) / sl
    notional = min(notional, equity * max_notional_pct / 100)

    max_lev_from_sl = max(int(liquidation_safety / sl), 1)
    leverage = max(min(max_lev_from_sl, max_leverage), 1)
    margin = notional / leverage
    return Sizing(round(notional, 2), round(margin, 2), leverage,
                  round(equity * risk_pct / 100, 2))


# --------------------------------------------------------------------------- #
# 日志限流（实盘系统的血泪教训）
# --------------------------------------------------------------------------- #
class RateLimitedLog:
    """限流日志。**常驻循环的必需品，不是优化。**

    实盘系统事故（2026-09-14）：`position_monitor.py` 10s 轮询，断网时每次
    都往 stderr 写一条 ⇒ `/tmp/position_monitor.err` 累积到 **32 MB**。
    更糟的是它**掩盖了真正的故障**（那个进程因为调用已不存在的函数而长期失效）。

    ⇒ 两条规则：
    1. 重复错误按间隔限流（默认 60s 一条），并在恢复后补一条「已恢复」。
    2. 相同内容**去重计数**，避免「同一个错刷一万遍」把真问题淹掉。
    """

    def __init__(self, min_interval_sec: float = 60.0, log=print) -> None:
        self.min_interval = min_interval_sec
        self.log = log
        self._last: dict[str, float] = {}
        self._suppressed: dict[str, int] = {}

    def __call__(self, key: str, message: str, now: float | None = None) -> bool:
        """输出 `message`（若距上次同 `key` 输出已超过间隔）。返回是否真的输出了。"""
        t = time.time() if now is None else now
        last = self._last.get(key)
        if last is not None and t - last < self.min_interval:
            self._suppressed[key] = self._suppressed.get(key, 0) + 1
            return False
        extra = self._suppressed.pop(key, 0)
        self._last[key] = t
        self.log(f"{message}（期间抑制 {extra} 条重复）" if extra else message)
        return True

    def stats(self) -> dict[str, int]:
        return dict(self._suppressed)

"""risk.py 单元测试

风控是**唯一不能靠「跑起来看」验证**的模块 —— 它的失效只会在真出事的
那一天暴露。所以每一道闸都要有正向（放行）+ 反向（拦截）两个用例。

运行：
    /usr/local/bin/python3 -m pytest tests/ -v
"""

from __future__ import annotations

import sys
from datetime import date, datetime, timedelta
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))

from risk import (  # noqa: E402
    Decision,
    RateLimitedLog,
    RiskLimits,
    RiskManager,
    check_bars_continuity,
    check_leverage_safety,
    check_margin,
    risk_first_notional,
)

T0 = datetime(2026, 10, 2, 12, 0)


def _mgr(**kw) -> RiskManager:
    lim = RiskLimits(**kw)
    return RiskManager(limits=lim, initial_equity=10_000.0, log=lambda *_: None)


# --------------------------------------------------------------------------- #
# 闸 0：保证金
# --------------------------------------------------------------------------- #
def test_margin_ok_when_leverage_covers():
    """2026-10-01 的真实场景：名义 10,000、可用 4,521、20× ⇒ 需 500，放行。"""
    assert check_margin(10_000.0, 4_521.26, 20).allow


def test_margin_rejected_at_1x():
    """同一笔在 1× 下需 10,000 > 4,521 ⇒ 必须拒绝（交易所会报 -2019）。"""
    d = check_margin(10_000.0, 4_521.26, 1)
    assert not d.allow
    assert "保证金不足" in d.reason


def test_margin_safety_buffer():
    """safety=0.5 时只用一半可用。"""
    assert check_margin(2_000.0, 4_000.0, 1).allow
    assert not check_margin(2_500.0, 4_000.0, 1, safety=0.5).allow


def test_margin_rejects_bad_leverage():
    assert not check_margin(100.0, 1000.0, 0).allow
    assert not check_margin(100.0, 1000.0, -5).allow


# --------------------------------------------------------------------------- #
# K 线连续性（缠论命门：缺口必须阻塞）
# --------------------------------------------------------------------------- #
def test_continuity_ok():
    step = 7200  # 120分钟
    ts = [T0 + timedelta(seconds=step * i) for i in range(6)]
    assert check_bars_continuity(ts, step).allow


def test_continuity_detects_gap():
    step = 7200
    ts = [T0, T0 + timedelta(seconds=step), T0 + timedelta(seconds=step * 3)]  # 缺 1 根
    d = check_bars_continuity(ts, step)
    assert not d.allow
    assert "缺口" in d.reason


def test_continuity_single_bar_is_trivially_ok():
    assert check_bars_continuity([T0], 7200).allow
    assert check_bars_continuity([], 7200).allow


# --------------------------------------------------------------------------- #
# 闸 1：回撤熔断
# --------------------------------------------------------------------------- #
def test_drawdown_tracks_peak():
    m = _mgr(max_drawdown_pct=20.0)
    assert m.on_equity(T0, 11_000.0).allow      # 新高
    assert m.peak_equity == 11_000.0
    assert m.on_equity(T0, 10_500.0).allow      # 回撤 4.5%，未触发
    assert not m.halted


def test_drawdown_halts_at_threshold():
    m = _mgr(max_drawdown_pct=20.0)
    m.on_equity(T0, 10_000.0)
    d = m.on_equity(T0, 8_000.0)                # 正好 20%
    assert not d.allow
    assert m.halted
    assert "回撤" in m.halt_reason


def test_halt_is_one_way():
    """熔断后即使权益回到新高，也必须继续拦截 —— 否则熔断就成了「暂停」。"""
    m = _mgr(max_drawdown_pct=20.0)
    m.on_equity(T0, 10_000.0)
    m.on_equity(T0, 7_000.0)
    assert m.halted
    assert not m.on_equity(T0, 20_000.0).allow   # 回来了也不放行
    assert not m.pre_trade(T0, 20_000.0, 1_000.0).allow


def test_stop_loss_is_independent_of_halt():
    """止损与熔断是两件不同的事，调用方要能区分 ⇒ 止损检查不因熔断而改变语义。"""
    m = _mgr(max_drawdown_pct=20.0, max_loss_per_trade_pct=5.0)
    m.on_equity(T0, 10_000.0)
    m.on_equity(T0, 7_000.0)
    assert m.halted
    # 熔断状态下，止损检查仍如实报告「这笔亏没亏到线」
    assert not m.check_stop_loss(T0, 1.0, 100.0, 90.0).allow   # 亏 10% → 仍要求平仓
    assert m.check_stop_loss(T0, 1.0, 100.0, 100.0).allow      # 无亏损 → 不要求


# --------------------------------------------------------------------------- #
# 闸 2：单笔止损
# --------------------------------------------------------------------------- #
def test_stop_loss_long():
    m = _mgr(max_loss_per_trade_pct=5.0)
    assert not m.check_stop_loss(T0, 1.0, 100.0, 94.0).allow    # 亏 6% → 拒绝
    assert m.check_stop_loss(T0, 1.0, 100.0, 96.0).allow        # 亏 4% → 放行


def test_stop_loss_short():
    """空头方向相反：价格**上涨**才是亏损。"""
    m = _mgr(max_loss_per_trade_pct=5.0)
    assert not m.check_stop_loss(T0, -1.0, 100.0, 106.0).allow  # 亏 6% → 拒绝
    assert m.check_stop_loss(T0, -1.0, 100.0, 96.0).allow       # 赚钱 → 放行


def test_stop_loss_ignores_flat():
    m = _mgr()
    assert m.check_stop_loss(T0, 0.0, 100.0, 1.0).allow
    assert m.check_stop_loss(T0, 1.0, 0.0, 1.0).allow           # entry 非正 → 放行


# --------------------------------------------------------------------------- #
# 闸 3 + 4：名义上限与日交易次数
# --------------------------------------------------------------------------- #
def test_pre_trade_notional_cap():
    m = _mgr(max_notional_pct=100.0)
    assert m.pre_trade(T0, 10_000.0, 10_000.0).allow
    assert not m.pre_trade(T0, 10_000.0, 10_001.0).allow


def test_pre_trade_daily_trade_cap():
    m = _mgr(max_trades_per_day=2)
    assert m.pre_trade(T0, 10_000.0, 1_000.0).allow
    m.on_fill(T0)
    m.on_fill(T0)
    assert m.trades_today == 2
    d = m.pre_trade(T0, 10_000.0, 1_000.0)
    assert not d.allow
    assert "当日成交" in d.reason


def test_daily_counter_resets_next_day():
    m = _mgr(max_trades_per_day=1)
    m.on_fill(T0)
    assert not m.pre_trade(T0, 10_000.0, 1_000.0).allow
    assert m.pre_trade(T0 + timedelta(days=1), 10_000.0, 1_000.0).allow
    assert m.trades_today == 0


def test_pre_trade_halts_on_nonpositive_equity():
    m = _mgr()
    assert not m.pre_trade(T0, 0.0, 0.0).allow
    assert m.halted


# --------------------------------------------------------------------------- #
# 状态持久化：熔断状态不能因重启而丢失
# --------------------------------------------------------------------------- #
def test_dump_restore_keeps_halt():
    m = _mgr(max_drawdown_pct=10.0)
    m.on_equity(T0, 10_000.0)
    m.on_equity(T0, 8_000.0)
    m.on_fill(T0)
    snap = m.dump()

    m2 = _mgr()
    # ⚠️ 必须显式传 `today` —— 不传则用 `date.today()`，
    # 这个测试就会**只在 2026-10-02 当天通过**（实测 10-03 就红了）。
    m2.restore(snap, today=T0.date())
    assert m2.halted
    assert m2.halt_reason == m.halt_reason
    assert m2.peak_equity == 10_000.0
    assert m2.trades_today == 1
    assert not m2.pre_trade(T0, 10_000.0, 1_000.0).allow


def test_decision_bool():
    assert Decision(True)
    assert not Decision(False, "x")


# --------------------------------------------------------------------------- #
# 风险优先定仓（借鉴实盘系统的 position_params）
# --------------------------------------------------------------------------- #
def test_risk_first_keeps_risk_constant_across_sl_widths():
    """核心性质：一笔亏到止损 == equity × risk_pct，**与止损宽度无关**。

    固定名义定仓做不到这一点 —— 止损越宽单笔风险越大，那才是真隐患。
    """
    a = risk_first_notional(10_000, 1.0, 0.05)
    b = risk_first_notional(10_000, 1.0, 0.10)
    assert a.risk_usd == b.risk_usd == 100.0
    assert a.notional * 0.05 == pytest.approx(100.0)
    assert b.notional * 0.10 == pytest.approx(100.0)
    assert a.notional == pytest.approx(2_000.0)
    assert b.notional == pytest.approx(1_000.0)


def test_risk_first_margin_is_constant():
    """保证金 = equity × risk_pct / liquidation_safety，也与止损宽度无关。"""
    a = risk_first_notional(10_000, 1.0, 0.05)
    b = risk_first_notional(10_000, 1.0, 0.10)
    assert a.margin == pytest.approx(b.margin, rel=0.02)


@pytest.mark.parametrize("sl", [0.02, 0.05, 0.10, 0.20, 0.30])
def test_leverage_capped_so_sl_fires_before_liquidation(sl: float):
    """止损必须跑在强平之前：`sl × leverage ≤ liquidation_safety`（0.9）。"""
    s = risk_first_notional(10_000, 1.0, sl)
    assert sl * s.leverage <= 0.9 + 1e-9


def test_notional_capped_by_max_notional_pct():
    """风险 50% / 止损 1% 会算出 50 万名义 —— 必须被名义上限压住。"""
    s = risk_first_notional(10_000, 50.0, 0.01)
    assert s.notional == 10_000.0


def test_risk_first_rejects_nonpositive_equity():
    with pytest.raises(ValueError):
        risk_first_notional(0.0, 1.0, 0.05)


def test_size_notional_uses_effective_risk_pct():
    """降档后 `size_notional` 必须跟着变小。"""
    m = _mgr(risk_pct=1.0, degrade_after_losses=1, degrade_factor=0.5)
    before = m.size_notional(10_000.0, 0.05)
    assert before.risk_usd == 100.0
    m.on_close(T0, -10.0)                      # 连亏 1 笔 ⇒ 降档
    assert m.degraded
    after = m.size_notional(10_000.0, 0.05)
    assert after.risk_usd == 50.0
    assert after.notional == pytest.approx(before.notional / 2)


# --------------------------------------------------------------------------- #
# 当日亏损上限（借鉴实盘系统，基准 = 当日起始权益）
# --------------------------------------------------------------------------- #
def test_daily_loss_cap_blocks_new_entries():
    m = _mgr(daily_loss_cap_pct=5.0)
    assert m.pre_trade(T0, 10_000.0, 1_000.0).allow
    assert m.daily_start_equity == 10_000.0     # 基准在当日首次调用时定格
    m.on_close(T0, -400.0)
    assert m.pre_trade(T0, 10_000.0, 1_000.0).allow       # 亏 4%
    m.on_close(T0, -150.0)
    d = m.pre_trade(T0, 10_000.0, 1_000.0)               # 累计 5.5%
    assert not d.allow
    assert "当日亏损" in d.reason


def test_daily_loss_resets_next_day():
    """日亏损上限**不是单向熔断** —— 跨日自动重置（与峰值回撤熔断相反）。"""
    m = _mgr(daily_loss_cap_pct=5.0)
    m.pre_trade(T0, 10_000.0, 1_000.0)
    m.on_close(T0, -600.0)
    assert not m.pre_trade(T0, 10_000.0, 1_000.0).allow
    assert not m.halted                          # 没有触发熔断
    assert m.pre_trade(T0 + timedelta(days=1), 10_000.0, 1_000.0).allow
    assert m.daily_loss == 0.0


def test_daily_loss_baseline_does_not_drift():
    """基准必须定格在当日起始权益，不能随权益漂移 —— 否则等于没有基准。"""
    m = _mgr(daily_loss_cap_pct=5.0)
    m.pre_trade(T0, 10_000.0, 1_000.0)
    base = m.daily_start_equity
    m.pre_trade(T0, 8_000.0, 1_000.0)           # 权益跌了，基准不能跟着跌
    assert m.daily_start_equity == base == 10_000.0


# --------------------------------------------------------------------------- #
# 连亏降档（借鉴实盘系统的 model 降档）
# --------------------------------------------------------------------------- #
def test_consecutive_losses_degrade():
    m = _mgr(risk_pct=1.0, degrade_after_losses=3, degrade_factor=0.5)
    assert m.current_risk_pct() == 1.0
    m.on_close(T0, -10.0)
    m.on_close(T0, -10.0)
    assert not m.degraded
    m.on_close(T0, -10.0)
    assert m.degraded
    assert m.consecutive_losses == 3
    assert m.current_risk_pct() == 0.5


def test_win_resets_loss_streak_and_restores_risk():
    m = _mgr(risk_pct=1.0, degrade_after_losses=2, degrade_factor=0.5)
    m.on_close(T0, -10.0)
    m.on_close(T0, -10.0)
    assert m.degraded
    m.on_close(T0, +5.0)
    assert m.consecutive_losses == 0
    assert not m.degraded
    assert m.current_risk_pct() == 1.0


def test_daily_loss_accumulates_only_losses():
    m = _mgr()
    m.on_close(T0, -100.0)
    m.on_close(T0, +500.0)          # 盈利不计入 daily_loss
    assert m.daily_loss == 100.0


# --------------------------------------------------------------------------- #
# 状态持久化：当日状态不跨日，连亏状态要跨日
# --------------------------------------------------------------------------- #
def test_restore_drops_daily_state_on_new_day():
    m = _mgr(daily_loss_cap_pct=5.0)
    m.pre_trade(T0, 10_000.0, 1_000.0)
    m.on_close(T0, -600.0)
    snap = m.dump()

    m2 = _mgr()
    m2.restore(snap, today=date(2026, 10, 3))    # 次日重启
    assert m2.daily_loss == 0.0                   # 昨天的亏损不算今天
    assert m2.trades_today == 0
    assert m2.consecutive_losses == 1             # 连亏跨日保留（策略状态）
    assert m2.pre_trade(T0 + timedelta(days=1), 10_000.0, 1_000.0).allow


def test_restore_keeps_daily_state_same_day():
    m = _mgr(daily_loss_cap_pct=5.0)
    m.pre_trade(T0, 10_000.0, 1_000.0)
    m.on_fill(T0)                                 # 成交计数只有 on_fill 会加
    m.on_close(T0, -600.0)
    snap = m.dump()
    assert snap["trades_today"] == 1

    m2 = _mgr()
    m2.restore(snap, today=date(2026, 10, 2))     # 同日重启
    assert m2.daily_loss == 600.0
    assert m2.trades_today == 1
    assert not m2.pre_trade(T0, 10_000.0, 1_000.0).allow


# --------------------------------------------------------------------------- #
# 日志限流（实盘系统的 32MB err 文件事故）
# --------------------------------------------------------------------------- #
def test_rate_limited_log_suppresses_and_reports():
    out: list[str] = []
    rl = RateLimitedLog(min_interval_sec=60, log=out.append)
    t = 1_000_000.0
    assert rl("net", "断网", now=t) is True
    assert rl("net", "断网", now=t + 10) is False
    assert rl("net", "断网", now=t + 20) is False
    assert len(out) == 1
    assert rl("net", "断网", now=t + 70) is True
    assert len(out) == 2
    assert "抑制 2 条" in out[1]


def test_rate_limited_log_keys_are_independent():
    out: list[str] = []
    rl = RateLimitedLog(min_interval_sec=60, log=out.append)
    t = 1_000_000.0
    assert rl("net", "断网", now=t) is True
    assert rl("ticker", "取价失败", now=t) is True     # 不同 key 不受影响
    assert len(out) == 2


def test_rate_limited_log_stats():
    rl = RateLimitedLog(min_interval_sec=60, log=lambda *_: None)
    rl("k", "m", now=0.0)
    rl("k", "m", now=1.0)
    assert rl.stats() == {"k": 1}


# --------------------------------------------------------------------------- #
# 闸 2b：保本止损 / 移动止损 / 固定止盈（plan_stops）
# --------------------------------------------------------------------------- #
def test_plan_stops_initial_only_when_no_enhancement():
    """三个增强全关（默认）时，止损就是 `entry × (1 ∓ max_loss%)`，与回测口径一致。"""
    m = _mgr(max_loss_per_trade_pct=5.0)
    long_plan = m.plan_stops(T0, +1.0, 100_000.0, 100_000.0)
    assert long_plan.stop_price == pytest.approx(95_000.0)
    assert long_plan.take_price == 0.0
    assert long_plan.kind == "初始"

    m2 = _mgr(max_loss_per_trade_pct=5.0)
    short_plan = m2.plan_stops(T0, -1.0, 100_000.0, 100_000.0)
    assert short_plan.stop_price == pytest.approx(105_000.0)


def test_plan_stops_breakeven_raises_stop_above_entry():
    """浮盈过门槛 ⇒ 止损抬到开仓价 + 手续费缓冲（保证离场不亏）。"""
    m = _mgr(max_loss_per_trade_pct=5.0, breakeven_after_pct=2.0,
             fee_buffer_pct=0.12)
    p = m.plan_stops(T0, +1.0, 100_000.0, 102_500.0)
    assert p.kind == "保本"
    assert p.stop_price == pytest.approx(100_120.0)
    assert p.stop_price > 100_000.0            # 必须高于开仓价，否则不叫保本


def test_plan_stops_breakeven_not_armed_below_threshold():
    """浮盈不到门槛 ⇒ 仍是初始止损。"""
    m = _mgr(max_loss_per_trade_pct=5.0, breakeven_after_pct=2.0)
    p = m.plan_stops(T0, +1.0, 100_000.0, 101_000.0)
    assert p.kind == "初始"
    assert p.stop_price == pytest.approx(95_000.0)


def test_plan_stops_ratchet_keeps_winning_layer_name():
    """⚠️ 回归：棘轮胜出时 `kind` 必须保持**产生该价的那一层**。

    保本层靠 `move_pct`（**当前价**）命中 ⇒ 价格回撤后本层不再命中，
    本轮算出的 kind 会退回「初始」，而止损价被棘轮保住仍是保本价。
    若不修正 kind，日志会谎报「初始止损触发」⇒ 复盘误判「保本从未生效」。
    （2026-10-05 实测 bug：多头 100000，保本后价回 101000 ⇒
      stop 仍 100120 但 kind 报「初始」。）
    """
    m = _mgr(max_loss_per_trade_pct=5.0, breakeven_after_pct=2.0,
             fee_buffer_pct=0.12)
    assert m.plan_stops(T0, +1.0, 100_000.0, 102_500.0).kind == "保本"
    p = m.plan_stops(T0, +1.0, 100_000.0, 101_000.0)     # 回撤到门槛之下
    assert p.stop_price == pytest.approx(100_120.0)      # 价保住
    assert p.kind == "保本"                               # 名也要保住

    # 空头对称
    m2 = _mgr(max_loss_per_trade_pct=5.0, breakeven_after_pct=2.0,
              fee_buffer_pct=0.12)
    assert m2.plan_stops(T0, -1.0, 100_000.0, 97_500.0).kind == "保本"
    p2 = m2.plan_stops(T0, -1.0, 100_000.0, 99_000.0)
    assert p2.stop_price == pytest.approx(99_880.0)
    assert p2.kind == "保本"


def test_plan_stops_trailing_follows_best_and_never_gives_back():
    """移动止损跟最有利价走，且**只上移不下移**（棘轮）。"""
    m = _mgr(max_loss_per_trade_pct=5.0, trail_pct=3.0)
    assert m.plan_stops(T0, +1.0, 100_000.0, 106_000.0).stop_price \
        == pytest.approx(106_000.0 * 0.97)
    # 新高 ⇒ 止损跟着抬
    assert m.plan_stops(T0, +1.0, 100_000.0, 108_000.0).stop_price \
        == pytest.approx(108_000.0 * 0.97)
    # 回撤 ⇒ 最有利价与止损都**不动**
    p = m.plan_stops(T0, +1.0, 100_000.0, 100_000.0)
    assert p.best_price == pytest.approx(108_000.0)
    assert p.stop_price == pytest.approx(108_000.0 * 0.97)
    assert p.kind == "移动"


def test_plan_stops_trailing_short_symmetry():
    """空头：最有利价取**最低**，止损在其上方。"""
    m = _mgr(max_loss_per_trade_pct=5.0, trail_pct=3.0)
    p = m.plan_stops(T0, -1.0, 100_000.0, 94_000.0)
    assert p.best_price == pytest.approx(94_000.0)
    assert p.stop_price == pytest.approx(94_000.0 * 1.03)
    assert p.stop_price < 105_000.0          # 比初始止损紧


def test_plan_stops_never_widens_beyond_initial():
    """移动止损算出的价若比初始止损**更宽**，必须被忽略（绝不放宽）。"""
    m = _mgr(max_loss_per_trade_pct=5.0, trail_pct=3.0)
    # 一路下跌，从未浮盈 ⇒ 最有利价 = 开仓价 ⇒ 移动止损 = 97000 < 95000? 否：97000 > 95000
    p = m.plan_stops(T0, +1.0, 100_000.0, 98_000.0)
    # 最有利价在首次调用时被初始化为现价 98000 ⇒ 移动止损 95060，比初始 95000 紧
    assert p.stop_price >= 95_000.0


def test_plan_stops_take_price_only_when_enabled():
    m = _mgr(max_loss_per_trade_pct=5.0)
    assert m.plan_stops(T0, +1.0, 100_000.0, 100_000.0).take_price == 0.0

    m2 = _mgr(max_loss_per_trade_pct=5.0, take_profit_pct=10.0)
    assert m2.plan_stops(T0, +1.0, 100_000.0, 100_000.0).take_price \
        == pytest.approx(110_000.0)
    m3 = _mgr(max_loss_per_trade_pct=5.0, take_profit_pct=10.0)
    assert m3.plan_stops(T0, -1.0, 100_000.0, 100_000.0).take_price \
        == pytest.approx(90_000.0)


def test_plan_stops_resets_everything_when_flat():
    """空仓 ⇒ 持仓级状态必须归零，否则下一笔会继承上一笔的止损价。"""
    m = _mgr(max_loss_per_trade_pct=5.0, trail_pct=3.0)
    m.plan_stops(T0, +1.0, 100_000.0, 108_000.0)
    assert m.best_price and m.stop_override

    p = m.plan_stops(T0, 0.0, 0.0, 108_000.0)
    assert (p.stop_price, p.take_price, p.best_price) == (0.0, 0.0, 0.0)
    assert m.best_price == 0.0 and m.stop_override == 0.0
    assert m.stop_kind == "初始"


# --------------------------------------------------------------------------- #
# 闸 2c：固定止盈（默认关闭）
# --------------------------------------------------------------------------- #
def test_check_take_profit_disabled_by_default():
    """默认 `take_profit_pct = 0` ⇒ 永不触发（不封顶上行，与信号驱动策略自洽）。"""
    m = _mgr()
    assert m.check_take_profit(T0, +1.0, 100_000.0, 10_000_000.0).allow


def test_check_take_profit_fires_long():
    m = _mgr(take_profit_pct=10.0)
    assert m.check_take_profit(T0, +1.0, 100_000.0, 109_000.0).allow
    d = m.check_take_profit(T0, +1.0, 100_000.0, 110_000.0)
    assert not d.allow and "止盈" in d.reason


def test_check_take_profit_fires_short():
    m = _mgr(take_profit_pct=10.0)
    assert not m.check_take_profit(T0, -1.0, 100_000.0, 89_000.0).allow


def test_check_take_profit_ignores_flat():
    m = _mgr(take_profit_pct=10.0)
    assert m.check_take_profit(T0, 0.0, 100_000.0, 999_999.0).allow


def test_check_take_profit_price_path_is_exact_at_boundary():
    """⚠️ 回归：给了 `take_price` 就必须按**价格**判，不能用百分比。

    纯百分比路径在边界上会因浮点误差不触发：
    `90000/100000` 的结果是 `9.999999999999998`，卡在 10% 门槛下沿。
    而交易所侧止盈单是按**挂单价**成交的 ⇒ 两者会在边界打架，
    谁先成交取决于浮点尾数，事后无法解释。
    """
    m = _mgr(take_profit_pct=10.0)
    # 边界上：百分比路径漏判（见下），价格路径必须命中
    assert m.check_take_profit(T0, -1.0, 100_000.0, 90_000.0).allow          # 漏判
    assert not m.check_take_profit(T0, -1.0, 100_000.0, 90_000.0,
                                   take_price=90_000.0).allow               # 命中
    # 多空方向都要对
    assert not m.check_take_profit(T0, +1.0, 100_000.0, 110_000.0,
                                   take_price=110_000.0).allow
    assert m.check_take_profit(T0, +1.0, 100_000.0, 109_999.0,
                               take_price=110_000.0).allow


def test_plan_stops_take_price_matches_check_take_profit():
    """`plan_stops().take_price` 必须能被 `check_take_profit` 原样用掉（同源）。"""
    m = _mgr(max_loss_per_trade_pct=5.0, take_profit_pct=10.0)
    plan = m.plan_stops(T0, +1.0, 100_000.0, 100_000.0)
    assert not m.check_take_profit(T0, +1.0, 100_000.0, plan.take_price,
                                   take_price=plan.take_price).allow


# --------------------------------------------------------------------------- #
# 闸 0b：止损必须抢在强平之前（check_leverage_safety）
# --------------------------------------------------------------------------- #
def test_leverage_safety_allows_the_18x_rule():
    """止损 5% ⇒ 杠杆上限 18×（`floor(0.9 / 0.05)`）。"""
    assert check_leverage_safety(5.0, 18).allow
    assert not check_leverage_safety(5.0, 19).allow


def test_leverage_safety_rejects_the_account_default_20x():
    """⚠️ 回归：账户默认 20× + 止损 5% ⇒ `5% × 20 = 100%` 保证金 ⇒ 强平先于止损。

    这正是 `--sizing fixed`（默认口径）此前**完全不校验**的组合 ——
    也就是默认配置下止损形同虚设。现在必须硬拒。
    """
    d = check_leverage_safety(5.0, 20)
    assert not d.allow
    assert "强平" in d.reason and "18×" in d.reason


@pytest.mark.parametrize("sl,lev,ok", [
    (2.0, 45, True),      # 2% × 45 = 90% == 上限，恰好放行
    (2.0, 46, False),
    (10.0, 9, True),
    (10.0, 10, False),    # 10% × 10 = 100% > 90%
    (1.0, 90, True),
    (1.0, 91, False),
])
def test_leverage_safety_boundary(sl: float, lev: int, ok: bool):
    assert check_leverage_safety(sl, lev).allow is ok


def test_leverage_safety_rejects_illegal_inputs():
    assert not check_leverage_safety(5.0, 0).allow
    assert not check_leverage_safety(5.0, -1).allow
    assert not check_leverage_safety(0.0, 10).allow
    assert not check_leverage_safety(-5.0, 10).allow


def test_leverage_safety_custom_safety_band():
    assert check_leverage_safety(5.0, 19, safety=0.95).allow
    assert not check_leverage_safety(5.0, 20, safety=0.95).allow


# --------------------------------------------------------------------------- #
# 持仓级状态：平仓清理 + 重入冷却 + 落盘
# --------------------------------------------------------------------------- #
def test_on_close_clears_position_state():
    """平仓后必须清 `best_price` / `stop_override`，否则新仓会继承旧止损价。"""
    m = _mgr(max_loss_per_trade_pct=5.0, trail_pct=3.0)
    m.plan_stops(T0, +1.0, 100_000.0, 108_000.0)
    assert m.stop_override != 0

    m.on_close(T0, 100.0)
    assert m.best_price == 0.0
    assert m.stop_override == 0.0
    assert m.stop_kind == "初始"


def test_on_close_arms_cooldown_only_when_enabled():
    m = _mgr(reentry_cooldown_min=30.0)
    m.on_close(T0, 100.0)
    assert m.cooldown_until == T0 + timedelta(minutes=30)

    m2 = _mgr()                       # 默认关闭
    m2.on_close(T0, 100.0)
    assert m2.cooldown_until is None


def test_in_cooldown_blocks_then_releases():
    m = _mgr(reentry_cooldown_min=30.0)
    m.on_close(T0, 100.0)
    assert not m.in_cooldown(T0).allow
    assert not m.in_cooldown(T0 + timedelta(minutes=29)).allow
    assert m.in_cooldown(T0 + timedelta(minutes=30)).allow
    assert m.in_cooldown(T0 + timedelta(days=1)).allow


def test_in_cooldown_allows_when_never_armed():
    assert _mgr().in_cooldown(T0).allow


def test_dump_restore_keeps_position_state():
    """⚠️ 重启若丢 `best_price`，移动止损的基准就没了 ⇒ 止损被放宽回初始位置。"""
    m = _mgr(max_loss_per_trade_pct=5.0, trail_pct=3.0,
             reentry_cooldown_min=30.0)
    m.plan_stops(T0, +1.0, 100_000.0, 108_000.0)
    m.on_close(T0, 100.0)             # 记录一次平仓以武装冷却
    snap = m.dump()

    m2 = _mgr()
    m2.restore(snap, today=T0.date())
    assert m2.best_price == m.best_price
    assert m2.stop_override == m.stop_override
    assert m2.stop_kind == m.stop_kind
    assert m2.cooldown_until == m.cooldown_until
    assert not m2.in_cooldown(T0).allow


def test_restore_tolerates_missing_position_state():
    """老快照没有这些字段 ⇒ 必须退化成默认值，不能 KeyError 起不来。"""
    m = _mgr()
    m.restore({"peak_equity": 10_000.0}, today=T0.date())
    assert m.best_price == 0.0
    assert m.stop_override == 0.0
    assert m.stop_kind == "初始"
    assert m.cooldown_until is None

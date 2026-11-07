"""live_loop.py 的状态持久化、平仓记账与 tick 顺序单元测试

轮询循环本身要连交易所，不适合整链路单测；但三处**纯逻辑**必须有测试：

1. **状态落盘/恢复** —— 「重启后熔断是否仍然有效」的唯一保障。
2. **平仓记账（`_rebalance`）** —— 决定「当日亏损上限」和「连亏降档」能不能触发。
   这两条闸如果记账错了，要么永不触发（风控形同虚设），
   要么被每次开仓误触发（降档逻辑报废）。两种都不会在 dry 跑里报错。
3. **`tick()` 的执行顺序** —— 两个已修的真 bug 的回归保护：
   - 风控（熔断/止损/当日亏损）曾被排在 `if not new: return` **之后**
     ⇒ **信号不变时就没有风控**，止损最迟晚一整个 K 线周期（120分钟 ⇒ 2 小时）。
   - `state.target` 曾在 `trader.update()` **之前**赋值
     ⇒ 每次调仓都用上一根 K 线的信号，**整整晚一根**。

运行：
    /usr/local/bin/python3 -m pytest tests/ -v
"""

from __future__ import annotations

import json
import sys
import tempfile
from datetime import datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))

import live_loop  # noqa: E402
from binance_futures_demo import BinanceFuturesError  # noqa: E402
from live_loop import PROTECT_EVERY, LiveLoop, LoopState  # noqa: E402
from live_runner import DryRunBroker  # noqa: E402
from risk import StopPlan  # noqa: E402
from risk import RiskLimits, RiskManager  # noqa: E402

DT = datetime(2026, 10, 2, 12, 0)
STEP = 7200          # 120分钟


# --------------------------------------------------------------------------- #
# tick() 的替身：不连交易所、不依赖 czsc
# --------------------------------------------------------------------------- #
class _Bar:
    def __init__(self, dt: datetime, close: float):
        self.dt, self.close = dt, close


class _FakePos:
    def __init__(self, pos: float):
        self.pos = pos


class _FakeTrader:
    """最小 trader 替身。`update()` 会把仓位翻成 +1，用来验证「读取时机」。"""

    def __init__(self, pos: float = 0.0):
        self._pos = pos
        self.pos_changed = False
        self.n_updates = 0

    def update(self, bar) -> None:
        self.n_updates += 1
        self._pos = 1.0
        self.pos_changed = True

    def get_position(self, name: str) -> _FakePos:
        return _FakePos(self._pos)

    def dump_state(self) -> bytes:
        return b""


def _bars(closes: list[float], last_dt: datetime, gaps: list[int] | None = None) -> list:
    """从最后一根往前倒推构造连续 K 线。`gaps` 可注入缺口（单位：根）。"""
    out = []
    n = len(closes)
    for i, c in enumerate(closes):
        offset = (n - 1 - i) * STEP
        if gaps:
            offset += sum(g * STEP for g in gaps if i < n - 1)
        out.append(_Bar(last_dt - timedelta(seconds=offset), c))
    return out


def _harness(tmp_path: Path, bars: list, trader, broker=None, risk=None,
             last_bar_dt: str = "") -> LiveLoop:
    """装配一个跳过 `__init__` 的 `LiveLoop`（`__init__` 要连交易所、读凭证）。"""
    lp = LiveLoop.__new__(LiveLoop)
    lp.args = SimpleNamespace(sizing="fixed", equity=10_000.0)
    lp.log = lambda *a, **k: None
    lp.err_log = lambda *a, **k: None
    lp.state_dir = tmp_path
    lp.step_sec = STEP
    lp.freq = "120分钟"
    lp.symbol = "BTCUSDT"
    lp.notional = 10_000.0
    lp.trader = trader
    lp.broker = broker if broker is not None else DryRunBroker(initial_equity=10_000.0)
    lp.risk = risk if risk is not None else RiskManager(limits=RiskLimits(),
                                                        initial_equity=10_000.0)
    lp.state = LoopState(last_bar_dt=last_bar_dt)
    lp._fetch = lambda n: bars
    # 单测一律走「非合约」路径 ⇒ `_sync_protection()` 直接返回，不碰交易所
    lp.fut = False
    lp.backstop_mult = 0.0
    lp._protect_key = None
    lp._protect_tick = 0
    return lp


# --------------------------------------------------------------------------- #
# 状态持久化
# --------------------------------------------------------------------------- #
def test_load_missing_returns_default(tmp_path: Path):
    s = LoopState.load(tmp_path / "nope.json")
    assert s.symbol == ""
    assert s.n_ticks == 0
    assert s.risk == {}
    assert s.stopped is False


def test_roundtrip(tmp_path: Path):
    p = tmp_path / "loop_state.json"
    s = LoopState(symbol="BTCUSDT", freq="120分钟", last_bar_dt="2026-10-02 00:00:00",
                  target=-1.0, pos=-1.0, entry=84_000.0, n_ticks=7, n_orders=3,
                  risk={"halted": True, "halt_reason": "回撤 30%"})
    s.save(p)

    back = LoopState.load(p)
    assert back.symbol == "BTCUSDT"
    assert back.freq == "120分钟"
    assert back.last_bar_dt == "2026-10-02 00:00:00"
    assert back.target == -1.0
    assert back.pos == -1.0
    assert back.entry == 84_000.0
    assert back.n_ticks == 7
    assert back.n_orders == 3
    # 熔断状态必须活着回来 —— 否则重启就能绕过熔断
    assert back.risk["halted"] is True


def test_load_ignores_unknown_keys(tmp_path: Path):
    """老版本写的状态文件多了字段时，不能让新版本崩掉。"""
    p = tmp_path / "loop_state.json"
    p.write_text(json.dumps({"symbol": "BTCUSDT", "未来才有的字段": 123}, ensure_ascii=False))
    s = LoopState.load(p)
    assert s.symbol == "BTCUSDT"
    assert not hasattr(s, "未来才有的字段")


def test_load_accepts_legacy_risk_block(tmp_path: Path):
    """旧 schema 的 `risk` 块（只有 4 个 limit 键）必须能安全加载。

    实测存在这样一个遗留文件（2026-10-02 10:47 一次「启动后没了下文」的运行留下的），
    不删也不能出错 —— `restore()` 对新字段一律 `.get(默认值)`。
    """
    legacy = {"peak_equity": 4500.0, "halted": False, "halt_reason": "",
              "trades_today": 0, "day": None,
              "limits": {"max_drawdown_pct": 20.0, "max_loss_per_trade_pct": 5.0,
                         "max_trades_per_day": 12, "max_notional_pct": 100.0}}
    r = RiskManager(limits=RiskLimits(), initial_equity=4500.0)
    r.restore(legacy)
    assert r.peak_equity == 4500.0
    assert r.halted is False
    assert r.daily_loss == 0.0
    assert r.consecutive_losses == 0


def test_restore_does_not_override_cli_limits():
    """★ 回归：`restore()` **绝不能**用 state 里的 `limits` 覆盖构造参数。

    `dump()` 会把 `limits` 写进 state（供审计），但那是**生效配置的副本**，
    不是配置源。若 `restore()` 反向覆盖，改 plist 的 `--max-drawdown 8` 后重启，
    状态文件里残留的 20 会被重新灌回内存 ⇒ 闸 1 悄悄退回失效状态，
    而日志上一切正常（2026-10-27 改阈值时专门确认过这条）。
    """
    r = RiskManager(limits=RiskLimits(max_drawdown_pct=8.0), initial_equity=4500.0)
    r.restore({"peak_equity": 4556.76, "halted": False,
               "limits": {"max_drawdown_pct": 20.0}})
    assert r.limits.max_drawdown_pct == 8.0, "CLI 参数才是配置源，state 只是副本"
    assert r.peak_equity == 4556.76, "峰值属于**状态**，必须恢复"


def test_gate1_actually_halts_at_eight_percent_under_risk_sizing():
    """★ 闸 1 在 risk 定仓下必须真的能停 —— 这是把 20% 改成 8% 的全部理由。

    配置：权益 4500 / 名义 900（风险 1% ÷ 止损 5%）/ 单笔满额止损 45 USDT。
    - 8% = 360 USDT ≈ **8 笔满额止损** ⇒ 可触发；
    - 20% = 900 USDT，而名义**全损**也恰好是 900（权益的 20%）
      ⇒ 5% 止损下永远到不了 ⇒ 该闸等于不存在（2026-10-27 实测确认）。
    """
    r8 = RiskManager(limits=RiskLimits(max_drawdown_pct=8.0), initial_equity=4500.0)
    assert r8.on_equity(DT, 4500.0).allow is True
    assert r8.on_equity(DT, 4130.0).allow is False, "8.22% 回撤必须熔断"

    r20 = RiskManager(limits=RiskLimits(max_drawdown_pct=20.0), initial_equity=4500.0)
    assert r20.on_equity(DT, 4130.0).allow is True, \
        "旧阈值 20% 下同样的回撤不触发 —— 这就是那道失效的闸"


def test_save_stamps_updated_at(tmp_path: Path):
    p = tmp_path / "loop_state.json"
    s = LoopState(symbol="BTCUSDT")
    s.save(p)
    assert s.updated_at
    assert LoopState.load(p).updated_at == s.updated_at


# --------------------------------------------------------------------------- #
# tick() 顺序：风控不能被 K 线闸挡住
# --------------------------------------------------------------------------- #
def test_stop_loss_fires_even_without_new_bar(tmp_path: Path):
    """★ 核心回归：**没有新 K 线时也必须止损**。

    修复前 `if not new: return self._reconcile(...)` 排在止损检查**之前**
    ⇒ 信号不变的那些 tick 完全没有风控，止损最迟晚一整个 K 线周期。

    构造：`last_bar_dt` == 窗口最后一根的 dt ⇒ `new` 为空；
    同时持仓浮亏 10% > 止损阈值 5%。
    """
    last_dt = DT
    bars = _bars([100.0, 100.0, 100.0, 100.0, 90.0], last_dt)
    b = DryRunBroker(initial_equity=10_000.0)
    b._pos, b._entry, b._last = 1.0, 100.0, 90.0
    lp = _harness(tmp_path, bars, _FakeTrader(), broker=b,
                  last_bar_dt=last_dt.isoformat(sep=" "))

    assert lp.tick() == "stopped_out"
    assert b.position() == 0.0, "止损必须真的平掉"


def test_halt_fires_even_without_new_bar(tmp_path: Path):
    """★ 同上：回撤熔断也不能被 K 线闸挡住。"""
    last_dt = DT
    bars = _bars([100.0] * 5, last_dt)
    risk = RiskManager(limits=RiskLimits(max_drawdown_pct=20.0), initial_equity=10_000.0)
    risk.peak_equity = 20_000.0          # 峰值 2 万、当前 1 万 ⇒ 回撤 50%
    lp = _harness(tmp_path, bars, _FakeTrader(), risk=risk,
                  last_bar_dt=last_dt.isoformat(sep=" "))

    assert lp.tick() == "halted"
    assert risk.halted is True


def test_stop_loss_precedes_continuity_gate(tmp_path: Path):
    """K 线缺口**不得**连带把止损也挡住 —— 数据有问题时更要保护本金。

    这是刻意的顺序决策：风控只需要「当前价 + 持仓」，与窗口是否连续无关。
    代价是会拿「最后一根真实收盘价」平仓；而「缺口期间完全不设防」的风险大得多。
    """
    last_dt = DT
    bars = _bars([100.0, 100.0, 100.0, 100.0, 90.0], last_dt, gaps=[3])
    b = DryRunBroker(initial_equity=10_000.0)
    b._pos, b._entry, b._last = 1.0, 100.0, 90.0
    lp = _harness(tmp_path, bars, _FakeTrader(), broker=b, last_bar_dt="")

    assert lp.tick() == "stopped_out", "缺口时止损仍须触发"
    assert b.position() == 0.0


def test_gap_still_blocks_signal_advance(tmp_path: Path):
    """但缺口仍然阻塞**信号推进** —— 这才是连续性闸的本职。"""
    last_dt = DT
    bars = _bars([100.0] * 5, last_dt, gaps=[3])
    trader = _FakeTrader(pos=1.0)
    lp = _harness(tmp_path, bars, trader, last_bar_dt="")

    assert lp.tick() == "blocked"
    assert lp.state.n_blocked == 1
    assert trader.n_updates == 0, "缺口时绝不能推进状态机"


# --------------------------------------------------------------------------- #
# tick() 顺序：目标仓位必须在状态机推进之后读
# --------------------------------------------------------------------------- #
def test_target_is_read_after_state_machine_advance(tmp_path: Path):
    """★ 核心回归：调仓用的是**本根** K 线的信号，不是上一根。

    修复前 `state.target` 在 `trader.update()` 之前赋值
    ⇒ 读到的是喂这根 K 线**之前**的目标，整整晚一根。

    构造：调仓前空仓；`_FakeTrader` 一旦被喂 K 线就把目标翻成 +1。
    修复前：读到 0 ⇒ `tgt == position()` ⇒ 不调仓。
    修复后：读到 +1 ⇒ 建仓。
    """
    last_dt = DT
    bars = _bars([100.0] * 5, last_dt)
    b = DryRunBroker(initial_equity=10_000.0)
    lp = _harness(tmp_path, bars, _FakeTrader(pos=0.0), broker=b,
                  last_bar_dt=(last_dt - timedelta(seconds=STEP)).isoformat(sep=" "))

    assert lp.tick() == "traded"
    assert b.position() == 1.0, "必须按「喂完这根 K 线之后」的目标建仓"


def test_target_refreshed_even_without_new_bar(tmp_path: Path):
    """无新 K 线的 tick 也要刷新 `state.target` / `last_price`（否则落盘状态停在旧值）。"""
    last_dt = DT
    bars = _bars([100.0] * 5, last_dt)
    lp = _harness(tmp_path, bars, _FakeTrader(pos=0.7),
                  last_bar_dt=last_dt.isoformat(sep=" "))
    lp.state.target = -99.0

    assert lp.tick() == "idle"
    assert lp.state.target == 0.7
    assert lp.state.last_price == 100.0


# --------------------------------------------------------------------------- #
# 平仓记账：喂给风控的盈亏口径
# --------------------------------------------------------------------------- #
def test_loss_close_feeds_daily_loss_and_consecutive():
    """止损平仓**必须**进 `daily_loss` —— 否则闸 5（当日亏损上限）永不触发。

    多头 1 单位、开仓 100、平在 90 ⇒ 毛亏 1,000（= 10% × 10,000 名义），
    加 2.5 手续费（DryRunBroker 往返 5 bp 的一半）⇒ 净 −1,002.5。
    """
    h, b = _harness_for_rebalance(pos=1.0, entry=100.0)
    h._rebalance(DT, 0.0, 90.0)

    assert b.position() == 0.0
    assert abs(h.risk.daily_loss - 1_002.5) < 1e-6, h.risk.daily_loss
    assert h.risk.consecutive_losses == 1


def test_open_from_flat_is_not_a_trade_result():
    """从空仓开新仓**不算**一笔交易的结果。

    它会产生手续费，但若计进 `consecutive_losses`，
    「连亏 3 笔降档」就变成「开 3 次仓降档」—— 降档逻辑直接报废。
    """
    h, b = _harness_for_rebalance(pos=0.0)
    h._rebalance(DT, 1.0, 100.0)

    assert b.position() == 1.0
    assert b.fees_paid > 0, "开仓确实付了手续费"
    assert h.risk.daily_loss == 0.0
    assert h.risk.consecutive_losses == 0


def test_profit_close_resets_consecutive_losses():
    h, _ = _harness_for_rebalance(pos=1.0, entry=100.0)
    h.risk.consecutive_losses = 2
    h._rebalance(DT, 0.0, 110.0)      # 毛赚 1,000

    assert h.risk.consecutive_losses == 0
    assert h.risk.daily_loss == 0.0


def test_flip_is_a_close_and_records_loss():
    """+1 直接翻到 −1：单向持仓下是一笔 2× 名义的反向单，但**平仓部分**必须记账。"""
    h, b = _harness_for_rebalance(pos=1.0, entry=100.0)
    h._rebalance(DT, -1.0, 90.0)

    assert b.position() == -1.0
    # 毛亏 1,000 + 平仓手续费 2.5 + 开仓手续费 2.5
    assert abs(h.risk.daily_loss - 1_005.0) < 1e-6, h.risk.daily_loss
    assert h.risk.consecutive_losses == 1


def test_flat_to_flat_records_nothing():
    """已经空仓再要求空仓：`rebalance` 返回空，不得凭空记一笔。"""
    h, _ = _harness_for_rebalance(pos=0.0)
    assert h._rebalance(DT, 0.0, 100.0) == []
    assert h.risk.daily_loss == 0.0
    assert h.risk.consecutive_losses == 0


def test_three_losses_degrade_risk():
    """连亏 3 笔 ⇒ 降档，`current_risk_pct` 减半（借鉴实盘系统的 model 降档）。"""
    h, _ = _harness_for_rebalance(pos=1.0, entry=100.0)
    assert h.risk.current_risk_pct() == 1.0

    for _ in range(3):
        h.broker._pos, h.broker._entry = 1.0, 100.0
        h._rebalance(DT, 0.0, 99.0)          # 每笔小亏

    assert h.risk.degraded is True
    assert h.risk.current_risk_pct() == 0.5


def _harness_for_rebalance(pos: float = 0.0, entry: float = 0.0,
                           equity: float = 10_000.0, state_dir=None):
    """只借用 `LiveLoop._rebalance` 的记账逻辑，不构造整个对象。

    `state_dir` 是交易流水的落地目录（`_journal` 要写 `trades.jsonl`）；
    不传就给一个临时目录，避免测试之间互相串流水。
    """
    h = LiveLoop.__new__(LiveLoop)
    b = DryRunBroker(initial_equity=equity)
    b._pos, b._entry, b._last = pos, entry, entry or 100.0
    h.broker = b
    # `DryRunBroker` 没有 `notional` 字段，仓位规模就是 `initial_equity`
    h.notional = getattr(b, "notional", b.initial_equity)
    h.state_dir = Path(state_dir) if state_dir else Path(tempfile.mkdtemp(prefix="czsc-journal-"))
    h.err_log = lambda *a, **k: None
    h.risk = RiskManager(limits=RiskLimits(), initial_equity=equity)
    h.log = lambda *a, **k: None
    return h, b


# --------------------------------------------------------------------------- #
# 交易流水 `trades.jsonl`（2026-10-27 新增）
#
# 在此之前只有 `n_orders` 一个计数器 —— **胜率、期望、持仓时长一个都算不出来**，
# 跑多久都攒不出结论。而日志写 `/tmp`，macOS 重启即清空
# （2026-10-27 实测：23 天历史全丢）。
# --------------------------------------------------------------------------- #
def _read_journal(state_dir: Path) -> list[dict]:
    p = state_dir / "trades.jsonl"
    if not p.exists():
        return []
    return [json.loads(ln) for ln in p.read_text(encoding="utf-8").splitlines() if ln.strip()]


def test_journal_records_closed_trade(tmp_path: Path):
    """平一笔写一行，八个字段齐全，且 `pnl` 与风控记账**同源**。"""
    h, _ = _harness_for_rebalance(pos=1.0, entry=100.0, equity=10_000.0,
                                  state_dir=tmp_path)
    h._rebalance(DT, 0.0, 90.0, reason="止损（初始）")

    rows = _read_journal(tmp_path)
    assert len(rows) == 1, f"平一笔应写一行，实得 {len(rows)}"
    r = rows[0]
    assert set(r) == {"ts", "side", "qty", "price", "fee", "pnl", "equity", "reason"}
    assert r["side"] == "LONG", "记的是**被平掉那个仓**的方向，不是平仓单的买卖方向"
    assert r["reason"] == "止损（初始）"
    assert r["price"] == pytest.approx(90.0)
    assert r["pnl"] < 0
    # ★ 与 `risk.on_close()` 同源：亏损全额进了当日亏损。
    # 两边各算一套的话，复盘时「流水合计」与「风控记账」对不上，等于两份账。
    assert h.risk.daily_loss == pytest.approx(-r["pnl"])
    assert h.risk.consecutive_losses == 1


def test_journal_ignores_opening_from_flat(tmp_path: Path):
    """从空仓开新仓**不写流水** —— 那不是一笔交易的结果。"""
    h, _ = _harness_for_rebalance(pos=0.0, entry=0.0, state_dir=tmp_path)
    h._rebalance(DT, 1.0, 100.0)
    assert _read_journal(tmp_path) == []


def test_journal_flip_records_closed_size_not_double(tmp_path: Path):
    """多空翻转时一次下单的量是「平旧 + 开新」的**两倍**，
    流水只能记平掉的那部分，否则仓位与收益率全部虚高一倍。"""
    h, b = _harness_for_rebalance(pos=1.0, entry=100.0, equity=10_000.0,
                                  state_dir=tmp_path)
    h._rebalance(DT, -1.0, 100.0)

    r = _read_journal(tmp_path)[0]
    assert r["side"] == "LONG", "翻转平掉的是多头"
    assert r["qty"] == pytest.approx(100.0), \
        f"应记平掉的 100 个单位（10000 名义 ÷ 100），实得 {r['qty']}"
    assert len(b.fills) == 2, "DryRunBroker 在翻转时拆成平旧 + 开新两笔"


def test_journal_appends_not_overwrites(tmp_path: Path):
    """必须**追加**。覆盖式写入会让「跑得越久、历史越短」。"""
    h, _ = _harness_for_rebalance(pos=1.0, entry=100.0, equity=10_000.0,
                                  state_dir=tmp_path)
    h._rebalance(DT, 0.0, 95.0, reason="信号")
    b2 = h.broker
    b2._pos, b2._entry, b2._last = 1.0, 100.0, 95.0
    h._rebalance(DT, 0.0, 105.0, reason="信号")
    assert len(_read_journal(tmp_path)) == 2


# --------------------------------------------------------------------------- #
# capital 与 notional 必须分开（2026-10-04 修复的回归保护）
# --------------------------------------------------------------------------- #
def test_broker_equity_uses_capital_not_notional():
    """`equity()` 的基准必须是 `capital`（风控权益），**不是** `notional`（单笔仓位）。

    回归背景：`risk` 定仓下 `notional = capital × risk% ÷ 止损%`
    （1% / 5% ⇒ 只有权益的 1/5）。若 `equity()` 拿 `notional` 当基准：
      1. 日亏损上限被同比缩小 5 倍（900×5% = 45 而非 4500×5% = 225），槽位 5 → 1；
      2. `max_notional_pct=100%` 的上限退化成**恰好等于需求名义**（900 vs 900），
         手续费一扣就「名义超限」⇒ **交易一笔即永久停摆**。
    实测（2026-10-04）：`--sizing risk` 首笔放行，此后每笔都被拒。
    """
    from live_runner import BinanceDemoBroker, BinanceFuturesDemoBroker

    for cls in (BinanceDemoBroker, BinanceFuturesDemoBroker):
        b = cls.__new__(cls)
        b.notional, b.capital = 900.0, 4_500.0
        b.realized, b.fees_paid = 0.0, 0.72
        b._pos, b._entry, b._last = 0.0, 0.0, 0.0
        assert abs(b.equity() - 4_499.28) < 1e-9, f"{cls.__name__} 未用 capital 当基准"

        # 浮动盈亏仍须按 notional（仓位规模）缩放，不能被 capital 污染
        b._pos, b._entry, b._last = 1.0, 100.0, 110.0
        b.realized, b.fees_paid = 0.0, 0.0
        assert abs(b.equity() - 4_590.0) < 1e-9, f"{cls.__name__} 浮动盈亏口径错了"


def test_risk_sizing_daily_cap_is_not_shrunk_by_notional():
    """`risk` 定仓下日亏损上限按**权益**算 ⇒ 槽位 = floor(cap ÷ 单笔风险) = 5。

    这条把 `risk.py` 的定仓口径与 `live_loop` 的风控基准**钉在一起** ——
    两者一旦脱钩就会出现「文档说 5 槽、实际只有 1 槽」的静默偏差。
    """
    from risk import risk_first_notional

    capital = 4_500.0
    s = risk_first_notional(capital, 1.0, 5.0 / 100)
    assert abs(s.notional - 900.0) < 1e-9
    assert s.leverage == 18                  # 止损 5% × 18× = 90% ≤ 90% ⇒ 止损先于强平
    assert abs(s.risk_usd - 45.0) < 1e-9

    cap = capital * 5.0 / 100                # 日上限按**权益** = 225
    per = s.notional * 5.0 / 100             # 单笔到止损 = 45
    assert abs(cap / per - 5.0) < 1e-9


# --------------------------------------------------------------------------- #
# 停机标志必须是 Event（2026-10-05 修复的回归保护）
# --------------------------------------------------------------------------- #
def test_stop_is_event_not_bool():
    """`_STOP` 必须是 `threading.Event`，不能是 bool。

    主循环用 `_STOP.wait(poll)` 代替 `time.sleep(poll)` —— 否则信号只置一个标志，
    而 `sleep` 完全不受影响，进程要睡满整个轮询周期（60s）才退出。

    回归背景：`launchctl bootout` 只给 SIGTERM→SIGKILL **20 秒**宽限。
    旧写法下进程最多拖 60 秒 ⇒ **每次 bootout 都被 SIGKILL 收尾**（退出码 137），
    期间 launchd 仍在拆除该服务 ⇒ 紧接着的 `bootstrap` 报
    `Bootstrap failed: 5: Input/output error`（看着像 plist 坏了，其实是竞态）。
    """
    import threading

    import live_loop

    assert isinstance(live_loop._STOP, threading.Event)


def test_stop_event_wakes_immediately_on_signal():
    """`_STOP.wait()` 必须被信号**立刻**唤醒（毫秒级），而不是等满超时。"""
    import os
    import signal
    import threading
    import time

    import live_loop

    live_loop._STOP.clear()
    signal.signal(signal.SIGUSR1, live_loop._on_signal)   # 用 SIGUSR1，不干扰 pytest
    try:
        t0 = time.time()
        threading.Timer(0.3, lambda: os.kill(os.getpid(), signal.SIGUSR1)).start()
        live_loop._STOP.wait(30)
        dt = time.time() - t0
        assert dt < 3.0, f"信号没能立刻唤醒 wait，耗时 {dt:.2f}s"
        assert live_loop._STOP.is_set()
    finally:
        live_loop._STOP.clear()

# --------------------------------------------------------------------------- #
# 调仓判定 / 重入冷却 / 平仓前同步（2026-10-05 修复的回归保护）
# --------------------------------------------------------------------------- #
def test_no_trade_new_bar_still_persists_state(tmp_path: Path):
    """★ 回归保护：**无需调仓**的新 K 线 tick 也必须落盘。

    `run()` 只在 `action != "idle"` 时保存，而「仓位已在目标上」会返回 `"idle"`
    ⇒ 若不在 `tick()` 里显式保存，`trader.update()` 推进过的状态机与
    `last_bar_dt` 就会丢 ⇒ 重启后按旧 `last_bar` **重放**这些 K 线。
    """
    last_dt = DT
    bars = _bars([100.0] * 5, last_dt)
    b = DryRunBroker(initial_equity=10_000.0)
    b._pos, b._entry, b._last = 1.0, 100.0, 100.0          # 已在目标上
    old = (last_dt - timedelta(seconds=STEP)).isoformat(sep=" ")
    lp = _harness(tmp_path, bars, _FakeTrader(pos=1.0), broker=b, last_bar_dt=old)

    assert lp.tick() == "idle"
    assert lp.state.last_bar_dt == last_dt.isoformat(sep=" "), "内存里应已前移"
    saved = LoopState.load(tmp_path / "loop_state.json")
    assert saved.last_bar_dt == last_dt.isoformat(sep=" "), \
        "必须落盘，否则重启会重放这根 K 线"


def test_flip_still_trades(tmp_path: Path):
    """反向保护：判定收紧后，真正的换仓/翻仓**必须**照常放行 ——
    否则「不误判」会退化成「永不调仓」。"""
    last_dt = DT
    bars = _bars([100.0] * 5, last_dt)
    b = DryRunBroker(initial_equity=10_000.0)
    b._pos, b._entry, b._last = 1.0, 100.0, 100.0

    class _FlipTrader(_FakeTrader):
        """喂一根 K 线后把目标推成 **−1**（翻仓）。"""

        def update(self, bar) -> None:
            self.n_updates += 1
            self._pos = -1.0
            self.pos_changed = True

    lp = _harness(tmp_path, bars, _FlipTrader(), broker=b,
                  last_bar_dt=(last_dt - timedelta(seconds=STEP)).isoformat(sep=" "))

    assert lp.tick() == "traded", "翻仓必须放行"
    assert b.position() == -1.0


def test_cooldown_blocks_reentry(tmp_path: Path):
    """★ 重入冷却：止损离场后信号往往没变（缠论要等新 K 线才可能转向）
    ⇒ 下一根立刻按同一信号重入 ⇒ 被同一个噪音再打一次。冷却期挡的就是这个窗口。"""
    last_dt = DT
    bars = _bars([100.0] * 5, last_dt)
    risk = RiskManager(limits=RiskLimits(reentry_cooldown_min=30.0),
                       initial_equity=10_000.0)
    risk.cooldown_until = datetime(2099, 1, 1)              # 一直处于冷却中
    b = DryRunBroker(initial_equity=10_000.0)
    lp = _harness(tmp_path, bars, _FakeTrader(pos=1.0), broker=b, risk=risk,
                  last_bar_dt=(last_dt - timedelta(seconds=STEP)).isoformat(sep=" "))

    assert lp.tick() == "cooldown", "冷却期内不得开新仓"
    assert b.position() == 0.0, "不该建仓"


def test_cooldown_never_blocks_close():
    """冷却**绝不能**拦住平仓 —— 否则「想跑跑不掉」。

    实现上冷却只挂在 `tgt != 0` 的开/加仓分支里，平仓走 `_flatten` 不受约束。
    """
    risk = RiskManager(limits=RiskLimits(reentry_cooldown_min=30.0),
                       initial_equity=10_000.0)
    risk.cooldown_until = datetime(2099, 1, 1)
    assert risk.in_cooldown(datetime(2026, 10, 5, 12, 0)).allow is False
    assert risk.in_cooldown(datetime(2100, 1, 1)).allow is True
    # 冷却到期后自动放行，不需要人工干预
    assert risk.in_cooldown(datetime(2099, 1, 2)).allow is True


def test_flatten_syncs_before_closing_to_avoid_reverse_position(tmp_path: Path):
    """★ 平仓前**必须**先同步交易所真实持仓。

    否则：交易所侧兜底止损已经先成交 ⇒ 本地还以为有仓 ⇒ 再发一张「平仓」单
    ⇒ 在已经空仓的账户上**开出反向新仓**（以为在平仓，实际在开仓）。
    """
    class _AlreadyFlatBroker(DryRunBroker):
        """`dry=False`（走同步路径），但交易所其实已经空仓。"""

        dry = False
        synced = 0

        def sync_from_exchange(self, price):
            self.synced += 1
            self._pos, self._entry = 0.0, 0.0
            return 0.0

    last_dt = DT
    bars = _bars([100.0] * 5, last_dt)
    b = _AlreadyFlatBroker(initial_equity=10_000.0)
    b._pos, b._entry, b._last = 1.0, 100.0, 100.0
    lp = _harness(tmp_path, bars, _FakeTrader(pos=1.0), broker=b,
                  last_bar_dt=(last_dt - timedelta(seconds=STEP)).isoformat(sep=" "))

    lp._flatten(datetime(2026, 10, 5, 12, 0), 100.0, "测试")
    assert b.synced == 1, "必须先同步交易所持仓"
    assert b.position() == 0.0
    assert b.fills == [], "已空仓就绝不能发单 —— 发了就是反向开仓"


# --------------------------------------------------------------------------- #
# 交易所侧兜底保护单（`_sync_protection`）
#
# 这层的失效模式全是**静默**的：
#   - 每轮无脑撤挂 ⇒ 4300 次签名调用/天，且交易所侧留下频繁撤挂痕迹；
#   - 本地以为挂着、其实被交易所清掉 ⇒ 持仓裸奔而日志一片祥和；
#   - 挂单失败被吞掉 ⇒ 同样裸奔。
# 三个都要有回归。
# --------------------------------------------------------------------------- #
class _RecordingBroker(DryRunBroker):
    """记录每次 `sync_protective_orders` 的入参；可选地返回失败串。"""

    dry = False
    calls: list

    def __init__(self, pos: float, entry: float, fail: bool = False):
        super().__init__(initial_equity=10_000.0)
        self._pos, self._entry, self._last = pos, entry, entry
        self.calls = []
        self.fail = fail

    def sync_protective_orders(self, stop_price, take_price, pos):
        self.calls.append((round(stop_price, 2), round(take_price, 2), pos))
        return "❌ 挂设失败：模拟" if self.fail else f"已挂 {stop_price:,.2f}"


def _protect_harness(tmp_path: Path, pos: float = 1.0, entry: float = 100_000.0,
                     max_loss: float = 5.0, mult: float = 1.5,
                     fail: bool = False) -> tuple[LiveLoop, _RecordingBroker]:
    b = _RecordingBroker(pos, entry, fail=fail)
    lp = _harness(tmp_path, [], _FakeTrader(pos=1.0), broker=b)
    lp.fut = True                       # 打开合约路径
    lp.backstop_mult = mult
    lp.args = SimpleNamespace(sizing="fixed", equity=10_000.0, max_loss=max_loss)
    return lp, b


def test_backstop_price_is_wider_than_strategy_stop(tmp_path: Path):
    """兜底止损**故意比策略止损宽**：正常时进程内止损先触发，
    兜底单只是「进程死了」时的保险。若比策略窄，就会抢在策略前面平仓。

    宽多少 = `(backstop_mult - 1) × max_loss` = `(1.5-1) × 5%` = **2.5%**，
    在**策略止损价**（95,000）之外再放宽 —— 不是直接按入场价算 7.5%。
    两者结果接近（92,625 vs 92,500），但基准不同：新口径才能跟随移动止损。
    """
    lp, b = _protect_harness(tmp_path, pos=1.0, entry=100_000.0,
                             max_loss=5.0, mult=1.5)
    lp._sync_protection(100_000.0, force=True)
    stop, take, pos = b.calls[-1]
    assert stop == pytest.approx(95_000.0 * (1 - 0.025))
    assert stop < 95_000.0, "兜底必须比策略止损 95000 更宽（更低）"
    assert take == 0.0
    assert pos == 1.0


def test_backstop_short_side_is_above(tmp_path: Path):
    lp, b = _protect_harness(tmp_path, pos=-1.0, entry=100_000.0)
    lp._sync_protection(100_000.0, force=True)
    stop, _, pos = b.calls[-1]
    assert stop == pytest.approx(105_000.0 * (1 + 0.025))
    assert pos == -1.0


def test_backstop_follows_moving_stop(tmp_path: Path):
    """★ 兜底必须**跟随策略止损**，不能写死在入场价上。

    这是 2026-10-08 开移动止损时暴露的配套缺陷：此前 `plan` 只被用来取
    `take_price`，止损价完全忽略 ⇒ 开了移动止损后进程一停，兜底就退回
    「入场价 ±7.5%」的固定位置 —— **等于关机后移动止损白开**。
    """
    lp, b = _protect_harness(tmp_path, pos=1.0, entry=100_000.0,
                             max_loss=5.0, mult=1.5)
    # 移动止损已把策略止损从 95,000 上移到 103,000
    plan = StopPlan(stop_price=103_000.0, take_price=0.0,
                    kind="移动", best_price=110_000.0)
    lp._sync_protection(105_000.0, plan, force=True)
    stop, _, _ = b.calls[-1]
    assert stop == pytest.approx(103_000.0 * (1 - 0.025))
    assert stop > 92_625.0, "兜底要跟着移动止损一起上移，而不是停在入场价口径"


def test_backstop_follows_moving_stop_on_short_side(tmp_path: Path):
    """空头的移动止损在**上方**，兜底要跟着往上推（更宽 = 更高）。"""
    lp, b = _protect_harness(tmp_path, pos=-1.0, entry=100_000.0,
                             max_loss=5.0, mult=1.5)
    plan = StopPlan(stop_price=97_000.0, take_price=0.0,
                    kind="移动", best_price=92_000.0)
    lp._sync_protection(93_000.0, plan, force=True)
    stop, _, _ = b.calls[-1]
    assert stop == pytest.approx(97_000.0 * 1.025)
    assert stop < 107_625.0, "比「不跟随」时的 107,625 更紧，因为移动止损已上移"


def test_backstop_falls_back_to_entry_when_no_plan(tmp_path: Path):
    """调仓路径（`force=True` 不传 plan）必须回退到「入场价 ± max_loss%」，
    不能因为拿不到 plan 就把兜底价算成 0（那等于**撤掉保护**）。"""
    lp, b = _protect_harness(tmp_path, pos=1.0, entry=100_000.0)
    lp._sync_protection(100_000.0, None, force=True)
    assert b.calls[-1][0] == pytest.approx(95_000.0 * 0.975)


def test_backstop_fingerprint_ignores_subtick_noise(tmp_path: Path):
    """★ tick 以下的尾数抖动**不得**触发重挂。

    交易所只认 tick 对齐的价；未取整的尾数变化（92,625.03 → 92,625.04）
    会让指纹变化而重挂，但挂上去的还是同一张单 ⇒ 纯属浪费配额
    （60s 轮询下这是每天几千次的差别）。
    """
    lp, b = _protect_harness(tmp_path, pos=1.0, entry=100_000.0)
    lp.broker.f = {"tickSize": 0.1}
    lp._sync_protection(100_000.0)
    n = len(b.calls)
    lp.broker._entry = 100_000.04          # 亚 tick 抖动
    lp._sync_protection(100_000.04)
    assert len(b.calls) == n, "亚 tick 抖动不该重挂"


def test_backstop_fingerprint_reposts_on_real_tick_move(tmp_path: Path):
    """但真跨过 tick 就必须重挂 —— 否则「不重挂」会被过度应用成「永不更新」。"""
    lp, b = _protect_harness(tmp_path, pos=1.0, entry=100_000.0)
    lp.broker.f = {"tickSize": 0.1}
    lp._sync_protection(100_000.0)
    n = len(b.calls)
    lp.broker._entry = 100_500.0           # 兜底价真的移动了
    lp._sync_protection(100_500.0)
    assert len(b.calls) == n + 1


def test_backstop_cancels_when_flat(tmp_path: Path):
    """空仓 ⇒ 必须传 0 让 broker 撤单，否则残留单会在下次触发时撞 -4045。"""
    lp, b = _protect_harness(tmp_path, pos=0.0, entry=0.0)
    lp._sync_protection(100_000.0, force=True)
    assert b.calls[-1] == (0.0, 0.0, 0.0)


def test_backstop_skips_network_when_not_futures(tmp_path: Path):
    """现货/本地路径必须**一次请求都不发**。"""
    lp, b = _protect_harness(tmp_path)
    lp.fut = False
    assert lp._sync_protection(100_000.0, force=True) == ""
    assert b.calls == []


def test_backstop_throttles_unchanged_fingerprint(tmp_path: Path):
    """★ 指纹未变 ⇒ **不得重复发请求**。

    否则 60s 轮询 ⇒ 2~3 次签名调用/分钟 ≈ 4300 次/天，既费配额
    又在交易所侧留下频繁撤挂的痕迹。
    """
    lp, b = _protect_harness(tmp_path)
    lp._sync_protection(100_000.0)
    assert len(b.calls) == 1
    for _ in range(5):
        lp._sync_protection(100_000.0)          # 同价、同仓 ⇒ 指纹不变
    assert len(b.calls) == 1, "指纹未变就绝不能重挂"


def test_backstop_reposts_when_price_changes(tmp_path: Path):
    """开仓价变了 ⇒ 兜底价变 ⇒ 指纹变 ⇒ 必须重挂。"""
    lp, b = _protect_harness(tmp_path)
    lp._sync_protection(100_000.0)
    lp.broker._entry = 90_000.0
    lp._sync_protection(90_000.0)
    assert len(b.calls) == 2
    assert b.calls[1][0] == pytest.approx(90_000.0 * 0.95 * 0.975)


def test_backstop_force_always_reposts(tmp_path: Path):
    """`force=True`（调仓/平仓后）必须无视指纹立即重挂。"""
    lp, b = _protect_harness(tmp_path)
    lp._sync_protection(100_000.0)
    lp._sync_protection(100_000.0, force=True)
    assert len(b.calls) == 2


def test_backstop_self_heals_every_n_ticks(tmp_path: Path):
    """★ 每 `PROTECT_EVERY` 轮强制重挂一次 —— 防「本地以为挂着、其实没了」。

    `_protect_tick` 从 0 起、首次调用后为 1 ⇒ 自愈发生在第 30、60… **次调用**，
    所以跑 2×PROTECT_EVERY 轮应产生 1（首挂）+ 2（tick 30、60）= 3 次请求。
    """
    lp, b = _protect_harness(tmp_path)
    for _ in range(PROTECT_EVERY * 2):
        lp._sync_protection(100_000.0)
    assert len(b.calls) == 3, f"首挂 + 每 {PROTECT_EVERY} 轮自愈一次"


def test_backstop_does_not_self_heal_before_the_interval(tmp_path: Path):
    """间隔未到 ⇒ 只有首挂那一次请求（自愈不能退化成每轮撤挂）。"""
    lp, b = _protect_harness(tmp_path)
    for _ in range(PROTECT_EVERY - 1):
        lp._sync_protection(100_000.0)
    assert len(b.calls) == 1


def test_backstop_failure_goes_to_err_log(tmp_path: Path):
    """★ 挂不上兜底单 = 持仓裸奔 ⇒ 必须走 `err_log` 告警，不能被吞掉。"""
    lp, b = _protect_harness(tmp_path, fail=True)
    logged, erred = [], []
    lp.log = lambda m, *a, **k: logged.append(m)
    lp.err_log = lambda key, m, *a, **k: erred.append((key, m))

    msg = lp._sync_protection(100_000.0, force=True)
    assert msg.startswith("❌")
    assert erred and erred[0][0] == "protect_fail"
    assert not logged, "失败不能走普通日志"


def test_backstop_success_goes_to_normal_log(tmp_path: Path):
    lp, b = _protect_harness(tmp_path)
    logged, erred = [], []
    lp.log = lambda m, *a, **k: logged.append(m)
    lp.err_log = lambda key, m, *a, **k: erred.append((key, m))

    lp._sync_protection(100_000.0, force=True)
    assert logged and "兜底保护单" in logged[0]
    assert not erred


# --------------------------------------------------------------------------- #
# 冷启动：交易所不可达（VPN 未开）必须给可读消息，而不是裸 traceback
# --------------------------------------------------------------------------- #
def test_main_reports_exchange_unreachable_without_traceback(monkeypatch, capsys):
    """★ 冷启动 VPN 未开 ⇒ `LiveLoop.__init__` 的 `_make_broker()` 抛网络异常。

    这条路径以前落在 `try` 之外，会打一整页 traceback。必须收成：
    一句可读消息 + **非 0 退出码**（launchd 靠非 0 退出触发 `ThrottleInterval 600`
    重试；返回 0 会被 `KeepAlive{SuccessfulExit:false}` 判定为「正常结束」而**不再拉起**）。
    """
    def boom(_args):
        raise BinanceFuturesError("GET /fapi/v1/exchangeInfo → 网络错误: timed out")

    monkeypatch.setattr(live_loop, "LiveLoop", boom)
    monkeypatch.setattr(sys, "argv", ["live_loop.py"])

    with pytest.raises(SystemExit) as ei:
        live_loop.main()

    assert ei.value.code == 1, "退出码非 0 才会被 launchd 重试"
    out = capsys.readouterr().out
    assert "连接交易所失败" in out
    assert "网络错误" in out, "原始错误信息必须保留，否则排查还得去翻 .err"
    assert "重试" in out, "要说明「会自动重试」，否则会误以为需要人工干预"
    assert "Traceback" not in out


def test_main_keeps_plain_runtime_error_path(monkeypatch, capsys):
    """非交易所的 `RuntimeError`（如 K 线不连续）**不能**套用「连接失败 + 重试」的话术 ——
    那不是网络问题，重试也不会好。"""
    def boom(_args):
        raise RuntimeError("历史 K 线不连续，无法预热：缺 3 根")

    monkeypatch.setattr(live_loop, "LiveLoop", boom)
    monkeypatch.setattr(sys, "argv", ["live_loop.py"])

    with pytest.raises(SystemExit) as ei:
        live_loop.main()

    assert ei.value.code == 1
    out = capsys.readouterr().out
    assert "K 线不连续" in out
    assert "连接交易所失败" not in out
    assert "重试" not in out


# --------------------------------------------------------------------------- #
# 累计盈亏持久化（2026-11-06 实测事故的回归保护）
# --------------------------------------------------------------------------- #
def test_loop_state_roundtrip_realized(tmp_path: Path):
    """★ 回归：累计已实现盈亏 / 手续费必须能落盘并读回。

    事故：这两个字段此前完全不落盘，重启后 `broker.equity()` 退回 `capital`，
    10/03–10/27 约 49 USDT 的已实现收益在账本上凭空消失（交易所流水可证）。
    """
    p = tmp_path / "loop_state.json"
    LoopState(symbol="BTCUSDT", realized=100.5283, fees_paid=20.8821).save(p)

    back = LoopState.load(p)
    assert back.realized == pytest.approx(100.5283)
    assert back.fees_paid == pytest.approx(20.8821)


def test_save_snapshot_persists_broker_realized(tmp_path: Path):
    """`_save_snapshot()` 要把 broker 的累计盈亏写进 state，不能只存 pos/entry。"""
    lp = _harness(tmp_path, _bars([100.0, 100.0], DT), _FakeTrader())
    lp.broker.realized = 42.5
    lp.broker.fees_paid = 3.25

    lp._save_snapshot()

    saved = LoopState.load(tmp_path / "loop_state.json")
    assert saved.realized == pytest.approx(42.5)
    assert saved.fees_paid == pytest.approx(3.25)


def test_resume_restores_broker_realized(tmp_path: Path, monkeypatch):
    """★ 热启动必须把累计盈亏接回 broker —— 否则每次重启都抹掉历史收益。"""
    lp = _harness(tmp_path, _bars([100.0, 100.0], DT), _FakeTrader())
    lp.args.resume = True
    (tmp_path / "trader_state.bin").write_bytes(b"snapshot")
    lp.state.realized = 77.0
    lp.state.fees_paid = 5.0

    monkeypatch.setattr(live_loop.CzscTrader, "restore_state", lambda _b: _FakeTrader())
    monkeypatch.setattr(lp, "_align_local_to_exchange", lambda: None)

    lp.start()

    assert lp.broker.realized == pytest.approx(77.0)
    assert lp.broker.fees_paid == pytest.approx(5.0)


# --------------------------------------------------------------------------- #
# 状态目录权限加固（2026-11-07 安全扫描 DF20261107000019-000 的回归保护）
# --------------------------------------------------------------------------- #
def test_harden_state_dir_tightens_permissions(tmp_path: Path):
    """状态目录必须被收紧到 0700，否则同机其他用户可改写 loop_state.json 解除熔断。"""
    d = tmp_path / "state"
    d.mkdir()
    d.chmod(0o755)

    live_loop._harden_state_dir(d, strict=True, log=lambda *a: None)

    assert d.stat().st_mode & 0o777 == 0o700


def test_harden_state_dir_strict_refuses_when_chmod_fails(tmp_path: Path, monkeypatch):
    """★ 回归：chmod 静默失败时，实盘模式必须拒绝启动。

    只打一行日志就继续，目录会停在 0755，运维会误判「已加固」——
    这个假象比不加固更危险，因为没人会再去查。
    """
    d = tmp_path / "state"
    d.mkdir()
    d.chmod(0o755)

    def _fail(self, mode):
        raise OSError(1, "Operation not permitted")

    monkeypatch.setattr(Path, "chmod", _fail)

    with pytest.raises(RuntimeError, match="实盘模式拒绝启动"):
        live_loop._harden_state_dir(d, strict=True, log=lambda *a: None)


def test_harden_state_dir_dry_mode_only_warns(tmp_path: Path, monkeypatch):
    """dry 模式不因权限收紧失败而停摆，但必须留下可检索的告警。"""
    d = tmp_path / "state"
    d.mkdir()
    d.chmod(0o755)

    def _fail(self, mode):
        raise OSError(1, "Operation not permitted")

    monkeypatch.setattr(Path, "chmod", _fail)
    msgs: list[str] = []

    live_loop._harden_state_dir(d, strict=False, log=msgs.append)

    assert any("0o755" in m for m in msgs)
    assert any("loop_state.json" in m for m in msgs)


def test_harden_state_dir_rejects_foreign_owner(tmp_path: Path, monkeypatch):
    """★ 回归：目录属主不是本人时必须拒绝。

    只校验 mode 位不够 —— `--state` 指向他人预建的 0700 目录时，chmod 因 EPERM
    失败、stat 却读到 0700，校验会「通过」，而 loop_state.json 由他人掌控。
    （安全扫描 DF20261107123416-000）
    """
    d = tmp_path / "state"
    d.mkdir()
    d.chmod(0o700)
    monkeypatch.setattr(live_loop.os, "getuid", lambda: 99999)

    with pytest.raises(RuntimeError, match="属主"):
        live_loop._harden_state_dir(d, strict=True, log=lambda *a: None)


def test_harden_state_dir_rejects_non_directory(tmp_path: Path):
    """`--state` 指向普通文件时，mode 再严也不是目录。"""
    f = tmp_path / "not_a_dir"
    f.write_text("x")

    with pytest.raises(RuntimeError, match="不是目录"):
        live_loop._harden_state_dir(f, strict=True, log=lambda *a: None)


def test_harden_state_dir_stat_failure_is_fail_closed(tmp_path: Path, monkeypatch):
    """stat 抛 OSError 时不能变成未捕获异常（traceback），必须走同一条拒绝路径。"""
    d = tmp_path / "state"
    d.mkdir()

    def _fail(self, *a, **kw):
        raise OSError(2, "No such file or directory")

    monkeypatch.setattr(Path, "stat", _fail)

    with pytest.raises(RuntimeError, match="stat 失败"):
        live_loop._harden_state_dir(d, strict=True, log=lambda *a: None)

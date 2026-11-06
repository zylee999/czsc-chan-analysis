"""执行层（`live_runner.py` 的 Broker）单元测试

这一层**不连交易所也能测**：注入一个假 client 即可。重点保护两类真 bug：

1. **字符串真值陷阱** —— 交易所返回的字段是**字符串**，`"0.0000"` 是**真值**，
   所以 `float(r.get("x") or default)` 的 `or` **永远不会兜底**。
   2026-10-05 实测：真实成交 0.0103 BTC 被记成 `qty=0`、`fee=0`、
   开仓价退回 K 线收盘价，日志打成「买入 0」，且 `fees_paid` 漏计。
2. **Demo 先返回 `status=NEW`** —— 只读下单回执会拿到全 0 的成交明细
   ⇒ 必须轮询到终态。修复前 `_send` 不轮询，于是被 1 的陷阱放大成「成交 0」。

运行：
    /usr/local/bin/python3 -m pytest tests/test_live_runner.py -v
"""

from __future__ import annotations

import json
import sys
from datetime import datetime
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))

from binance_demo import BinanceDemoClient, BinanceDemoError  # noqa: E402
from binance_futures_demo import BinanceFuturesDemoClient, BinanceFuturesError  # noqa: E402
from live_runner import BinanceFuturesDemoBroker, _num  # noqa: E402

DT = datetime(2026, 10, 5, 11, 17)


# --------------------------------------------------------------------------- #
# 假 client：复刻 Demo 的「先 NEW 后 FILLED」
# --------------------------------------------------------------------------- #
class _FakeClient:
    """复刻 2026-10-05 那笔真实订单的返回（BTCUSDT 0.0103 @ 86391.7）。"""

    def __init__(self, terminal: dict | None = None, order_resp: dict | None = None):
        self.calls: list[tuple] = []
        self._order_resp = order_resp if order_resp is not None else {
            "status": "NEW", "executedQty": "0.0000",
            "avgPrice": "0.00000000", "cumQuote": "0",
        }
        self._terminal = terminal if terminal is not None else {
            "status": "FILLED", "executedQty": "0.0103",
            "avgPrice": "86391.700000", "cumQuote": "889.834510",
        }

    def order(self, symbol, side, qty, client_order_id=None, **kw):
        self.calls.append(("order", symbol, side, qty, client_order_id))
        return dict(self._order_resp)

    def wait_filled(self, symbol, client_order_id, tries=10, gap=0.5):
        self.calls.append(("wait_filled", symbol, client_order_id))
        return dict(self._terminal)


def _broker(client) -> BinanceFuturesDemoBroker:
    """绕过 `__init__`（它要连交易所取过滤规则）装配一个真发单的 broker。"""
    b = BinanceFuturesDemoBroker.__new__(BinanceFuturesDemoBroker)
    b.symbol, b.dry = "BTCUSDT", False
    b.client = client
    b.notional, b.capital = 900.0, 4_500.0
    b.fee_rate = 0.0004              # taker 4 bp
    b.fees_paid, b.realized = 0.0, 0.0
    b._pos, b._entry, b._last = 0.0, 0.0, 0.0
    b.fills, b.n_skipped, b._seq = [], 0, 0
    b._want_qty, b._want_sign = 0.0, 0.0
    b._algo_ids = []
    b.log = lambda *a, **k: None
    # 真实交易所的 BTCUSDT 过滤规则（2026-10-05 实测）
    b.f = {"tickSize": 0.1, "stepSize": 0.0001, "minNotional": 50.0}
    return b


# --------------------------------------------------------------------------- #
# 1. 字符串真值陷阱
# --------------------------------------------------------------------------- #
def test_num_handles_exchange_string_zero():
    """交易所返回字符串，`"0.0000"` 是**真值** ⇒ 不能用 `x or default`。"""
    assert _num("0.0000") == 0.0
    assert _num("0.0103") == pytest.approx(0.0103)
    assert _num("889.834510") == pytest.approx(889.834510)
    assert _num(None) == 0.0
    assert _num("") == 0.0
    assert _num("abc", default=7.0) == 7.0
    assert _num(3.5) == pytest.approx(3.5)

    # 修复后的正确写法：先转 float 再 `or` 兜底
    assert (_num("0.0000") or 0.0103) == pytest.approx(0.0103)
    # 反例：错误写法在 "0.0000" 上永远不兜底
    assert float("0.0000" or 0.0103) == 0.0


# --------------------------------------------------------------------------- #
# 2. `_send` 必须轮询到终态，并记真实成交
# --------------------------------------------------------------------------- #
def test_futures_send_polls_and_records_real_fill():
    """Demo 先回 NEW/executedQty=0 ⇒ 必须轮询终态，否则成交被记成 0。

    这是 2026-10-05 实盘首笔的真实数据：0.0103 BTC @ 86,391.70，
    cumQuote 889.834510 ⇒ 手续费 889.834510 × 4bp = 0.3559338。
    """
    c = _FakeClient()
    b = _broker(c)

    fills = b._send(DT, "BUY", 0.0103, 86_580.0)

    assert [x[0] for x in c.calls] == ["order", "wait_filled"], "没有轮询终态"
    assert len(fills) == 1
    f = fills[0]
    assert f.qty == pytest.approx(0.0103)          # 修复前是 0
    assert f.price == pytest.approx(86_391.7)      # 真实成交价，不是参考价 86,580
    assert f.fee == pytest.approx(889.834510 * 0.0004)   # 修复前是 0
    assert b.fees_paid == pytest.approx(889.834510 * 0.0004)
    assert f.side == "买入"


def test_futures_send_skips_poll_when_already_filled():
    """下单即 FILLED 时不应多打一次轮询请求。"""
    c = _FakeClient(order_resp={
        "status": "FILLED", "executedQty": "0.0103",
        "avgPrice": "86391.700000", "cumQuote": "889.834510",
    })
    b = _broker(c)
    b._send(DT, "SELL", 0.0103, 86_580.0)
    assert [x[0] for x in c.calls] == ["order"]


def test_futures_send_ignores_rejected_order():
    """被拒/撤单**不能**当成成交，否则会凭空多出一个仓位、并漏记风险。"""
    for status in ("REJECTED", "CANCELED", "EXPIRED"):
        c = _FakeClient(order_resp={
            "status": status, "executedQty": "0.0000",
            "avgPrice": "0.00000000", "cumQuote": "0",
        }, terminal={
            "status": status, "executedQty": "0.0000",
            "avgPrice": "0.00000000", "cumQuote": "0",
        })
        b = _broker(c)
        assert b._send(DT, "BUY", 0.0103, 86_580.0) == [], status
        assert b.fees_paid == 0.0, status


def test_futures_send_falls_back_to_requested_qty_if_poll_stalls():
    """轮询始终没到终态时，按**请求量**记账（市价单要么全成要么全不成）。"""
    c = _FakeClient(terminal={
        "status": "NEW", "executedQty": "0.0000",
        "avgPrice": "0.00000000", "cumQuote": "0",
    })
    b = _broker(c)
    fills = b._send(DT, "BUY", 0.0103, 86_580.0)
    assert len(fills) == 1
    assert fills[0].qty == pytest.approx(0.0103)
    assert fills[0].price == pytest.approx(86_580.0)   # 退回参考价


def test_futures_send_ignores_nonpositive_qty():
    b = _broker(_FakeClient())
    assert b._send(DT, "BUY", 0.0, 86_580.0) == []
    assert b.client.calls == []


# --------------------------------------------------------------------------- #
# 调仓判定：必须在「数量空间」比较，不能用归一化浮点仓位
# --------------------------------------------------------------------------- #
def test_needs_rebalance_uses_quantity_not_normalized_pos():
    """★ 核心回归：判定必须落在**数量空间**。

    实测满仓 0.0103 BTC 归一化后是 **0.9909**（`stepSize` **截断**所致，
    不是四舍五入），而目标恒为 1.0 ⇒ `tgt != position()` **恒为真**
    ⇒ 每个新 K 线 tick 都白跑一遍风控闸、并跳过 `_reconcile()` 的漂移检查。
    数量空间比较：目标量 0.0103 == 持仓 0.0103 ⇒ 无需调仓。
    """
    b = _broker(_FakeClient())
    price = 86_580.0
    b._pos, b._entry = 0.9909, price              # 归一化后的真实观测量
    b._want_qty, b._want_sign = 0.0103, 1.0       # 目标量已锁定
    assert b.position() == 0.9909
    assert b.needs_rebalance(1.0, price) is False, "同一仓位不该再下单"


def test_needs_rebalance_still_fires_on_real_change():
    """反向保护：数量真的不同时必须下单，别退化成「永不调仓」。"""
    b = _broker(_FakeClient())
    price = 86_580.0
    b._pos, b._entry = 0.0, 0.0
    assert b.needs_rebalance(1.0, price) is True          # 从空仓建仓
    b._pos, b._entry = 0.9909, price
    assert b.needs_rebalance(-1.0, price) is True         # 翻仓
    assert b.needs_rebalance(0.0, price) is True          # 平仓


def test_desired_amt_locks_quantity_while_target_unchanged():
    """★ 目标量**只在方向变化时**重算 —— 否则价格一漂就「补仓到恒定名义」。

    实测：不锁定时跌破开仓价约 **5.6%** 就会真的发单（delta 名义超过
    `minNotional`），而单笔止损在 **5%** 触发 —— 两者只差 0.6 个百分点，
    原实现纯属侥幸没撞上。锁定后 delta 恒为 0。
    """
    b = _broker(_FakeClient())
    p0 = 86_580.0
    q0 = b._desired_amt(1.0, p0)
    assert q0 == 0.0103, f"86580 价位下 900 名义应为 0.0103，实得 {q0}"
    # 价格跌 10%：方向没变 ⇒ 目标量必须**原样不动**
    assert b._desired_amt(1.0, p0 * 0.9) == q0, "方向不变就不该改规模"
    # 连跌破 5.6% 也不该产生下单量
    b._pos, b._entry = q0 * p0 / 900, p0
    assert b._net_amt(1.0, p0 * 0.9) == 0.0, "锁定后 delta 必须恒为 0"
    # 方向变了 ⇒ 才按当前价重算（返回值**带符号**，空头为负）
    assert b._desired_amt(-1.0, p0 * 0.9) == -b._amt(1.0, p0 * 0.9)


# --------------------------------------------------------------------------- #
# 交易所侧兜底保护单
# --------------------------------------------------------------------------- #
class _AlgoClient(_FakeClient):
    """记录 algo 单调用；可注入失败。

    `live_orders` 模拟交易所上**已经挂着**的条件单 —— 用于验证「一致就不发请求」。
    """

    def __init__(self, fail: bool = False, live_orders: list | None = None):
        super().__init__()
        self.algo_calls: list[tuple] = []
        self.cancelled = 0
        self.fail = fail
        self.live_orders = list(live_orders or [])

    def open_algo_orders(self, symbol):
        return list(self.live_orders)

    def cancel_all_algo_orders(self, symbol):
        self.cancelled += 1
        self.live_orders = []
        return 0

    def algo_order(self, symbol, side, trigger_price, **kw):
        if self.fail:
            raise BinanceFuturesError("模拟网络故障")
        self.algo_calls.append((symbol, side, trigger_price, kw))
        return {"algoId": 1000 + len(self.algo_calls)}


def _live_stop(trigger: str = "82000.0", side: str = "SELL",
               close_position=True, algo_id: int = 777,
               order_type: str = "STOP_MARKET",
               status: str = "NEW") -> dict:
    """交易所 `openAlgoOrders` 的真实返回形状（triggerPrice 是**字符串**）。"""
    return {"algoId": algo_id, "orderType": order_type, "triggerPrice": trigger,
            "side": side, "closePosition": close_position, "algoStatus": status}


def test_protective_order_placed_rounded_and_close_position():
    """兜底单必须挂上，且触发价按 `tickSize` 取整。

    ⚠️ Algo 端点对 `triggerPrice` **严格**校验精度（`-1111`），
    不像旧端点那样宽松 ⇒ 不取整会直接被拒。
    """
    c = _AlgoClient()
    b = _broker(c)
    msg = b.sync_protective_orders(82_000.07, 0.0, 1.0)

    assert len(c.algo_calls) == 1
    _, side, trig, kw = c.algo_calls[0]
    assert side == "SELL", "多头止损是卖出"
    assert trig == 82_000.0, f"必须按 tickSize 0.1 取整，实得 {trig}"
    assert kw["order_type"] == "STOP_MARKET"
    assert kw["close_position"] is True, "兜底单要全平语义（自动跟随仓位，不留残仓）"
    assert "已挂" in msg


def test_protective_log_price_matches_the_price_actually_sent():
    """★ 回归：**日志报的价必须与真正发出去的价一致**。

    旧实现先构造 `want=[("STOP_MARKET", 82_000.07)]`（原始价），
    直到发单那一刻才 `_round_step` ⇒ 日志打 `82,000.07`、
    交易所实际挂 `82,000.0`（tickSize 0.1）。
    0.07 看着微不足道，但**事后按日志复盘会对不上交易所的账** ——
    与 `_net_amt` 那类错误同源：判定与执行用了两份口径。
    """
    c = _AlgoClient()
    b = _broker(c)
    msg = b.sync_protective_orders(82_000.07, 95_000.03, 1.0)

    sent = [trig for _, _, trig, _ in c.algo_calls]
    assert sent == [82_000.0, 95_000.0], f"发出去的就该是取整价，实得 {sent}"
    for trig in sent:
        assert f"{trig:,.2f}" in msg, \
            f"日志里必须出现真正发出去的价 {trig:,.2f}，实得 {msg!r}"
    assert "82,000.07" not in msg, "日志不能出现未取整的价"
    assert "95,000.03" not in msg


def test_protective_order_short_side_is_buy():
    """空头的兜底止损是**买入**。方向搞反会变成加仓。"""
    c = _AlgoClient()
    b = _broker(c)
    b.sync_protective_orders(90_000.0, 0.0, -1.0)
    assert c.algo_calls[0][1] == "BUY"


def test_protective_orders_include_take_profit():
    """给了止盈价就要挂 `TAKE_PROFIT_MARKET`。"""
    c = _AlgoClient()
    b = _broker(c)
    b.sync_protective_orders(82_000.0, 95_000.0, 1.0)
    assert [k["order_type"] for _, _, _, k in c.algo_calls] == \
        ["STOP_MARKET", "TAKE_PROFIT_MARKET"]


def test_protective_orders_cancelled_when_flat():
    """空仓必须撤单：留着会在下次触发时撞 `-4045`（每 symbol 上限 10 张）。"""
    c = _AlgoClient()
    b = _broker(c)
    msg = b.sync_protective_orders(0.0, 0.0, 0.0)
    assert c.cancelled == 1
    assert c.algo_calls == []
    assert "空仓" in msg


def test_protective_orders_hold_position_without_prices_is_alerted():
    """★ 回归：**有持仓但两个价都是 0** ⇒ 必须告警，不能报「空仓」。

    触发路径：`--stop-backstop-mult=0`（显式关闭兜底）⇒ 调用方传 `(0, 0, pos)`。
    旧实现复用「（空仓）」那句返回串 ⇒ 复盘会以为已平仓，
    实际是「有仓、无保护」。两者风险天差地别，日志绝不能混为一谈。
    """
    c = _AlgoClient()
    b = _broker(c)
    msg = b.sync_protective_orders(0.0, 0.0, 1.0)
    assert msg.startswith("❌"), f"有仓无保护必须走告警，实得 {msg!r}"
    assert "空仓" not in msg
    assert "无交易所侧保护" in msg
    assert c.algo_calls == [], "两个价都是 0 就不该挂任何单"


def test_protective_order_failure_is_reported_not_swallowed():
    """★ 挂不上兜底单 = 持仓**裸奔**，绝不能静默吞掉。

    这正是 2026-10-05 的真实教训：服务停机 40 分钟，持仓没有任何
    交易所侧保护，而日志里一个字都没提。
    """
    c = _AlgoClient(fail=True)
    b = _broker(c)
    msg = b.sync_protective_orders(82_000.0, 0.0, 1.0)
    assert msg.startswith("❌"), f"必须以 ❌ 开头，实得 {msg!r}"
    assert "无交易所侧保护" in msg


def test_protective_orders_skip_exchange_in_dry():
    """dry 模式**不碰交易所**。"""
    c = _AlgoClient()
    b = _broker(c)
    b.dry = True
    assert b.sync_protective_orders(82_000.0, 0.0, 1.0) == "dry"
    assert c.algo_calls == [] and c.cancelled == 0


# --------------------------------------------------------------------------- #
# ★ 幂等靠**只读校验**，不靠「撤了再挂」（2026-10-27 改）
#
# 旧实现每 `PROTECT_EVERY` 轮无条件 `cancel_all_algo_orders()` 再重挂。
# 撤单与挂单是**两次独立请求**，中间那段持仓没有任何交易所侧保护。
# 而 `--trail 0` 下兜底指纹恒定、`closePosition=true` 又自动跟随仓位
# ⇒ 这次重挂**换不来任何保护增益**，纯粹在制造裸奔窗口。
# --------------------------------------------------------------------------- #
def test_protective_orders_noop_when_already_matching():
    """★ 已经一致 ⇒ **一个请求都不发**（连撤单都不发），且返回空串。"""
    c = _AlgoClient(live_orders=[_live_stop("82000.0")])
    b = _broker(c)
    msg = b.sync_protective_orders(82_000.07, 0.0, 1.0)

    assert msg == "", f"一致时应返回空串表示「无需动作」，实得 {msg!r}"
    assert c.cancelled == 0, "绝不能撤 —— 撤与挂之间持仓无保护"
    assert c.algo_calls == [], "也不能重复挂"
    assert b.protective_order_ids() == [777], "应把已存在的 algoId 记下来供对账"


def test_protective_orders_noop_with_stop_and_take_profit():
    """止损 + 止盈两张都在 ⇒ 同样不发请求（顺序不影响匹配）。"""
    c = _AlgoClient(live_orders=[
        _live_stop("95000.0", order_type="TAKE_PROFIT_MARKET", algo_id=2),
        _live_stop("82000.0", algo_id=1),
    ])
    b = _broker(c)
    assert b.sync_protective_orders(82_000.07, 95_000.03, 1.0) == ""
    assert c.cancelled == 0 and c.algo_calls == []


def test_protective_orders_noop_accepts_string_close_position():
    """`closePosition` 回来是字符串 `"true"` 时也必须认。"""
    c = _AlgoClient(live_orders=[_live_stop("82000.0", close_position="true")])
    b = _broker(c)
    assert b.sync_protective_orders(82_000.0, 0.0, 1.0) == ""
    assert c.cancelled == 0


@pytest.mark.parametrize("bad, why", [
    ([_live_stop("81000.0")], "触发价不一致"),
    ([_live_stop("82000.0", side="BUY")], "方向反了（多头的止损是 SELL）"),
    ([_live_stop("82000.0", close_position=False)], "不是全平单"),
    ([_live_stop("82000.0", status="CANCELED")], "已失效的单不算保护"),
    ([_live_stop("82000.0"), _live_stop("82000.0", algo_id=778)], "多了一张残留"),
    ([], "一张都没有"),
])
def test_protective_orders_replaced_on_any_mismatch(bad, why):
    """任何一处不一致都必须撤了重挂 —— 宁可多一次请求，也不能漏保护。"""
    c = _AlgoClient(live_orders=bad)
    b = _broker(c)
    msg = b.sync_protective_orders(82_000.07, 0.0, 1.0)
    assert c.cancelled == 1, f"{why} ⇒ 必须撤"
    assert len(c.algo_calls) == 1, f"{why} ⇒ 必须重挂"
    assert "已挂" in msg


def test_protective_orders_read_failure_is_alerted():
    """★ 读不到挂单列表时**绝不能当成「没有单」静默撤挂**，必须告警。"""

    class _BlindClient(_AlgoClient):
        def open_algo_orders(self, symbol):
            raise BinanceFuturesError("模拟断网")

    c = _BlindClient(live_orders=[_live_stop("82000.0")])
    b = _broker(c)
    msg = b.sync_protective_orders(82_000.0, 0.0, 1.0)
    assert msg.startswith("❌"), f"实得 {msg!r}"
    assert "无交易所侧保护" in msg
    assert c.cancelled == 0, "读失败时不该盲撤 —— 那张单可能正是唯一的保护"


# --------------------------------------------------------------------------- #
# Algo Order API 参数守卫（纯本地，不发请求）
# --------------------------------------------------------------------------- #
def test_order_endpoint_rejects_conditional_types():
    """★ 条件单必须走 Algo 端点。

    2025-12-09 币安把 `STOP` / `STOP_MARKET` / `TAKE_PROFIT` /
    `TAKE_PROFIT_MARKET` / `TRAILING_STOP_MARKET` 从 `/fapi/v1/order`
    迁到 `/fapi/v1/algoOrder`，旧端点现在返回
    `-4120 Order type not supported for this endpoint`（2026-10-05 实测）。
    这里提前拦住，是为了给出**可读**报错而不是一个只有错误码的 400。
    """
    from binance_futures_demo import BinanceFuturesDemoClient

    c = BinanceFuturesDemoClient.__new__(BinanceFuturesDemoClient)   # 不连网
    for t in ("STOP_MARKET", "TAKE_PROFIT_MARKET", "TRAILING_STOP_MARKET"):
        with pytest.raises(ValueError, match="-4120"):
            c.order("BTCUSDT", "SELL", 0.01, order_type=t)


def test_algo_order_rejects_unsafe_combinations():
    """★ 条件单参数守卫：**拦在发请求之前**。

    实测踩到：`reduce_only` 与 `close_position` 同时生效 ⇒ 直接 ValueError。
    更危险的是「既不 closePosition 又不 reduceOnly」——
    那种单触发时**可能反向开仓**，止损单方向搞反是灾难性的。
    """
    from binance_futures_demo import BinanceFuturesDemoClient

    c = BinanceFuturesDemoClient.__new__(BinanceFuturesDemoClient)   # 不连网

    with pytest.raises(ValueError, match="closePosition 不能"):
        c.algo_order("BTCUSDT", "SELL", 80_000.0, quantity=0.01,
                     close_position=True, reduce_only=True)
    with pytest.raises(ValueError, match="必须给 quantity"):
        c.algo_order("BTCUSDT", "SELL", 80_000.0)
    with pytest.raises(ValueError, match="reduce_only=True"):
        c.algo_order("BTCUSDT", "SELL", 80_000.0, quantity=0.01)
    with pytest.raises(ValueError, match="不是条件单类型"):
        c.algo_order("BTCUSDT", "SELL", 80_000.0, order_type="MARKET")


# --------------------------------------------------------------------------- #
# 传输层加固：base_url 必须是 https
# --------------------------------------------------------------------------- #
def _creds_file(tmp_path: Path) -> Path:
    p = tmp_path / "creds.json"
    p.write_text(json.dumps({"api_key": "test-key", "api_secret": "test-secret"}))
    return p


def test_futures_client_rejects_plain_http_base(tmp_path: Path):
    """★ 安全回归：非 https 的 base_url 必须 fail-fast。

    `urlopen` 对 http 地址不报错，会安静地把 `X-MBX-APIKEY` 头与 HMAC 签名
    发成明文（2026-11-06 安全扫描 DF20261106234827-000）。
    构造期只读凭证文件、不连网。
    """
    with pytest.raises(BinanceFuturesError, match="https"):
        BinanceFuturesDemoClient(_creds_file(tmp_path),
                                 base_url="http://demo-fapi.binance.com")


def test_spot_client_rejects_plain_http_base(tmp_path: Path):
    with pytest.raises(BinanceDemoError, match="https"):
        BinanceDemoClient(_creds_file(tmp_path), base_url="http://demo-api.binance.com")


def test_clients_accept_https_base(tmp_path: Path):
    """反向确认：正常 https 地址不能被误拦。"""
    f = BinanceFuturesDemoClient(_creds_file(tmp_path), base_url="https://demo-fapi.binance.com/")
    assert f.base == "https://demo-fapi.binance.com"
    s = BinanceDemoClient(_creds_file(tmp_path), base_url="https://demo-api.binance.com")
    assert s.base == "https://demo-api.binance.com"

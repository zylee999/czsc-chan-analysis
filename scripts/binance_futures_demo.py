"""Binance **合约**模拟交易（U 本位 Demo Mode）客户端 —— 只依赖标准库。

与现货的区别（2026-10-01 实测）
-------------------------------
| 项 | 现货 `demo-api.binance.com` | 合约 `demo-fapi.binance.com` |
|---|---|---|
| 端点前缀 | `/api/v3` | `/fapi/v1`、`/fapi/v2` |
| 做空 | ❌ 不支持 | ✅ 支持（单向持仓模式下 positionAmt 为负即空） |
| 费率 | maker/taker = 0.1%/边 ⇒ **往返 20 bp** | maker 0.02%/边、taker 0.04%/边 ⇒ **往返 4 / 8 bp** |

⚠️ **合约账户里可能有别的仓位**（实测该账户有一个 XAUUSDT 持仓）。
本客户端与 Broker 一律只读写指定 `symbol`，绝不遍历平仓。

CLI:
    /usr/local/bin/python3 binance_futures_demo.py --probe [--symbol BTCUSDT]
"""

from __future__ import annotations

import argparse
import hashlib
import hmac
import json
import ssl
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

DEFAULT_CREDS = Path.home() / ".workbuddy-ai" / "secrets" / "binance-demo.json"
FUTURES_BASE = "https://demo-fapi.binance.com"   # U 本位合约 Demo Mode

#: 条件单类型。**2025-12-09 起这些类型已从 `/fapi/v1/order` 迁到
#: `/fapi/v1/algoOrder`**，往旧端点发会得到
#: `-4120 Order type not supported for this endpoint`。
#: 官方只在 changelog 里埋了一句话 ⇒ 保留此集合是为了**提前给出可读报错**。
CONDITIONAL_TYPES = frozenset({
    "STOP", "STOP_MARKET", "TAKE_PROFIT", "TAKE_PROFIT_MARKET", "TRAILING_STOP_MARKET",
})


def _ssl_context() -> ssl.SSLContext:
    """必须显式用 certifi —— 本机 python.org 3.11.6 的默认 CA 路径不存在。"""
    try:
        import certifi
        return ssl.create_default_context(cafile=certifi.where())
    except ImportError:
        return ssl.create_default_context()


class BinanceFuturesError(RuntimeError):
    pass


def _require_https(base: str) -> str:
    """拒绝非 https 的 base_url —— 防止 api_key 与 HMAC 签名明文出网。

    `base_url` 来自凭证 JSON（`futures_base_url`），是可被误配或改写的输入；
    而 `urlopen` 对 http 地址不会报错，只会安静地把 `X-MBX-APIKEY` 头和签名发成明文。
    这里 fail-fast。与 `binance_demo.py` 的同名函数保持一致 —— 两个客户端本就
    各自独立，不为 3 行断言引入跨模块依赖。
    """
    if not base.startswith("https://"):
        raise BinanceFuturesError(f"base_url 必须以 https:// 开头（当前：{base}）")
    return base


class BinanceFuturesDemoClient:
    def __init__(self, creds_path: str | Path = DEFAULT_CREDS, base_url: str | None = None,
                 timeout: float = 10.0) -> None:
        cfg = json.loads(Path(creds_path).read_text())
        self.base = _require_https((base_url or cfg.get("futures_base_url") or FUTURES_BASE).rstrip("/"))
        self.key: str = cfg["api_key"]
        self.secret: str = cfg["api_secret"]
        self.timeout = timeout
        self._ctx = _ssl_context()
        self._offset_ms: int | None = None

    # --- 基础设施 ---
    def now_ms(self) -> int:
        """服务器时间对齐的毫秒时间戳（本机时钟比交易所慢约 4.1 秒，直接用会被 -1021 拒）。"""
        if self._offset_ms is None:
            self._offset_ms = self.server_time() - int(time.time() * 1000)
        return int(time.time() * 1000) + self._offset_ms

    def _raw(self, method: str, path: str, p: dict):
        qs = urllib.parse.urlencode(p)
        req = urllib.request.Request(f"{self.base}{path}" + (f"?{qs}" if qs else ""), method=method)
        req.add_header("X-MBX-APIKEY", self.key)
        try:
            with urllib.request.urlopen(req, timeout=self.timeout, context=self._ctx) as r:
                return json.loads(r.read())
        except urllib.error.HTTPError as e:
            raise BinanceFuturesError(f"{method} {path} → HTTP {e.code}: {e.read().decode()}") from None
        except urllib.error.URLError as e:
            raise BinanceFuturesError(f"{method} {path} → 网络错误: {e.reason}") from None

    def _call(self, method: str, path: str, params: dict | None = None, signed: bool = False):
        p = {k: v for k, v in (params or {}).items() if v is not None}
        if signed:
            p["timestamp"] = self.now_ms()
            p["recvWindow"] = 10000
            qs = urllib.parse.urlencode(p)
            p["signature"] = hmac.new(self.secret.encode(), qs.encode(), hashlib.sha256).hexdigest()
        return self._raw(method, path, p)

    # --- 行情 ---
    def server_time(self) -> int:
        return self._call("GET", "/fapi/v1/time")["serverTime"]

    def price(self, symbol: str) -> float:
        return float(self._call("GET", "/fapi/v1/ticker/price", {"symbol": symbol})["price"])

    def klines(self, symbol: str, interval: str, limit: int = 2) -> list:
        return self._call("GET", "/fapi/v1/klines",
                          {"symbol": symbol, "interval": interval, "limit": limit})

    def symbol_filters(self, symbol: str) -> dict:
        info = self._call("GET", "/fapi/v1/exchangeInfo")
        s = next(x for x in info["symbols"] if x["symbol"] == symbol)
        f = {x["filterType"]: x for x in s["filters"]}
        return {
            "status": s["status"],
            "baseAsset": s["baseAsset"],
            "quoteAsset": s["quoteAsset"],
            "tickSize": float(f["PRICE_FILTER"]["tickSize"]),
            "stepSize": float(f["LOT_SIZE"]["stepSize"]),
            "minQty": float(f["LOT_SIZE"]["minQty"]),
            "minNotional": float(f.get("MIN_NOTIONAL", {}).get("notional", 0) or 0),
            "quantityPrecision": s.get("quantityPrecision"),
        }

    # --- 账户 ---
    def account(self) -> dict:
        return self._call("GET", "/fapi/v2/account", signed=True)

    def position_amt(self, symbol: str) -> float:
        """**只读指定 symbol** 的持仓量。单向模式下负数即空头。"""
        for p in self.account()["positions"]:
            if p["symbol"] == symbol:
                return float(p["positionAmt"])
        return 0.0

    def entry_price(self, symbol: str) -> float:
        """**只读**该 symbol 的真实开仓均价。空仓时返回 0。

        用途：重启后本地 `_entry` 会丢，若拿「当前价」当开仓价，
        单笔止损的基准就漂了 —— 必须从交易所取回真值。
        """
        r = self._call("GET", "/fapi/v2/positionRisk", {"symbol": symbol}, signed=True)
        if not r:
            return 0.0
        p = r[0]
        return float(p["entryPrice"]) if float(p["positionAmt"]) != 0 else 0.0

    def commission_rate(self, symbol: str) -> dict:
        r = self._call("GET", "/fapi/v1/commissionRate", {"symbol": symbol}, signed=True)
        return {"maker_bp": float(r["makerCommissionRate"]) * 10_000,
                "taker_bp": float(r["takerCommissionRate"]) * 10_000}

    def set_leverage(self, symbol: str, leverage: int) -> dict:
        return self._call("POST", "/fapi/v1/leverage",
                          {"symbol": symbol, "leverage": leverage}, signed=True)

    def dual_side(self) -> bool:
        """True = 双向持仓模式（positionSide 必须显式指定）；False = 单向。"""
        return bool(self._call("GET", "/fapi/v1/positionSide/dual", signed=True)["dualSidePosition"])

    # --- 交易：普通单 ---
    def order(self, symbol: str, side: str, quantity: float,
              client_order_id: str | None = None, order_type: str = "MARKET",
              reduce_only: bool = False) -> dict:
        """下**普通**单（MARKET / LIMIT / LIMIT_MAKER）。

        **务必带 `newClientOrderId`** —— 请求重试时交易所靠它去重。

        ⚠️ **条件单不能走这里。** 2025-12-09 币安把
        `STOP` / `STOP_MARKET` / `TAKE_PROFIT` / `TAKE_PROFIT_MARKET` /
        `TRAILING_STOP_MARKET` 迁到了 **Algo Order API**；往本端点发会得到
        `-4120 Order type not supported for this endpoint`（2026-10-05 实测）。
        ⇒ 用 `algo_order()`。这里提前拦一道，是为了给出**可读**的报错，
        而不是让交易所回一个只有错误码的 400。
        """
        if order_type.upper() in CONDITIONAL_TYPES:
            raise ValueError(
                f"{order_type} 是条件单，2025-12-09 起必须走 Algo Order API"
                f"（用 algo_order()）；发到 /fapi/v1/order 会得到 -4120")
        return self._call("POST", "/fapi/v1/order", {
            "symbol": symbol, "side": side, "type": order_type,
            "quantity": f"{quantity:.8f}".rstrip("0").rstrip("."),
            "newClientOrderId": client_order_id,
            "reduceOnly": "true" if reduce_only else None,
        }, signed=True)

    # --- 交易：条件单（Algo Order API，2025-12-09 起强制）---
    def algo_order(self, symbol: str, side: str, trigger_price: float,
                   quantity: float | None = None,
                   order_type: str = "STOP_MARKET",
                   reduce_only: bool = False,
                   close_position: bool = False,
                   client_algo_id: str | None = None,
                   working_type: str = "MARK_PRICE") -> dict:
        """下条件单（止损 `STOP_MARKET` / 止盈 `TAKE_PROFIT_MARKET`）。

        ⚠️ 2025-12-09 币安把条件单从 `/fapi/v1/order` **静默迁到**
        `/fapi/v1/algoOrder`。旧端点现在返回
        `-4120 Order type not supported for this endpoint`。
        官方只在 changelog 里埋了一句话，大量机器人是事发才知道。

        **2026-10-05 在 Demo 实测通过的完整生命周期**：

        | 操作 | 方法 · 路径 | 返回 |
        |---|---|---|
        | 下单 | `POST /fapi/v1/algoOrder` | `{"algoId":…, "algoStatus":"NEW", "orderType":…}` |
        | 列挂单 | `GET /fapi/v1/openAlgoOrders?symbol=` | **裸列表**（不是 `{"orders":[…]}`） |
        | 撤单 | `DELETE /fapi/v1/algoOrder?symbol=&algoId=` | `{"code":"200","msg":"success"}` |

        ⚠️ 实测 `DELETE /fapi/v1/algoOrders`（复数）**不存在** ⇒
        `-5000 Path … is invalid`。批量撤只能「列出来再逐个撤」。

        **与旧端点的四处改名**（第三方文档常见错漏，以下均已实测确认）：

        | 旧 `/fapi/v1/order` | 新 `/fapi/v1/algoOrder` |
        |---|---|
        | `stopPrice` | **`triggerPrice`** |
        | `clientOrderId` | **`clientAlgoId`**（≤36 字符） |
        | 响应 `orderId` | **`algoId`** |
        | 响应 `status` / `type` | **`algoStatus`** / **`orderType`** |

        另必须带 **`algoType=CONDITIONAL`**。

        `close_position=True` vs `reduce_only=True`
        -------------------------------------------
        | | 数量 | 语义 | 风险 |
        |---|---|---|---|
        | `reduce_only=True` | **必须显式给** | 只减不增 | 仓位变了要重挂，否则留残仓 |
        | `close_position=True` | **必须不给** | 触发时平掉**全部** | 空仓时触发被拒（无害） |

        ⚠️ 注意：第三方迁移指南称新端点**不支持** `closePosition` ——
        **实测是支持的**（返回 `timeInForce="GTE_GTC"`、`quantity="0.0000"`，
        这正是全平单的特征）。本系统的兜底止损要「全平且不随仓位失配」，
        故用 `close_position=True`。两者**不能同时用**。

        `working_type` 默认 **`MARK_PRICE`**（不是交易所默认的 `CONTRACT_PRICE`）：
        用最新价容易被一根插针打掉；标记价与强平价同源，口径一致。

        ⚠️ `trigger_price` 按 `tickSize` **严格**校验（`-1111`），调用方必须先用
        `_round_step` 取整 —— 旧端点容差宽松，新端点不宽松。
        """
        if close_position and (quantity is not None or reduce_only):
            raise ValueError("closePosition 不能与 quantity / reduceOnly 同时使用")
        if order_type.upper() not in CONDITIONAL_TYPES:
            raise ValueError(f"{order_type} 不是条件单类型，请用 order()")
        if not close_position:
            if quantity is None:
                raise ValueError("非 closePosition 的条件单必须给 quantity")
            if not reduce_only:
                # ⚠️ 条件单不设 reduceOnly ⇒ 触发时**可能反向开仓**。
                # 止损单方向搞反是灾难性的，所以这里宁可拒绝也不放行。
                raise ValueError(
                    "条件单必须 reduce_only=True（或 close_position=True）："
                    "否则触发时可能反向开仓")
        q = None if quantity is None else f"{quantity:.8f}".rstrip("0").rstrip(".")
        return self._call("POST", "/fapi/v1/algoOrder", {
            "symbol": symbol, "side": side, "type": order_type,
            "algoType": "CONDITIONAL",
            "triggerPrice": f"{trigger_price:.8f}".rstrip("0").rstrip("."),
            "quantity": q,
            "reduceOnly": "true" if reduce_only else None,
            "closePosition": "true" if close_position else None,
            "clientAlgoId": client_algo_id[:36] if client_algo_id else None,
            "workingType": working_type,
        }, signed=True)

    def open_algo_orders(self, symbol: str) -> list:
        """该 symbol 的未触发条件单。**与 `open_orders()` 是两个独立列表** ——
        条件单迁走后，只看 `/fapi/v1/openOrders` 会以为「没有任何保护单」。"""
        r = self._call("GET", "/fapi/v1/openAlgoOrders", {"symbol": symbol}, signed=True)
        return r if isinstance(r, list) else r.get("orders", [])

    def cancel_algo_order(self, symbol: str, algo_id: int) -> dict:
        return self._call("DELETE", "/fapi/v1/algoOrder",
                          {"symbol": symbol, "algoId": algo_id}, signed=True)

    def cancel_all_algo_orders(self, symbol: str) -> int:
        """撤掉该 symbol 的**全部**条件单，返回撤销条数。

        没有批量端点（`/fapi/v1/algoOrders` 实测 404）⇒ 只能列出来逐个撤。
        ⚠️ 只作用于指定 symbol —— 账户里可能有别的标的的挂单，绝不能误撤。
        """
        n = 0
        for o in self.open_algo_orders(symbol):
            self.cancel_algo_order(symbol, o["algoId"])
            n += 1
        return n

    # --- 交易：普通挂单的查询/撤销 ---
    def open_orders(self, symbol: str) -> list:
        """该 symbol 的未成交**普通**挂单（不含条件单，见 `open_algo_orders`）。"""
        return self._call("GET", "/fapi/v1/openOrders", {"symbol": symbol}, signed=True)

    def cancel_order(self, symbol: str, order_id: int | None = None,
                     client_order_id: str | None = None) -> dict:
        return self._call("DELETE", "/fapi/v1/order", {
            "symbol": symbol, "orderId": order_id, "origClientOrderId": client_order_id,
        }, signed=True)

    def cancel_all_orders(self, symbol: str) -> dict:
        """撤销该 symbol 的**普通**挂单（`/fapi/v1/allOpenOrders`）。

        ⚠️ 该端点**不撤条件单** —— 条件单要用 `cancel_all_algo_orders()`。
        两者都要调，才算「这个 symbol 干净了」。
        """
        return self._call("DELETE", "/fapi/v1/allOpenOrders", {"symbol": symbol}, signed=True)

    def query_order(self, symbol: str, client_order_id: str | None = None,
                    order_id: int | None = None) -> dict:
        return self._call("GET", "/fapi/v1/order", {
            "symbol": symbol, "origClientOrderId": client_order_id, "orderId": order_id,
        }, signed=True)

    def wait_filled(self, symbol: str, client_order_id: str,
                    tries: int = 10, gap: float = 0.5) -> dict:
        """把 MARKET 单轮询到**终态**再返回。

        为什么必须轮询
        --------------
        Demo 上 `POST /fapi/v1/order` **常先返回 `status=NEW` 且 `executedQty=0`**，
        这不是失败。只读下单回执会拿到全 0 的 `executedQty` / `avgPrice` / `cumQuote`
        ⇒ 成交被记成 0、手续费记成 0、开仓价退回参考价（2026-10-05 实测：
        真实成交 0.0103 BTC，日志却打「买入 0」）。必须轮询 `GET /fapi/v1/order`
        到 `FILLED` 才能拿到真实成交明细。
        """
        last: dict = {}
        for _ in range(tries):
            last = self.query_order(symbol, client_order_id=client_order_id)
            if last.get("status") in ("FILLED", "CANCELED", "EXPIRED", "REJECTED"):
                return last
            time.sleep(gap)
        return last


def _round_step(value: float, step: float) -> float:
    if step <= 0:
        return value
    return round(int(value / step + 1e-9) * step, 12)


def probe(creds: str | Path = DEFAULT_CREDS, symbol: str = "BTCUSDT") -> dict:
    c = BinanceFuturesDemoClient(creds)
    out: dict = {}
    out["服务器时间偏移(ms)"] = c.server_time() - int(time.time() * 1000)

    a = c.account()
    out["feeTier"] = a["feeTier"]
    out["canTrade"] = a["canTrade"]
    out["持仓模式"] = "双向（需显式 positionSide）" if c.dual_side() else "单向（positionAmt 为负即空头）"
    out["钱包余额"] = a["totalWalletBalance"]
    out["未实现盈亏"] = a["totalUnrealizedProfit"]
    out["可用余额"] = a["availableBalance"]
    out["全部持仓"] = [(p["symbol"], p["positionAmt"], p["entryPrice"], p["leverage"])
                       for p in a["positions"] if float(p["positionAmt"]) != 0]

    cr = c.commission_rate(symbol)
    out["手续费"] = f"maker {cr['maker_bp']:.0f} bp/边、taker {cr['taker_bp']:.0f} bp/边" \
                    f" ⇒ 往返 {cr['maker_bp'] * 2:.0f} / {cr['taker_bp'] * 2:.0f} bp"
    out["symbol"] = symbol
    out["标记价"] = c.price(symbol)
    out["过滤规则"] = c.symbol_filters(symbol)
    out[f"{symbol} 持仓量"] = c.position_amt(symbol)
    return out


def main() -> None:
    ap = argparse.ArgumentParser(description="Binance 合约 Demo Mode 探测")
    ap.add_argument("--probe", action="store_true")
    ap.add_argument("--creds", default=str(DEFAULT_CREDS))
    ap.add_argument("--symbol", default="BTCUSDT")
    args = ap.parse_args()
    if not args.probe:
        ap.print_help()
        return
    try:
        r = probe(args.creds, args.symbol)
    except BinanceFuturesError as e:
        print(f"❌ 失败：{e}")
        raise SystemExit(1)
    print("✅ 合约 Demo Mode 鉴权通过")
    for k, v in r.items():
        print(f"  {k}: {v}")


if __name__ == "__main__":
    main()

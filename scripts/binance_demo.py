"""Binance Spot 模拟交易（Demo Mode）极简客户端 —— 只依赖标准库。

设计取舍：
  - 不引入 python-binance / ccxt：Demo Mode 端点与主站不同，这些库要么不支持、
    要么需要绕开 URL 覆写；而缠论只需要 4 个接口（account / order / ticker / klines）。
  - 凭证从 ~/.workbuddy-ai/secrets/binance-demo.json 读，**不进工作区**。

Demo Mode 与主站是两套独立凭证：本 key 只在 demo-api.binance.com 有效。

CLI:
    /usr/local/bin/python3 binance_demo.py --probe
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


def _ssl_context() -> ssl.SSLContext:
    """必须显式用 certifi 的 CA 包。

    本机 `/usr/local/bin/python3`（python.org 3.11.6）的
    `ssl.get_default_verify_paths().openssl_cafile` 指向
    `/Library/Frameworks/Python.framework/Versions/3.11/etc/openssl/cert.pem`，
    **该文件不存在** ⇒ 默认校验会报 `self-signed certificate in certificate chain`。
    实测 certifi 2026.06.17 含 `DigiCert Global Root G2`，可正常完成链校验。
    """
    try:
        import certifi
        return ssl.create_default_context(cafile=certifi.where())
    except ImportError:
        return ssl.create_default_context()


class BinanceDemoError(RuntimeError):
    pass


def _require_https(base: str) -> str:
    """拒绝非 https 的 base_url —— 防止 api_key 与 HMAC 签名明文出网。

    `base_url` 来自凭证 JSON，是可被误配或改写的输入；而 `urlopen` 对 http 地址
    不会报错，只会安静地把 `X-MBX-APIKEY` 头和签名发成明文。这里 fail-fast。
    """
    if not base.startswith("https://"):
        raise BinanceDemoError(f"base_url 必须以 https:// 开头（当前：{base}）")
    return base


class BinanceDemoClient:
    def __init__(self, creds_path: str | Path = DEFAULT_CREDS, base_url: str | None = None,
                 timeout: float = 10.0) -> None:
        cfg = json.loads(Path(creds_path).read_text())
        self.base = _require_https((base_url or cfg["base_url"]).rstrip("/"))
        self.key: str = cfg["api_key"]
        self.secret: str = cfg["api_secret"]
        self.timeout = timeout
        self._ctx = _ssl_context()
        self._offset_ms: int | None = None

    def now_ms(self) -> int:
        """用**服务器时间**对齐的毫秒时间戳。

        本机时钟比 Demo 服务器慢约 4.1 秒，直接用 `time.time()` 会被
        `-1021 Timestamp for this request is outside of the recvWindow` 拒绝。
        ⇒ 首次调用时测一次偏移，之后用 `本地时钟 + 偏移`，彻底不依赖本机对时。
        """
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
            body = e.read().decode()
            try:
                code = json.loads(body).get("code")
            except Exception:
                code = None
            raise BinanceDemoError(f"{method} {path} → HTTP {e.code}: {body}") from None
        except urllib.error.URLError as e:
            raise BinanceDemoError(f"{method} {path} → 网络错误: {e.reason}") from None

    def _call(self, method: str, path: str, params: dict | None = None, signed: bool = False):
        p = {k: v for k, v in (params or {}).items() if v is not None}
        if signed:
            p["timestamp"] = self.now_ms()
            p["recvWindow"] = 10000
            qs = urllib.parse.urlencode(p)
            p["signature"] = hmac.new(self.secret.encode(), qs.encode(), hashlib.sha256).hexdigest()
        return self._raw(method, path, p)

    def server_time(self) -> int:
        return self._call("GET", "/api/v3/time")["serverTime"]

    def account(self) -> dict:
        return self._call("GET", "/api/v3/account", signed=True)

    def price(self, symbol: str) -> float:
        return float(self._call("GET", "/api/v3/ticker/price", {"symbol": symbol})["price"])

    def klines(self, symbol: str, interval: str, limit: int = 2, end_time: int | None = None) -> list:
        return self._call("GET", "/api/v3/klines",
                          {"symbol": symbol, "interval": interval, "limit": limit,
                           "endTime": end_time})

    def order(self, symbol: str, side: str, quantity: float,
              client_order_id: str | None = None, order_type: str = "MARKET") -> dict:
        """下单。**务必带 `newClientOrderId`** —— 请求重试时交易所靠它去重。

        side: "BUY" / "SELL"；quantity 已按 stepSize 取整。
        """
        return self._call("POST", "/api/v3/order", {
            "symbol": symbol, "side": side, "type": order_type,
            "quantity": f"{quantity:.8f}".rstrip("0").rstrip("."),
            "newClientOrderId": client_order_id,
        }, signed=True)

    def query_order(self, symbol: str, client_order_id: str | None = None,
                    order_id: int | None = None) -> dict:
        return self._call("GET", "/api/v3/order", {
            "symbol": symbol, "origClientOrderId": client_order_id, "orderId": order_id,
        }, signed=True)

    def base_balance(self, symbol: str) -> float:
        """基础资产余额（free + locked）。"""
        base = self.symbol_filters(symbol)["baseAsset"]
        for b in self.account()["balances"]:
            if b["asset"] == base:
                return float(b["free"]) + float(b["locked"])
        return 0.0

    def symbol_filters(self, symbol: str) -> dict:
        info = self._call("GET", "/api/v3/exchangeInfo", {"symbol": symbol})
        s = info["symbols"][0]
        f = {x["filterType"]: x for x in s["filters"]}
        return {
            "status": s["status"],
            "baseAsset": s["baseAsset"],
            "quoteAsset": s["quoteAsset"],
            "tickSize": float(f["PRICE_FILTER"]["tickSize"]),
            "stepSize": float(f["LOT_SIZE"]["stepSize"]),
            "minQty": float(f["LOT_SIZE"]["minQty"]),
            "minNotional": float(f["NOTIONAL"]["minNotional"]) if "NOTIONAL" in f else None,
            "quotePrecision": s.get("quotePrecision"),
        }


def _round_step(value: float, step: float) -> float:
    """按 stepSize 向下取整（下单数量必须落在步长上，否则 -1013）。"""
    if step <= 0:
        return value
    n = int(value / step + 1e-9)
    return round(n * step, 12)


def probe(creds: str | Path = DEFAULT_CREDS, symbol: str = "BTCUSDT") -> dict:
    c = BinanceDemoClient(creds)
    out: dict = {}

    t0 = time.time()
    st = c.server_time()
    local_ms = int(t0 * 1000)
    out["服务器时间偏移(ms)"] = st - local_ms

    acct = c.account()
    out["canTrade"] = acct.get("canTrade")
    out["accountType"] = acct.get("accountType")
    out["makerCommission"] = acct.get("makerCommission")
    out["takerCommission"] = acct.get("takerCommission")
    out["balances"] = sorted(
        [(b["asset"], float(b["free"]), float(b["locked"])) for b in acct["balances"]
         if float(b["free"]) or float(b["locked"])],
        key=lambda x: -(x[1] + x[2]),
    )[:10]

    out["symbol"] = symbol
    out["price"] = c.price(symbol)
    out["filters"] = c.symbol_filters(symbol)
    out["klines_2h_最后2根"] = [[k[0], k[1], k[2], k[3], k[4], k[5]] for k in c.klines(symbol, "2h", 2)]
    return out


def main() -> None:
    ap = argparse.ArgumentParser(description="Binance Demo Mode 连通性与账户探测")
    ap.add_argument("--probe", action="store_true", help="只读探测：时间偏移 / 账户 / 过滤规则 / K 线")
    ap.add_argument("--creds", default=str(DEFAULT_CREDS))
    ap.add_argument("--symbol", default="BTCUSDT")
    args = ap.parse_args()

    if not args.probe:
        ap.print_help()
        return

    try:
        r = probe(args.creds, args.symbol)
    except BinanceDemoError as e:
        print(f"❌ 失败：{e}")
        raise SystemExit(1)

    print("✅ 鉴权通过（Demo Mode）")
    for k, v in r.items():
        print(f"  {k}: {v}")


if __name__ == "__main__":
    main()

"""常驻轮询主循环 —— 无人值守的模拟盘运行器。

与 `--live-check` 的区别
------------------------
`--live-check` 是**一次性只读快照**：连一次交易所、算一次信号、打印、退出。
本模块是**常驻进程**：按固定间隔轮询，只在**新的已收盘 K 线**出现时才推进信号，
全程受 `risk.py` 管辖。

五条设计要点
------------
1. **按已收盘 K 线的 `dt` 去重** —— 信号只在 K 线收盘时变（120分钟 ⇒ 每 2 小时）。
   轮询（默认 60s）远密于信号频率，所以绝大多数 tick 什么都不做，这是**预期行为**。
2. **预热不下单** —— 冷启动喂 500 根只为把状态机推到位；真正的调仓交给循环，
   这样每一笔都经过风控。**绝不在预热里交易。**
3. **K 线缺口必须阻塞** —— 缠论对缺口极度敏感。窗口内部不连续 ⇒ 本轮不推进、告警、计数。
4. **状态落盘 + 热启动** —— `CzscTrader.dump_state()` 免重放；
   **风控状态一并落盘**，否则重启就能绕过熔断。
5. **对账** —— 每轮比对「本地认为的持仓」与「交易所真实持仓」，漂移就告警。

⚠️ 已知环境限制
----------------
本机后台长驻进程**会在发起它的那次调用结束时被回收**（实测 `nohup &` 无效），
且**沙箱无法注册 launchd 服务**（`launchctl bootstrap` 一律 `Input/output error`）。
⇒ 常驻运行**需要你在真实终端里自己起**，或用 `--once` / `--max-ticks` 配合定时任务。

用法
----
    # 单次 tick（测试用，不发单）
    python3 live_loop.py --symbol BTCUSDT --freq 120分钟 --once
    # 常驻（dry：只读交易所，下单在本地模拟）
    python3 live_loop.py --symbol BTCUSDT --freq 120分钟 --equity 4500 --poll 60
    # 常驻 + 真发单（⚠️ 先跑够 dry 再说）
    python3 live_loop.py --symbol BTCUSDT --freq 120分钟 --equity 4500 --confirm-orders
    # 风险优先定仓（借鉴实盘系统；⚠️ 与回测的固定名义口径不可比）
    python3 live_loop.py --symbol BTCUSDT --freq 120分钟 --sizing risk \
        --risk-pct 1.0 --daily-loss-cap 5.0

风控口径（`risk.py`）
--------------------
固定名义 `fixed`（默认）与回测可比；`risk` 模式让「一笔亏到止损」恒等于
`权益 × risk_pct`，与止损宽度无关 —— 这是实盘系统里最值得借的一点。
**`--risk-pct` 与 `--daily-loss-cap` 是一对，不可独立调**：槽位数 = floor(cap / risk_pct)。
"""

from __future__ import annotations

import argparse
import json
import os
import signal
from stat import S_IMODE, S_ISDIR
import sys
import threading
import time
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from czsc import CzscTrader  # noqa: E402
from binance_demo import DEFAULT_CREDS, BinanceDemoError, _round_step  # noqa: E402
from binance_futures_demo import (  # noqa: E402
    BinanceFuturesDemoClient,
    BinanceFuturesError,
)
from binance_demo import BinanceDemoClient  # noqa: E402
from crypto_adapter import _FREQ_SECONDS, resolve_freq, to_ccxt_period  # noqa: E402
from live_runner import (  # noqa: E402
    WARMUP_BARS,
    BinanceDemoBroker,
    BinanceFuturesDemoBroker,
    DryRunBroker,
    build_trader,
    fetch_target_bars,
    target_of,
)
from risk import (  # noqa: E402
    RateLimitedLog,
    RiskLimits,
    RiskManager,
    check_bars_continuity,
    check_leverage_safety,
    check_margin,
    risk_first_notional,
)

#: 常驻轮询时每次拉的 K 线根数（用于检测停机期间是否丢数据）
TICK_WINDOW = 20

#: 本地持仓与交易所持仓的归一化偏差超过此值即告警
DRIFT_TOL = 0.05

#: 每隔多少轮**强制**重新同步一次交易所侧兜底保护单。
#:
#: 平时只在「方向/止损价/止盈价」变化时才重挂（见 `_sync_protection`），
#: 但「本地以为挂着、其实被交易所清掉了」这种情况没有指纹变化
#: ⇒ 需要一个周期性自愈。60s × 30 = 30 分钟一次，开销可忽略。
PROTECT_EVERY = 30

#: 交易流水文件名（相对 `--state` 目录）。
#:
#: 每平一笔追加一行 JSON。在此之前只有 `n_orders` 一个计数器 ——
#: **实盘胜率、期望、持仓时长一个都算不出来**，跑多久都攒不出结论；
#: 而日志写 `/tmp`，macOS 重启即清空（2026-10-27 实测：23 天历史全丢）。
JOURNAL_NAME = "trades.jsonl"

#: 停机标志。**必须是 `Event` 而不是 bool** —— 主循环用 `_STOP.wait(poll)`
#: 代替 `time.sleep(poll)`，SIGTERM 才能**立刻**唤醒休眠，而不是等满一个轮询周期。
#:
#: 为什么这件事在 launchd 下很关键（2026-10-05 实测）：
#: `launchctl bootout` 发 SIGTERM 后只给 **20 秒**宽限，超时就 SIGKILL（退出码 137）。
#: 原来用 `time.sleep(poll)`（poll=60s）⇒ 进程最多拖 60 秒才退 ⇒ **每次 bootout 都要
#: 等满 20 秒被强杀**，期间 launchd 仍在拆除该服务，紧接着的 `bootstrap` 会报
#: `Bootstrap failed: 5: Input/output error`（看起来像 plist 有问题，其实是竞态）。
_STOP = threading.Event()


def _on_signal(signum, _frame) -> None:
    _STOP.set()
    print(f"\n收到信号 {signum}，准备优雅退出…")


@dataclass
class LoopState:
    """落盘状态。**风控状态必须一起存**，否则重启就能绕过熔断。"""

    symbol: str = ""
    freq: str = ""
    last_bar_dt: str = ""
    target: float = 0.0
    pos: float = 0.0          # 本地持仓（dry 模式热启动必须靠它恢复）
    entry: float = 0.0        # 开仓均价（单笔止损的基准）
    # 累计已实现盈亏 / 手续费。**必须落盘** —— broker 是内存对象，不存这两个
    # 字段的话重启后 `equity()` 会退回 `capital`，历史盈亏凭空消失
    # （2026-11-06 实测：10/03–10/27 的约 49 USDT 就是这样丢的）。
    realized: float = 0.0
    fees_paid: float = 0.0
    n_ticks: int = 0
    n_orders: int = 0
    n_blocked: int = 0
    started_at: str = ""
    updated_at: str = ""
    last_price: float = 0.0
    risk: dict = field(default_factory=dict)
    stopped: bool = False
    stop_reason: str = ""

    @staticmethod
    def load(path: Path) -> "LoopState":
        if not path.exists():
            return LoopState()
        d = json.loads(path.read_text())
        return LoopState(**{k: v for k, v in d.items() if k in LoopState.__annotations__})

    def save(self, path: Path) -> None:
        self.updated_at = datetime.now().isoformat(timespec="seconds")
        path.write_text(json.dumps(self.__dict__, ensure_ascii=False, indent=2))


def _harden_state_dir(path: Path, strict: bool, log=print) -> None:
    """把状态目录收紧到 0700，并**回读校验**实际生效。

    状态文件含持仓、累计盈亏与风控阈值（`halted`）。目录是 0755 时，同机其他用户
    可直接改写 `loop_state.json` 解除熔断 —— 单向熔断一旦能被外部解除，风控就形同虚设。

    `chmod` 在 FAT/exFAT、部分 NFS/SMB、只读挂载、目录属主非本人时会**失败**，
    且失败不影响进程启动。只打一行日志就继续，会让「已加固」变成假象 ——
    所以必须用 `st_mode` 回读确认，而不是相信 `chmod` 没抛异常。

    **只校验 mode 位不够**：`--state` 指向他人预建的 0700 目录时，chmod 因 EPERM 失败、
    stat 却读到 0700，校验通过而目录实际由他人掌控。故同时校验目录类型与属主。

    `strict=True`（实盘发单模式）下任何一项不达标都拒绝启动：宁可停摆，也不要
    带着可被外部解除的熔断去下单。
    """
    problems: list[str] = []
    st = None
    try:
        path.chmod(0o700)
    except OSError as e:
        problems.append(f"chmod 失败（{e}）")
    try:
        st = path.stat()
    except OSError as e:
        problems.append(f"stat 失败（{e}）")

    if st is not None:
        if not S_ISDIR(st.st_mode):
            problems.append("不是目录")
        if st.st_uid != os.getuid():
            problems.append(f"属主 uid={st.st_uid}，当前进程 uid={os.getuid()}")
        mode = S_IMODE(st.st_mode)
        if mode & 0o077:
            problems.append(f"权限 {oct(mode)}（应为 0o700）")

    if problems:
        msg = (f"状态目录不可信（{path}）：{'；'.join(problems)}"
               f" —— 同机其他用户可改写 loop_state.json 解除熔断")
        if strict:
            raise RuntimeError(msg + "；实盘模式拒绝启动")
        log(f"⚠️  {msg}；dry 模式继续")



class LiveLoop:
    def __init__(self, args, log=print) -> None:
        self.args = args
        self.log = log
        self.freq, warn = resolve_freq(args.freq)
        if warn:
            log(f"⚠️  {warn}")
        self.interval, _ = to_ccxt_period(self.freq)
        self.step_sec = _FREQ_SECONDS[self.freq]
        self.symbol = args.symbol
        self.state_dir = Path(args.state)
        self.state_dir.mkdir(parents=True, exist_ok=True)
        _harden_state_dir(self.state_dir, strict=bool(args.confirm_orders), log=log)

        self.client = (BinanceFuturesDemoClient(args.creds) if args.market == "futures"
                       else BinanceDemoClient(args.creds))
        self.fut = args.market == "futures"

        self.state = LoopState.load(self.state_dir / "loop_state.json")
        self.trader: CzscTrader | None = None
        self.err_log = RateLimitedLog(min_interval_sec=60.0, log=log)
        self.sizing = None                      # `risk` 定仓时才非空，见 `_resolve_notional`
        self.notional = self._resolve_notional()
        self.broker = self._make_broker()
        self.risk = RiskManager(limits=RiskLimits(**{
            "max_drawdown_pct": args.max_drawdown,
            "max_loss_per_trade_pct": args.max_loss,
            "max_trades_per_day": args.max_trades_day,
            "max_notional_pct": args.max_notional_pct,
            "risk_pct": args.risk_pct,
            "daily_loss_cap_pct": args.daily_loss_cap,
            "degrade_after_losses": args.degrade_after_losses,
            "degrade_factor": args.degrade_factor,
            "take_profit_pct": args.take_profit,
            "breakeven_after_pct": args.breakeven_after,
            "trail_pct": args.trail,
            "fee_buffer_pct": args.fee_buffer,
            "reentry_cooldown_min": args.reentry_cooldown,
        }), initial_equity=self.args.equity, log=log)
        # 交易所侧兜底止损的倍率与最近一次同步的指纹（用于「只在变了才发请求」）
        self.backstop_mult = args.stop_backstop_mult
        self._protect_key: tuple | None = None
        self._protect_tick = 0

    # ------------------------------------------------------------------ #
    # 仓位规模：固定名义 vs 风险优先
    # ------------------------------------------------------------------ #
    def _resolve_notional(self) -> float:
        """决定用哪个名义规模。

        **默认 `fixed`** —— 因为回测就是固定名义口径，换成风险优先会破坏可比性。
        `risk` 模式按 `notional = 权益 × risk_pct / 止损%` 反推，
        好处是「一笔亏到止损」恒等于 `权益 × risk_pct`，与止损宽度无关。
        代价：仓位会比固定名义小得多（止损 5% / 风险 1% ⇒ 名义只有权益的 20%）。

        顺带把算出的 `Sizing` 存到 `self.sizing` —— 它的 `leverage` 是
        「强平安全杠杆」（`止损% × 杠杆 ≤ 0.9`），必须真的用上（见 `_effective_leverage`），
        否则止损与强平会撞在一起。
        """
        self.sizing = None
        if self.args.sizing == "fixed":
            return self.args.equity
        self.sizing = risk_first_notional(self.args.equity, self.args.risk_pct,
                                          self.args.max_loss / 100)
        self.log(f"📐 风险优先定仓：{self.sizing}")
        self.log(f"   名义 {self.args.equity:,.2f} → {self.sizing.notional:,.2f}"
                 f"（风险 {self.args.risk_pct}% / 止损 {self.args.max_loss}%"
                 f" ⇒ 名义 = 权益 × {self.args.risk_pct / self.args.max_loss:.3f}）")
        self.log(f"   杠杆 {self.sizing.leverage}×（止损 {self.args.max_loss}% × "
                 f"{self.sizing.leverage}× = "
                 f"{self.args.max_loss * self.sizing.leverage:.0f}% ≤ 90% ⇒ 止损先于强平）")
        self.log("   ⚠️ 与回测的固定名义口径**不可比**")
        return self.sizing.notional

    def _effective_leverage(self) -> int | None:
        """实际生效的杠杆。

        - `--leverage` 显式给了 ⇒ 用它的；
        - 否则 `risk` 定仓用算出的**强平安全杠杆**；
        - `fixed` 定仓返回 `None` ⇒ **不动账户设置**（与改动前行为一致）。
        """
        if self.args.leverage:
            return self.args.leverage
        return self.sizing.leverage if self.sizing else None

    # ------------------------------------------------------------------ #
    # 组装
    # ------------------------------------------------------------------ #
    def _make_broker(self):
        """⚠️ `capital` 传的是 `--equity`（**风控权益基准**），不是 `self.notional`。

        风险优先定仓下 `self.notional` 只是**单笔仓位规模**
        （`risk 1% / 止损 5%` ⇒ 只有权益的 1/5）。若拿它当权益基准：
          1. 日亏损上限被同比缩小 5 倍（`900 × 5% = 45` 而非 `4500 × 5% = 225`），
             槽位从 5 掉到 1；
          2. `max_notional_pct` 的闸退化成**恰好等于需求名义**（900 vs 900），
             手续费一扣就「名义超限」⇒ **交易一笔即永久停摆**（2026-10-04 实测）。
        固定名义下 `--equity == notional` ⇒ 行为与改动前完全一致。
        """
        dry = not self.args.confirm_orders
        if self.fut:
            return BinanceFuturesDemoBroker(self.symbol, self.args.creds,
                                            notional=self.notional, dry=dry,
                                            leverage=self._effective_leverage(),
                                            capital=self.args.equity)
        return BinanceDemoBroker(self.symbol, self.args.creds, notional=self.notional,
                                 dry=dry, capital=self.args.equity)

    def _fetch(self, n: int) -> list:
        return fetch_target_bars(self.client, self.symbol, self.freq, self.interval, n)

    # ------------------------------------------------------------------ #
    # 启动
    # ------------------------------------------------------------------ #
    def preflight(self) -> bool:
        """闸 0：启动前校验。**不通过就不启动**，别指望交易所替你拒绝。"""
        acct = self.client.account()
        if self.fut:
            avail = float(acct["availableBalance"])
            # `--leverage` 优先；risk 定仓用强平安全杠杆；fixed 则只读账户现值。
            lev = self._effective_leverage() or self._current_leverage()
        else:
            quote = self.broker.f.get("quoteAsset", "USDT")
            avail = float(next((b["free"] for b in acct.get("balances", [])
                                if b["asset"] == quote), 0.0))
            lev = 1
        self.log(f"账户：可用 {avail:,.2f} {self.broker.f.get('quoteAsset', 'USDT')}"
                 f"  杠杆 {lev}×")
        d = check_margin(self.notional, avail, lev, safety=self.args.margin_safety)
        if not d.allow:
            self.log(f"❌ 启动被拒：{d.reason}")
            return False
        self.log(f"✅ 保证金校验通过（名义 {self.notional:,.2f} ÷ {lev}× "
                 f"= 需 {self.notional / lev:,.2f} ≤ 可用 {avail:,.2f}）")

        # --- 闸 0b：止损必须抢在强平之前 ---
        # 2026-10-05 补：这条此前只在 `--sizing risk` 的定仓路径里算过，
        # 而 `fixed`（默认口径）**完全不校验** ⇒ 账户杠杆 20×（本账户默认值）
        # 配止损 5% ⇒ `5% × 20 = 100%` 保证金 ⇒ **强平先于止损，止损形同虚设**。
        # 必须硬拒启动：这种配置下所有风控都是纸面上的。
        ls = check_leverage_safety(self.args.max_loss, lev)
        if not ls.allow:
            self.log(f"❌ 启动被拒：{ls.reason}")
            self.log(f"   ⇒ 改用 `--leverage {int(0.9 / (self.args.max_loss / 100))}` "
                     f"（或更小），或放宽 `--max-loss`")
            return False
        self.log(f"✅ 止损先于强平校验通过（止损 {self.args.max_loss}% × {lev}× "
                 f"= {self.args.max_loss * lev:.0f}% ≤ 90%）")

        # --- 交易所侧兜底止损：启动时必须挂上 ---
        # 否则「服务在跑但重启过、兜底单被交易所清掉」这种情况无人察觉。
        if self.fut and self.backstop_mult > 0:
            extra = (self.backstop_mult - 1) * self.args.max_loss
            self.log(f"🛡 兜底止损：在**策略止损价**之外再宽 {extra:.2f}%"
                     f"（倍率 {self.backstop_mult}×、策略止损 {self.args.max_loss}%）"
                     f"；策略止损会随保本/移动止损上移，兜底单跟着一起移动")
        elif self.fut:
            self.log("⚠️ --stop-backstop-mult=0 ⇒ **不挂交易所侧兜底止损**："
                     "进程一停，持仓将完全没有保护")
        return True

    def _current_leverage(self) -> int:
        try:
            r = self.client._call("GET", "/fapi/v2/positionRisk",
                                  {"symbol": self.symbol}, signed=True)
            return int(r[0]["leverage"]) if r else 1
        except Exception:                                    # noqa: BLE001
            return 1

    def start(self) -> None:
        """冷启动（预热）或热启动（恢复快照）。"""
        snap = self.state_dir / "trader_state.bin"
        if self.args.resume and snap.exists():
            self.trader = CzscTrader.restore_state(snap.read_bytes())
            self.risk.restore(self.state.risk)
            # 先接回累计盈亏，再对齐持仓 —— `_align_local_to_exchange` 只改
            # `_pos`/`_entry`，不碰 realized/fees_paid，顺序反过来也不会被覆盖，
            # 但先恢复才能让下面那行日志报出接回来的真实数字。
            self.broker.realized = self.state.realized
            self.broker.fees_paid = self.state.fees_paid
            self.log(f"♻️  热启动：恢复状态快照（{snap.stat().st_size:,} bytes），"
                     f"last_bar={self.state.last_bar_dt or '—'}，"
                     f"熔断={'是' if self.risk.halted else '否'}")
            self.log(f"   累计已实现 {self.broker.realized:+,.4f}　"
                     f"累计手续费 {self.broker.fees_paid:,.4f}")
            self._align_local_to_exchange()
            return
        self.rebuild(reason="冷启动")

    def rebuild(self, reason: str) -> None:
        """全量重建状态机。预热**不下单**。"""
        self.log(f"🔄 重建信号状态（{reason}）：拉 {WARMUP_BARS + 5} 根 {self.freq} …")
        bars = self._fetch(WARMUP_BARS + 5)
        d = check_bars_continuity([b.dt for b in bars], self.step_sec)
        if not d.allow:
            raise RuntimeError(f"历史 K 线不连续，无法预热：{d.reason}")
        self.trader = build_trader(self.symbol, self.freq, self.freq,
                                   max_count=len(bars) + 10)
        for b in bars:
            self.trader.update(b)
        self.state.last_bar_dt = bars[-1].dt.isoformat(sep=" ")
        self.log(f"   预热 {len(bars)} 根，末根 {bars[-1].dt:%Y-%m-%d %H:%M} "
                 f"收 {bars[-1].close:,.2f}，目标仓位 {target_of(self.trader, self.freq):+.0f}")
        self._align_local_to_exchange()

    def _align_local_to_exchange(self) -> None:
        """把本地 `_pos` 对齐交易所真实持仓（**只读，不下单**）。

        真正的调仓交给 `tick()`，这样每一笔都过风控。预热阶段绝不交易。

        ⚠️ **dry 模式走另一条路**：dry 从不下单 ⇒ 交易所持仓恒为 0
        ⇒ 若也去 `sync_from_exchange`，本地仓位会被错误清零、连续性断裂。
        所以 dry 用落盘状态恢复，实盘才以交易所为准。
        """
        price = float(self.client.price(self.symbol))
        if self.broker.dry:
            self.broker.restore_local(self.state.pos, self.state.entry)
            self.log(f"   本地持仓从状态恢复（dry 模式）：{self.broker.position():+.4f}"
                     f"  开仓价 {self.state.entry:,.2f}")
            return
        pos = self.broker.sync_from_exchange(price)
        self.state.pos, self.state.entry = pos, self.broker.entry_price()
        self.log(f"   本地持仓已对齐交易所：{pos:+.4f}（归一化）"
                 f"  开仓价 {self.state.entry:,.2f}")

    # ------------------------------------------------------------------ #
    # 单次 tick
    # ------------------------------------------------------------------ #
    def tick(self) -> str:
        """一次轮询。返回本次动作的简述。

        ⚠️ **执行顺序是有讲究的**，分两层：

        1. **风控层（每轮都跑）** —— 熔断 / 当日亏损 / 单笔止损**只依赖
           「当前价 + 持仓 + 权益」**，与 K 线是否连续、信号是否推进**都无关**。
           把它们挂在「有新 K 线」的分支后面，等于**信号不变时就没有风控** ——
           实测后果：止损最迟晚一整个 K 线周期（120分钟 ⇒ **2 小时**）才触发，
           而且把轮询间隔从 1h 提到 5min 一点也改善不了。
        2. **信号层（只在有新 K 线时推进）** —— 缠论对 K 线缺口敏感，
           窗口不连续就**不推进状态机**（风控照跑）。

        另：**目标仓位必须在 `trader.update()` 之后读** ——
        否则调仓用的是上一根 K 线的信号，整整晚一根。
        """
        assert self.trader is not None
        now = datetime.now()
        self.state.n_ticks += 1

        bars = self._fetch(TICK_WINDOW)
        price = bars[-1].close
        # **每轮都告知 broker 最新价** —— `equity()` 靠它算浮动盈亏。
        # 若只在「有新 K 线」时 mark，那么首个 tick 无新 K 线时 `_last` 仍是 0，
        # `_floating()` 会拿价格 0 去算（实测把 4,454 算成 9,000）。
        self.broker.mark(price)

        # ================= 风控层：每轮都跑，不受 K 线闸约束 =================
        equity = self.broker.equity()

        # --- 闸 1：峰值回撤熔断 ---
        if not self.risk.on_equity(now, equity).allow:
            self._flatten(now, price, "熔断")
            return "halted"

        # --- 闸 5：当日亏损上限 ---
        # 这一步同时把「当日起始权益」基准定格在**当前权益**上（跨日首次调用时）。
        # 必须在这里调，不能只靠 `pre_trade` —— 后者只在有调仓时才触发；
        # 若当天第一件事就是止损平仓，基准会被 `on_close` 用 `peak_equity` 兜底，
        # 日亏损比例被系统性低估 ⇒ 门更松，方向是错的。
        dl = self.risk.check_daily_loss(now, equity)
        if not dl.allow:
            self.err_log("daily_loss", f"🚫 当日亏损上限已触发：{dl.reason}")

        # --- 闸 2：单笔止损 + 保本/移动止损 ---
        # ⚠️ 必须先 `plan_stops()` 再 `check_stop_loss()` —— 前者更新
        # 「持仓期间最有利价」并算出当前该生效的止损价，后者才用得上它。
        # 而且**每轮都要跑**：移动止损依赖盘中极值，挂在「新 K 线」分支后面
        # 等于每 2 小时才更新一次，极值全丢。
        pos_now = self.broker.position()
        entry_now = self.broker.entry_price()
        plan = self.risk.plan_stops(now, pos_now, entry_now, price)
        if not self.risk.check_stop_loss(now, pos_now, entry_now, price,
                                        stop_price=plan.stop_price).allow:
            self._flatten(now, price, f"止损（{plan.kind}）")
            return "stopped_out"

        # --- 闸 2c：固定止盈（默认关闭）---
        # ⚠️ 同样传 `plan.take_price`，与交易所侧止盈单**共用同一个价** ——
        # 否则进程内按百分比、交易所按挂单价，边界上两个价会互相打架。
        if not self.risk.check_take_profit(now, pos_now, entry_now, price,
                                           take_price=plan.take_price).allow:
            self._flatten(now, price, "止盈")
            return "took_profit"

        # --- 交易所侧兜底止损：**每轮都对账**（挂了没、价对不对）---
        # 放在风控层：即使本轮没有新 K 线、不调仓，兜底单也必须始终在位。
        self._sync_protection(price, plan)

        # ================= 信号层：只在有新 K 线时推进 =================
        # --- 闸：K 线连续性（缠论命门，缺口必须阻塞而非跳过）---
        d = check_bars_continuity([b.dt for b in bars], self.step_sec)
        if not d.allow:
            self.state.n_blocked += 1
            self.log(f"⛔ 阻塞：{d.reason}（不推进信号状态）")
            return "blocked"

        last = datetime.fromisoformat(self.state.last_bar_dt) if self.state.last_bar_dt else None

        # --- 停机太久，拉到的窗口已覆盖不到上次的位置 ⇒ 全量重建 ---
        if last is not None and last < bars[0].dt - timedelta(seconds=self.step_sec):
            self.state.n_blocked += 1
            self.log(f"⚠️ 停机期间丢了 K 线（last={last} < 窗口起点 {bars[0].dt}）⇒ 全量重建")
            self.rebuild(reason="窗口不足，无法增量续跑")
            return "rebuilt"

        new = [b for b in bars if last is None or b.dt > last]
        if new:
            for b in new:
                self.trader.update(b)
            self.state.last_bar_dt = bars[-1].dt.isoformat(sep=" ")
            self.log(f"📈 新 K 线 ×{len(new)}，末根 {bars[-1].dt:%Y-%m-%d %H:%M} "
                     f"收 {price:,.2f}  pos_changed={self.trader.pos_changed}")

        # 目标仓位与最新价**每轮都刷新**（否则「无新 K 线」的 tick 会让落盘状态停在旧值），
        # 且**必须在 `trader.update()` 之后** —— 否则读到的是上一根 K 线的信号。
        self.state.target = target_of(self.trader, self.freq)
        self.state.last_price = price

        # --- 无新 K 线：只做对账，不调仓 ---
        if not new:
            return self._reconcile(price, quiet=True)

        tgt = self.state.target

        # ⚠️ **判定用 `needs_rebalance()`，不要拿归一化仓位与整数目标比。**
        # `position()` 是归一化浮点，受 `stepSize` **截断**影响永远回不到整数
        # （实测满仓显示 0.9909）⇒ `tgt != position()` 恒为真。
        # `needs_rebalance()` 与 `rebalance()` **共用同一份净下单量口径**，
        # 两边不可能漂移；它还能顺带挡掉「名义不足 minNotional」的空转。
        if self.broker.needs_rebalance(tgt, price):
            # --- 闸 3/4/5/6：开仓前检查 ---
            # 名义上限的**基准不能直接用浮动权益**：固定名义下，首笔往返亏 8 bp
            # 就会让 equity 略低于 notional ⇒ 此后**每一笔**都被「名义超限」拒掉，
            # 循环等于停摆（实测：4500 − 3.6 = 4496.4 < 4500）。
            # 用 `max(equity, notional)` 兜住这个边界 —— 固定名义下本闸退化为
            # 恒真（规模是常数，本就无从"超限"），风险优先模式下才真正起作用。
            base = max(equity, self.notional) if self.args.sizing == "fixed" else equity
            dec = self.risk.pre_trade(now, base, abs(tgt) * self.notional)
            if not dec.allow:
                self.log(f"🚫 风控拒绝调仓（目标 {tgt:+.0f}）：{dec.reason}")
                # 拒绝也要落盘：`trader.update()` 已经推进了状态机，
                # 不落盘则重启会按旧的 last_bar 重放这些 K 线（且丢风控计数）。
                self._save_snapshot()
                return "rejected"

            # --- 重入冷却：**只拦开/加仓，平仓永远放行** ---
            # 止损离场后信号往往没变（缠论要等新 K 线才可能转向）
            # ⇒ 下一根立刻按同一信号重入 ⇒ 被同一个噪音再打一次。
            if tgt != 0:
                cd = self.risk.in_cooldown(now)
                if not cd.allow:
                    self.log(f"⏳ 风控拒绝开仓（目标 {tgt:+.0f}）：{cd.reason}")
                    self._save_snapshot()
                    return "cooldown"

            fills = self._rebalance(now, tgt, price)
            for f in fills:
                self.state.n_orders += 1
                self.risk.on_fill(now)
                self.log(f"   {'✅' if not self.broker.dry else '🧪'} {f.side} {f.qty:g} "
                         f"@ {f.price:,.2f}  fee={f.fee:,.4f}  权益={self.broker.equity():,.2f}")
            # 仓位变了 ⇒ 兜底保护单必须跟着重挂（数量/方向/价格都可能变了）
            if fills:
                self._sync_protection(price, force=True)
            self._save_snapshot()
            return "traded"

        # 仓位已在目标上 ⇒ 不调仓，但仍必须落盘：
        # `trader.update()` 推进了状态机、`last_bar_dt` 也前移了，
        # 而 `run()` 只在 `action != "idle"` 时保存 ⇒ 不显式保存就会丢这一根。
        self._save_snapshot()
        return self._reconcile(price, quiet=False)

    def _reconcile(self, price: float, quiet: bool) -> str:
        """对账：本地认为的持仓 vs 交易所真实持仓。

        ⚠️ **dry 模式不做对账**：dry 从不下单 ⇒ 交易所持仓恒为 0
        ⇒ 只要本地有仓位就必然「漂移」，是 100% 的误报，
        而误报会把真正的漏单告警淹掉（实盘系统 32 MB 日志事故的同型问题）。
        要验证对账本身，只能用 `--confirm-orders` 跑真实发单。
        """
        if self.broker.dry:
            if not quiet:
                self.log(f"   ↳ 无变化：目标 {self.state.target:+.0f}，"
                         f"持仓 {self.broker.position():+.4f}（dry 模式不对账）")
            return "idle"
        local = self.broker.position()
        real = self.broker.actual_position(price)
        if abs(local - real) > DRIFT_TOL:
            # 漂移会**每轮都发生**（一旦发生就是持续状态）⇒ 必须限流，
            # 否则 60s 轮询会把磁盘写满（实盘系统 32 MB 日志事故）。
            self.err_log("drift", f"⚠️ 对账漂移：本地 {local:+.4f} vs 交易所 {real:+.4f} "
                                  f"（差 {abs(local - real):.4f} > {DRIFT_TOL}）")
            return "drift"
        if not quiet:
            self.log(f"   ↳ 无变化：目标 {self.state.target:+.0f}，持仓 {real:+.4f}")
        return "idle"

    def _rebalance(self, now: datetime, target: float, price: float,
                   reason: str = "信号") -> list:
        """执行调仓，并把**平仓的已实现盈亏**喂给风控记账、写进交易流水。

        为什么不能无脑喂 `on_close`
        ---------------------------
        从空仓开新仓也会产生手续费，但那**不是一笔交易的结果**。
        若计进去，`consecutive_losses` 会被每次开仓误增，降档逻辑就废了
        （连亏 3 笔即降档 ⇒ 开 3 次仓就降档）。
        ⇒ 只在「调仓前有仓位、且调仓后仓位变了」时才记账。

        口径：`Δ(已实现盈亏 − 累计手续费)`。
        用「已实现权益」的增量而非毛盈亏，是因为**手续费必须计入当日亏损** ——
        taker 4 bp × 往返不是零头，漏掉会让日亏损上限系统性低估。

        ⚠️ 平仓**必须**走本方法。若绕过它直接 `broker.rebalance(now, 0, price)`，
        止损造成的亏损就进不了 `daily_loss` ⇒ **闸 5 永不触发**。

        `reason`（信号/止损/止盈/熔断）**只写进流水，不参与任何判定**。
        """
        pos_before = self.broker.position()
        entry_before = self.broker.entry_price()
        r0, f0 = self.broker.realized, self.broker.fees_paid
        fills = self.broker.rebalance(now, target, price)
        closed = pos_before != 0 and self.broker.position() != pos_before
        if closed and fills:
            pnl = (self.broker.realized - r0) - (self.broker.fees_paid - f0)
            self.risk.on_close(now, pnl)
            self.log(f"   📕 平仓已实现 {pnl:+,.4f}　连亏 {self.risk.consecutive_losses} 笔　"
                     f"当日亏损 {self.risk.daily_loss:,.2f}"
                     f"{'　🔻 已降档' if self.risk.degraded else ''}")
            self._journal(now, pos_before, entry_before, fills, pnl, reason)
        return fills

    def _journal(self, now: datetime, pos_before: float, entry_before: float,
                 fills: list, pnl: float, reason: str) -> None:
        """把一笔**已平仓**的交易追加到 `trades.jsonl`（一行一条）。

        口径与 `risk.on_close()` **完全一致** —— `pnl` 就是喂给它的那个数。
        若两边各算一套，复盘时「流水合计」与「风控记账」对不上，等于两份账。

        `qty` 由 `abs(pos_before) × 名义 ÷ 开仓价` 反推，**不是** `fills` 的量：
        多空翻转时一次下单的量是「平旧 + 开新」的**两倍**，用 fills 会记成 2 倍。
        `side` 记的是**被平掉那个仓的方向**（LONG/SHORT），不是平仓单的买卖方向 ——
        分方向统计胜率时才不用再倒推。
        """
        qty = (abs(pos_before) * self.notional / entry_before
               if entry_before else abs(pos_before))
        rec = {
            "ts": now.isoformat(sep=" ", timespec="seconds"),
            "side": "LONG" if pos_before > 0 else "SHORT",
            "qty": round(qty, 8),
            "price": fills[-1].price,
            "fee": round(sum(f.fee for f in fills), 6),
            "pnl": round(pnl, 6),
            "equity": round(self.broker.equity(), 4),
            "reason": reason,
        }
        try:
            with open(self.state_dir / JOURNAL_NAME, "a", encoding="utf-8") as fh:
                fh.write(json.dumps(rec, ensure_ascii=False) + "\n")
        except OSError as e:
            # 写盘失败绝不能拖垮交易循环，但**必须吼一声** ——
            # 否则会以为在记账、其实一行都没落。
            self.err_log("journal", f"⚠️ 交易流水写入失败：{e}")

    def _sync_protection(self, price: float, plan=None, force: bool = False) -> str:
        """同步交易所侧兜底保护单。

        **只在必要时真的发请求** —— 每轮无脑「撤了再挂」是 2~3 次签名调用/分钟
        （≈4300 次/天），既浪费配额又会在交易所侧留下频繁撤挂的痕迹。
        指纹 = (方向, 兜底止损价, 止盈价)；变了才重挂，另外每
        `PROTECT_EVERY` 轮强制自愈一次（防止本地以为挂着、其实被交易所清掉了）。
        ⚠️ 自愈本身也是**只读**的 —— 一致就一个请求都不发（见
        `live_runner.sync_protective_orders`）。撤单与挂单是两次独立请求，
        中间那段持仓无保护，不能拿它当自愈手段。

        兜底止损价 = **在策略止损之外再放宽** `(backstop_mult - 1) × max_loss%`，
        故意比策略止损宽：正常运行时进程内止损先触发，兜底单只是
        「进程死了」时的保险。

        ⚠️ **必须跟随策略止损，不能写死在入场价上**。策略止损会被
        保本/移动止损上移；若兜底仍按「入场价 ±7.5%」算，那么开了移动止损后
        进程一停，保护就退回固定位置 ⇒ **等于关机后移动止损白开**。
        （2026-10-08 修。此前 `plan` 只用来取 `take_price`，止损价被完全忽略。）
        """
        if not self.fut:
            return ""
        pos = self.broker.position()
        entry = self.broker.entry_price()
        strat = 0.0
        disabled = self.backstop_mult <= 0
        if disabled or pos == 0 or entry <= 0:
            stop = take = 0.0
            # ⚠️ `pos_arg` 一律给 0：让 broker 走「**撤单且不挂**」分支，
            # 不受 stop/take 残留值影响。关掉兜底时尤其要这样 ——
            # 必须先把可能残留的旧单撤干净，否则它会以旧价继续生效。
            pos_arg = 0.0
        else:
            sgn = 1 if pos > 0 else -1
            # 策略止损价：优先用 `plan_stops()` 的结果（可能已被保本/移动止损上移）；
            # 没有 plan 时（调仓路径 `force=True` 不传 plan）回退到初始止损。
            strat = float(getattr(plan, "stop_price", 0.0) or 0.0)
            if strat <= 0:
                strat = entry * (1 - sgn * self.args.max_loss / 100)
            extra = (self.backstop_mult - 1) * self.args.max_loss / 100
            stop = strat * (1 - sgn * extra)
            # 止盈价直接沿用策略层的止盈（若有）；没有就只挂止损
            take = float(getattr(plan, "take_price", 0.0) or 0.0)
            pos_arg = pos

        # ⚠️ 指纹里的价**先取整再比**：交易所只认 tick 对齐的价，
        # 未取整的尾数抖动（87,236.48 → 87,236.49）会让指纹变化而触发重挂，
        # 但挂上去的还是同一张单 ⇒ 纯属浪费配额。
        # 取整后同时用于指纹与下单，判定与执行共用同一份值。
        tick = float(getattr(self.broker, "f", {}).get("tickSize") or 0.0)
        stop, take = _round_step(stop, tick), _round_step(take, tick)
        key = (round(pos, 8), round(stop, 2), round(take, 2))
        # ⚠️ **先自增再判定**：`_protect_tick` 从 0 起、首次调用后为 1
        # ⇒ 自愈发生在第 30、60… **次调用**。
        # 若改成先判定，首轮 `tick == 0` 就 due，会与「首次必然要挂」重合，
        # 于是 60 轮只产生 2 次请求而不是 3 次。
        self._protect_tick += 1
        due = self._protect_tick % PROTECT_EVERY == 0
        if not force and key == self._protect_key and not due:
            return ""
        self._protect_key = key

        if disabled:
            # 明确的不设防，**不能静默** —— 否则事后没人知道兜底从没挂过。
            self.err_log("backstop_off",
                         "🛡 `--stop-backstop-mult=0` ⇒ 不挂交易所侧兜底止损："
                         "进程一停，持仓将**完全没有保护**（已撤掉可能残留的旧单）")

        msg = self.broker.sync_protective_orders(stop, take, pos_arg)
        if not msg:
            return ""
        if msg.startswith("❌"):
            # 挂不上兜底单 = 持仓裸奔。必须告警，但断网时会每轮都失败 ⇒ 限流。
            self.err_log("protect_fail", f"🛡 {msg}")
        elif disabled or msg == "dry":
            pass        # 关闭态已在上面告警过，别再打「已挂…」这类会误导的日志
        else:
            self.log(f"🛡 兜底保护单：{msg}"
                     f"（策略止损[{getattr(plan, 'kind', '初始')}] "
                     f"{strat:,.2f} ⇒ 兜底再宽 "
                     f"{(self.backstop_mult - 1) * self.args.max_loss:.2f}%）")
        return msg

    def _flatten(self, now: datetime, price: float, why: str) -> None:
        """平仓。**平仓永远放行**，不受日交易次数与名义上限约束。

        ⚠️ 平仓前**必须先从交易所同步真实持仓**（实盘路径）。
        否则：交易所侧兜底止损已经先成交的话，本地还以为有仓，
        于是再发一张「平仓」单 —— 而那张单在已经空仓的账户上会
        **开出反向新仓**（以为在平仓，实际在开仓）。
        """
        if not self.broker.dry:
            self.broker.sync_from_exchange(price)
        pos = self.broker.position()
        if pos == 0:
            self.log(f"   （{why} 触发，但已空仓 —— 可能是交易所侧兜底单先成交）")
            self._sync_protection(price, force=True)
            self._save_snapshot()
            return
        self.log(f"🧯 {why} → 平掉 {pos:+.4f}")
        for f in self._rebalance(now, 0.0, price, reason=why):
            self.state.n_orders += 1
            self.log(f"   {f.side} {f.qty:g} @ {f.price:,.2f}  fee={f.fee:,.4f}")
        # 已空仓 ⇒ 兜底单必须撤掉（留着会在下次触发时撞 -4045，且语义已失效）
        self._sync_protection(price, force=True)
        self._save_snapshot()

    def _save_snapshot(self) -> None:
        assert self.trader is not None
        (self.state_dir / "trader_state.bin").write_bytes(self.trader.dump_state())
        self.state.pos = self.broker.position()
        self.state.entry = self.broker.entry_price()
        self.state.realized = self.broker.realized
        self.state.fees_paid = self.broker.fees_paid
        self.state.risk = self.risk.dump()
        self.state.save(self.state_dir / "loop_state.json")

    # ------------------------------------------------------------------ #
    # 主循环
    # ------------------------------------------------------------------ #
    def run(self) -> int:
        if not self.preflight():
            return 2
        self.start()
        # ★ 启动即落盘一次：`dump()` 里的 `limits` 是**生效配置的副本**，
        # 若等到下一根 K 线才写，`loop_state.json` 会滞后最多一个周期
        # （120分钟 ⇒ 2 小时）——期间按 state 审计会读到**旧的**阈值，
        # 误以为改 plist 没生效。属于「日志会骗人」的同一类问题。
        self._save_snapshot()

        if self.risk.halted:
            self.log(f"🛑 恢复的熔断状态仍然有效：{self.risk.halt_reason}")
            self.log("   需人工确认后删除 loop_state.json 里的 halted 才可恢复交易。")
            return 3

        self.state.symbol = self.symbol
        self.state.freq = self.freq
        self.state.started_at = self.state.started_at or datetime.now().isoformat(timespec="seconds")
        self._save_snapshot()

        self.log(f"\n{'=' * 62}\n常驻轮询启动：{self.symbol} {self.freq}  "
                 f"间隔 {self.args.poll}s  "
                 f"模式={'⚠️ 真实发单' if self.args.confirm_orders else 'dry（本地模拟）'}\n"
                 f"{'=' * 62}")
        if self.broker.dry:
            self.log("ℹ️  dry 模式：不对账交易所持仓（dry 从不下单，比对必然误报）")

        n = 0
        while not _STOP.is_set():
            n += 1
            try:
                action = self.tick()
            except Exception as e:                            # noqa: BLE001
                # 限流：断网时每轮都会抛，60s 一条足够，且不能把真问题淹掉。
                self.err_log("tick_error",
                             f"⚠️ tick 异常（继续运行）：{type(e).__name__}: {e}")
                action = "error"
            if action not in ("idle",):
                self._save_snapshot()
            if n % 20 == 0:
                self.log(f"💓 心跳 #{n}  目标 {self.state.target:+.0f}  "
                         f"持仓 {self.broker.position():+.4f}  "
                         f"权益 {self.broker.equity():,.2f}  "
                         f"当日亏损 {self.risk.daily_loss:,.2f}/"
                         f"{self.risk.daily_start_equity * self.risk.limits.daily_loss_cap_pct / 100:,.2f}  "
                         f"连亏 {self.risk.consecutive_losses}"
                         f"{'（降档中）' if self.risk.degraded else ''}  "
                         f"熔断={'是' if self.risk.halted else '否'}")
            if self.risk.halted:
                self.state.stopped = True
                self.state.stop_reason = self.risk.halt_reason
                self._save_snapshot()
                self.log("🛑 熔断，进程退出。修复后需人工清理 halted 再启动。")
                return 4
            if self.args.max_ticks and n >= self.args.max_ticks:
                self.log(f"已达 --max-ticks {self.args.max_ticks}，退出")
                break
            if self.args.once:
                break
            # `Event.wait` 而不是 `time.sleep`：SIGTERM 能立刻打断休眠，
            # 让 bootout 在毫秒级完成，不必等满 20 秒被 SIGKILL。
            _STOP.wait(self.args.poll)

        self._save_snapshot()
        self.log(f"\n退出。tick {self.state.n_ticks} 次，下单 {self.state.n_orders} 笔，"
                 f"阻塞 {self.state.n_blocked} 次，权益 {self.broker.equity():,.2f}")
        self.log(f"状态已落盘：{self.state_dir}/")
        return 0


def main() -> None:
    ap = argparse.ArgumentParser(description="缠论策略常驻轮询运行器（受风控管辖）")
    ap.add_argument("--symbol", default="BTCUSDT")
    ap.add_argument("--freq", default="120分钟")
    ap.add_argument("--market", choices=["futures", "spot"], default="futures")
    ap.add_argument("--creds", default=str(DEFAULT_CREDS))
    ap.add_argument("--equity", type=float, default=4_500.0,
                    help="固定名义本金（默认 4500；**务必 ≤ 可用余额 × 杠杆**）")
    ap.add_argument("--leverage", type=int, default=None,
                    help="不传则不改动账户设置（也不校验实际杠杆，只读）")
    ap.add_argument("--poll", type=int, default=60, help="轮询间隔秒（默认 60）")
    ap.add_argument("--state", default="./live_state")
    ap.add_argument("--resume", action="store_true", help="从状态快照热启动")
    ap.add_argument("--once", action="store_true", help="只跑一次 tick 就退出（测试用）")
    ap.add_argument("--max-ticks", type=int, default=0)
    ap.add_argument("--confirm-orders", action="store_true",
                    help="⚠️ 真的发单到模拟盘；不加则只读交易所、下单在本地模拟")
    ap.add_argument("--margin-safety", type=float, default=1.0,
                    help="保证金校验留的缓冲（<1 更保守）")
    ap.add_argument("--max-drawdown", type=float, default=20.0,
                    help="回撤熔断阈值 %%（峰值口径，默认 20）")
    ap.add_argument("--max-loss", type=float, default=5.0,
                    help="单笔止损阈值 %%（相对名义，默认 5）")
    ap.add_argument("--max-trades-day", type=int, default=12)
    ap.add_argument("--max-notional-pct", type=float, default=100.0)
    # --- 借鉴实盘系统（`trading_bot/autotrade.py` 的 RISK_MODELS）---
    ap.add_argument("--sizing", choices=["fixed", "risk"], default="fixed",
                    help="定仓口径。fixed = 固定名义（与回测可比，默认）；"
                         "risk = 风险优先（名义 = 权益 × risk_pct ÷ 止损比例，"
                         "与回测口径不可比）")
    ap.add_argument("--risk-pct", type=float, default=1.0,
                    help="（risk 定仓）每笔到止损的风险占权益的比例，1.0 即百分之一")
    ap.add_argument("--daily-loss-cap", type=float, default=5.0,
                    help="当日亏损上限（默认 5.0）。与 --risk-pct 是**一对**，"
                         "不可独立调：槽位数 = floor(cap ÷ risk_pct)")
    ap.add_argument("--degrade-after-losses", type=int, default=3,
                    help="连亏达此笔数即降档（默认 3）")
    ap.add_argument("--degrade-factor", type=float, default=0.5,
                    help="降档后的风险倍数（默认 0.5）")
    # --- 止盈 / 保本 / 移动止损（⚠️ 默认全关，会偏离回测口径）---
    ap.add_argument("--take-profit", type=float, default=0.0,
                    help="固定止盈 %%（默认 0 = 关闭）。⚠️ 会封顶上行，"
                         "与「持有到反向信号」的策略语义冲突，开之前请重跑回测")
    ap.add_argument("--breakeven-after", type=float, default=0.0,
                    help="浮盈达此 %% 后把止损抬到开仓价+手续费（默认 0 = 关闭）。"
                         "三个增强里对策略伤害最小，但会造成「被打掉→立刻重入」"
                         "的反复进出，建议配 --reentry-cooldown")
    ap.add_argument("--trail", type=float, default=0.0,
                    help="移动止损：从最有利价回撤此 %% 离场（默认 0 = 关闭）")
    ap.add_argument("--fee-buffer", type=float, default=0.12,
                    help="保本价覆盖的往返成本 %%（默认 0.12 = 手续费 8bp + 滑点余量）")
    ap.add_argument("--reentry-cooldown", type=float, default=0.0,
                    help="止损/止盈离场后 N 分钟内不再开新仓（默认 0 = 关闭）。"
                         "防止「离场了但信号没变 ⇒ 下一根立刻重入」")
    # --- 交易所侧兜底止损 ---
    ap.add_argument("--stop-backstop-mult", type=float, default=1.5,
                    help="交易所侧兜底止损 = 策略止损 × 此倍率（默认 1.5）。"
                         "⚠️ 必须 > 1：与策略止损同价会抢跑。设 0 则完全不挂兜底单")
    args = ap.parse_args()

    signal.signal(signal.SIGINT, _on_signal)
    signal.signal(signal.SIGTERM, _on_signal)

    # ⚠️ `LiveLoop.__init__` 里的 `_make_broker()` 要先联网拉 `exchangeInfo`，
    # 所以**冷启动时 VPN 没开**会在 `preflight()` 之前就抛。这条路径以前落在
    # try 之外 ⇒ 一整页 traceback（退出码同为 1，但看不出「是网络问题、会重试」）。
    # 两个交易所异常类都是 `RuntimeError` 子类，必须排在 `RuntimeError` **之前**。
    try:
        loop = LiveLoop(args)
        code = loop.run()
    except (BinanceDemoError, BinanceFuturesError) as e:
        print(f"❌ 连接交易所失败：{e}")
        print("   ⇒ 退出码 1，launchd 每 10 分钟自动重试一次；"
              "VPN 恢复后也可手动 kickstart 立即拉起。")
        raise SystemExit(1)
    except RuntimeError as e:
        print(f"❌ {e}")
        raise SystemExit(1)
    raise SystemExit(code)


if __name__ == "__main__":
    main()

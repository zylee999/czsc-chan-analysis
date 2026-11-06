#!/usr/bin/env python3
"""模拟盘一键自检 —— 开机后跑一次，判断「是否真的在跑、有没有保护」。

检查五件事：
  1. launchd 服务：loaded / running / 是否被 disable
  2. 交易所：持仓、入场价、浮盈
  3. **保护覆盖**：有持仓时交易所侧是否挂着兜底条件单（最关键的一项）
  4. state 文件新鲜度：进程是否卡死
  5. 日志尾部：最近的异常计数

用法（注意清掉 PYTHONPATH，否则沙箱 shim 会干扰）：
    env -u PYTHONPATH /usr/local/bin/python3 check_live_status.py
    env -u PYTHONPATH /usr/local/bin/python3 check_live_status.py --symbol BTCUSDT

退出码：0 = 全部正常；1 = 有需要处理的问题。
"""
from __future__ import annotations

import argparse
import os
import plistlib
import subprocess
import sys
import time
from pathlib import Path

SCRIPT_DIR = Path(__file__).resolve().parent
sys.path.insert(0, str(SCRIPT_DIR))

PLIST = Path.home() / "Library" / "LaunchAgents" / "com.czsc.paper-loop.plist"
STATE_DIR = SCRIPT_DIR.parent / "state" / "btc_paper"
LOG_OUT = Path("/tmp/czsc_paper.out")

OK, WARN, BAD = "✅", "⚠️ ", "❌"
problems: list[str] = []


def line(mark: str, text: str) -> None:
    print(f"  {mark} {text}")


def run(cmd: list[str]) -> str:
    try:
        p = subprocess.run(cmd, capture_output=True, text=True, timeout=15)
        return (p.stdout or "") + (p.stderr or "")
    except Exception as e:  # noqa: BLE001
        return f"<{type(e).__name__}: {e}>"


# ----------------------------------------------------------------------
# 1. launchd
# ----------------------------------------------------------------------
def check_launchd() -> bool:
    print("【1】launchd 服务")
    if not PLIST.exists():
        line(BAD, f"plist 不存在：{PLIST}")
        problems.append("plist 缺失")
        return False

    pl = plistlib.loads(PLIST.read_bytes())
    label = pl.get("Label", "com.czsc.paper-loop")
    line(OK, f"plist 可解析：Label={label}  RunAtLoad={pl.get('RunAtLoad')}  "
             f"KeepAlive={pl.get('KeepAlive')}")

    uid = os.getuid()
    out = run(["launchctl", "print", f"gui/{uid}/{label}"])
    if "Could not find service" in out or "Bad request" in out:
        line(BAD, f"服务未加载（gui/{uid}/{label}）")
        line("  ", f"→ 修复：launchctl bootstrap gui/{uid} {PLIST}")
        problems.append("服务未加载")
        return False

    state = next((l.split("=")[1].strip() for l in out.splitlines()
                  if l.strip().startswith("state =")), "?")
    pid = next((l.split("=")[1].strip() for l in out.splitlines()
                if l.strip().startswith("pid =")), "-")
    runs = next((l.split("=")[1].strip() for l in out.splitlines()
                 if l.strip().startswith("runs =")), "-")
    last_exit = next((l.split("=")[1].strip() for l in out.splitlines()
                      if "last exit code" in l), "-")
    if state == "running":
        line(OK, f"state=running  pid={pid}  runs={runs}  last_exit={last_exit}")
    else:
        line(BAD, f"state={state}（不是 running）  runs={runs}  last_exit={last_exit}")
        problems.append(f"服务 state={state}")

    dis = run(["launchctl", "print-disabled", f"gui/{uid}"])
    if f'"{label}" => true' in dis or f"{label} => true" in dis:
        line(BAD, f"{label} 处于 disabled —— **重启后也不会自动拉起**")
        line("  ", f"→ 修复：launchctl enable gui/{uid}/{label}")
        problems.append("服务被 disable")
    else:
        line(OK, "未被 disable（开机登录会自动拉起）")
    return state == "running"


# ----------------------------------------------------------------------
# 2/3. 交易所
# ----------------------------------------------------------------------
def check_exchange(symbol: str) -> None:
    print("【2】交易所（U 本位合约 Demo）")
    try:
        from binance_futures_demo import BinanceFuturesDemoClient
    except Exception as e:  # noqa: BLE001
        line(BAD, f"无法导入客户端：{type(e).__name__}: {e}")
        problems.append("客户端导入失败")
        return

    try:
        c = BinanceFuturesDemoClient()
        px = c.price(symbol)
        amt = c.position_amt(symbol)
        entry = c.entry_price(symbol)
        oo = c.open_orders(symbol)
        ao = c.open_algo_orders(symbol)
    except Exception as e:  # noqa: BLE001
        line(BAD, f"查询失败（VPN 没开？）：{type(e).__name__}: {e}")
        problems.append("交易所查询失败")
        return

    line(OK, f"最新价 = {px:,.2f}")
    if amt == 0:
        line(OK, f"持仓 = 0（空仓）")
    else:
        upnl = (px - entry) * amt
        side = "多" if amt > 0 else "空"
        line(OK, f"持仓 = {amt:g} BTC（{side}）  入场 = {entry:,.2f}  "
                 f"浮动盈亏 ≈ {upnl:+,.2f} USDT")
    line(OK, f"普通挂单 = {len(oo)} 张")

    print("【3】交易所侧保护（最关键）")
    if amt == 0:
        if ao:
            line(WARN, f"已空仓，但仍有 {len(ao)} 张残留条件单（应被撤掉）")
            problems.append("空仓残留条件单")
        else:
            line(OK, "空仓且无条件单 —— 一致")
        return

    if not ao:
        line(BAD, "**有持仓但交易所侧没有任何条件单 —— 持仓裸奔**")
        line("  ", "→ 若本机进程也停了，将完全失去保护。请立即重启服务。")
        problems.append("持仓裸奔（无兜底单）")
        return

    for o in ao:
        t = o.get("orderType", "?")
        trig = float(o.get("triggerPrice") or 0)
        cp = o.get("closePosition")
        qty = o.get("quantity")
        st = o.get("algoStatus")
        mark = OK if (st == "NEW" and str(cp).lower() == "true") else WARN
        line(mark, f"{t} trigger={trig:,.2f} closePosition={cp} qty={qty} "
                   f"status={st} algoId={o.get('algoId')}")
        if str(cp).lower() == "true":
            line("  ", "→ closePosition=true = 全平语义，自动跟随仓位变化 ✓")
        else:
            line("  ", "→ 非 closePosition：**仓位变化后可能留下残量**，需留意")
            problems.append("条件单不是 closePosition 语义")

    # 兜底应比「策略止损」更宽，否则正常运行时两张单会抢跑
    if ao and amt:
        wide = min(abs(float(o.get("triggerPrice") or 0) - entry) / entry
                   for o in ao if o.get("orderType") == "STOP_MARKET")
        line("  ", f"兜底距入场 {wide * 100:.2f}%（策略止损是 in-process，"
                   f"兜底必须更宽才不抢跑）")


# ----------------------------------------------------------------------
# 4. state 新鲜度
# ----------------------------------------------------------------------
def check_state() -> None:
    print("【4】状态文件")
    if not STATE_DIR.exists():
        line(BAD, f"state 目录不存在：{STATE_DIR}")
        problems.append("state 目录缺失")
        return
    for name in ("loop_state.json", "trader_state.bin"):
        f = STATE_DIR / name
        if not f.exists():
            line(BAD, f"{name} 缺失")
            problems.append(f"{name} 缺失")
            continue
        age = time.time() - f.stat().st_mtime
        mins = age / 60
        # 只在「有动作」时落盘 ⇒ 空闲时旧是正常的；>2h 才提示
        mark = OK if mins < 120 else WARN
        line(mark, f"{name}  {f.stat().st_size:,} bytes  最后写入 {mins:.0f} 分钟前")
        if mins >= 120:
            problems.append(f"{name} 超过 2 小时未更新")


# ----------------------------------------------------------------------
# 5. 日志
# ----------------------------------------------------------------------
def check_log() -> None:
    print("【5】运行日志")
    if not LOG_OUT.exists():
        line(WARN, f"日志不存在：{LOG_OUT}")
        return
    age = (time.time() - LOG_OUT.stat().st_mtime) / 60
    mark = OK if age < 5 else WARN
    line(mark, f"{LOG_OUT}  最后写入 {age:.1f} 分钟前")
    if age >= 5:
        problems.append("日志超过 5 分钟未更新（进程可能卡住）")

    try:
        tail = LOG_OUT.read_text(errors="replace").splitlines()[-40:]
    except Exception as e:  # noqa: BLE001
        line(WARN, f"读取失败：{e}")
        return
    errs = [l for l in tail if "异常" in l or "错误" in l or "❌" in l]
    if errs:
        line(WARN, f"最近 40 行里有 {len(errs)} 条异常（网络抖动通常可自愈）")
        for l in errs[-3:]:
            line("  ", l.strip()[:110])
    else:
        line(OK, "最近 40 行无异常")
    for l in tail[-3:]:
        line("  ", l.strip()[:110])


def main() -> int:
    ap = argparse.ArgumentParser(description="模拟盘一键自检（只读）")
    ap.add_argument("--symbol", default="BTCUSDT")
    a = ap.parse_args()

    print("=" * 68)
    print(f"模拟盘自检  {time.strftime('%Y-%m-%d %H:%M:%S')}   symbol={a.symbol}")
    print("=" * 68)
    check_launchd()
    check_exchange(a.symbol)
    check_state()
    check_log()

    print("=" * 68)
    if problems:
        print(f"{BAD} 发现 {len(problems)} 个问题：")
        for p in problems:
            print(f"     · {p}")
        print("\n常用修复：")
        print(f"     launchctl kickstart -k gui/$(id -u)/com.czsc.paper-loop   "
              f"# 重启服务（加载新代码 / 重挂兜底）")
        return 1
    print(f"{OK} 全部正常 —— 服务在跑、持仓有保护、状态在更新。")
    return 0


if __name__ == "__main__":
    sys.exit(main())

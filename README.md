# czsc-chan-analysis

基于 [czsc](https://github.com/waditu/czsc)（缠中说禅技术分析库）的**无人值守模拟盘量化交易系统**，跑在 Binance U 本位合约 Demo（模拟盘）上。

信号来自缠论结构（120 分钟周期），执行层是风险优先定仓，风控层补齐了 czsc 本身不提供的回撤熔断、当日亏损上限与连亏降档。

> **这不是实盘系统。** 目标交易所是 `demo.binance.com` 模拟盘，无真实资金。策略未经统计显著性检验，不构成任何投资建议。

---

## 它做什么

```
   Binance Demo API
          │
          │  120 分钟 K 线
          ▼
   ┌──────────────┐     ┌──────────────┐     ┌──────────────┐
   │  CzscTrader  │────▶│    Risk      │────▶│  Broker      │
   │  缠论状态机   │ 信号 │  风控闸门     │ 放行 │  下单/保护单  │
   └──────────────┘     └──────────────┘     └──────────────┘
          │                    │                     │
          │  trader_state.bin  │  loop_state.json    │  STOP_MARKET
          ▼                    ▼                     ▼
      重启热启动          熔断/连亏/累计盈亏        交易所侧兜底
```

每 60 秒一次 tick，每根 120 分钟 K 线收盘后重新计算信号并调仓。

---

## 快速开始

### 依赖

| 项 | 要求 |
|---|---|
| Python | 3.11（本项目在 `/usr/local/bin/python3` 3.11.6 上验证） |
| czsc | `1.0.1`（Rust 扩展版，API 与 0.x 教程**不兼容**） |
| 其他 | 标准库即可；回测与实盘链路均不依赖第三方 HTTP 库 |

```bash
pip install czsc==1.0.1
```

### 凭证

凭证**不在仓库内**，需单独放置（建议 `0600`）：

```json
{
  "api_key": "...",
  "api_secret": "...",
  "base_url": "https://demo-api.binance.com",
  "futures_base_url": "https://demo-fapi.binance.com"
}
```

默认路径 `~/.workbuddy-ai/secrets/binance-demo.json`，可用 `--creds` 覆盖。
`base_url` / `futures_base_url` **必须是 https**，否则客户端在构造期直接报错（防止 API key 与签名明文出网）。

### 三步验证

```bash
cd ~/.workbuddy-ai/skills/czsc-chan-analysis

# 1) 只读交易所 + 本地模拟下单，不碰真实挂单
python3 scripts/live_loop.py --once

# 2) 常驻 dry 模式（同样不发单），观察 10 分钟
python3 scripts/live_loop.py --poll 60

# 3) 真实发单到模拟盘
python3 scripts/live_loop.py --confirm-orders --poll 60
```

> **安全铁律**：绝不用带 `--confirm-orders` 的命令去「测试某个分支是否可达」。它会真的连交易所并按当前信号调仓。要测逻辑请用 `--once` 加假凭证，或直接跑单元测试。

### 生产参数（launchd 实际在跑的配置）

```bash
python3 scripts/live_loop.py \
  --symbol BTCUSDT --freq 120分钟 \
  --equity 4500 --sizing risk \
  --state ./state/btc_paper --resume \
  --confirm-orders --poll 60 \
  --trail 0 --max-drawdown 8
```

---

## 关键参数

### 定仓

| 参数 | 默认 | 说明 |
|---|---|---|
| `--sizing` | `fixed` | `fixed` = 名义等于 `--equity`；`risk` = 按止损距离反推名义 |
| `--equity` | 4500 | 名义本金基准 |
| `--risk-pct` | 1.0 | （`risk` 模式）每笔到止损亏掉的权益百分比 |
| `--max-loss` | 5.0 | 单笔止损宽度（%） |

`risk` 模式的算术结果：`名义 = 权益 × risk_pct ÷ 止损%`，即 `4500 × 1% ÷ 5% = 900`，**实际只用了 20% 的资金**。想让资金利用率更高，要么提高 `--risk-pct`，要么收窄 `--max-loss`。

### 风控闸门

| 参数 | 默认 | 作用 |
|---|---|---|
| `--max-drawdown` | 20 | 峰值回撤熔断（生产用 8） |
| `--daily-loss-cap` | 5.0 | 当日亏损上限（% 权益） |
| `--max-trades-day` | 12 | 当日最大开仓次数 |
| `--degrade-after-losses` | 3 | 连亏 N 笔降档 |
| `--degrade-factor` | 0.5 | 降档后风险倍数 |

`--max-drawdown` 必须与定仓口径匹配：`fixed` 下名义=权益，20% 回撤 ≈ 4 笔止损，有效；`risk` 下名义=权益/5，20% 回撤需要连续 20 笔满额止损，而名义全损恰好也是 20%，**该闸永远不可能触发**。因此生产改 8%。

### 离场增强（默认全关）

| 参数 | 默认 | 结论 |
|---|---|---|
| `--trail` | 0 | **已关闭**。回测证明净负面，见下 |
| `--take-profit` | 0 | 关闭。会封顶上行 |
| `--breakeven-after` | 0 | 关闭 |
| `--reentry-cooldown` | 0 | 关闭 |
| `--stop-backstop-mult` | 1.5 | 交易所兜底止损 = 策略止损 × 1.5 |

**移动止损为什么关掉**：`scripts/backtest_risk.py` 在 3 个标的 × 3 种采样口径（2025-09-30 至 2026-09-30，120 分钟）上测试：

| 采样口径 | 收益变化 |
|---|---|
| `close` | −0.24pp（采样伪影，不可信） |
| `ohlc` 先高后低 | −15.09pp |
| `ohlc` 先低后高 | −24.20pp |

宽度 5/8/10/15% 扫描下拖累单调收敛——宽到不伤收益时触发次数已是 0 到 2 次。**本策略没有可用的移动止损档位**。机制上：均盈被砍（趋势中的正常回撤被打掉）、亏损笔数上升（提前离场后信号未变，下一根按同一信号重入），且浮盈需大于 5.26% 止损价才高于开仓价，浮盈不足时它是在亏损位上离场。

---

## 状态与持久化

| 文件 | 内容 | 丢失后果 |
|---|---|---|
| `trader_state.bin` | czsc 状态机快照（MessagePack + 版本号校验） | 冷启动重建，K 线进度归零 |
| `loop_state.json` | 持仓、开仓价、累计已实现盈亏、手续费、风控状态 | 权益退回初始值，历史收益在账本上消失 |
| `trades.jsonl` | 逐笔平仓流水 | 无法做长期归因 |

三者都在 `--state` 目录下，**不在版本控制内**。迁移机器时需手工拷贝整个目录，否则策略会冷启动、累计盈亏归零。

`--state` 目录在启动时被收紧到 `0700` 并回读校验：权限不达标时，`--confirm-orders` 模式**拒绝启动**（避免带着可被同机其他用户改写、进而解除熔断的状态文件去下单），dry 模式仅告警。

---

## 运维

### launchd 常驻（macOS）

`~/Library/LaunchAgents/com.czsc.paper-loop.plist`：

| 键 | 值 | 含义 |
|---|---|---|
| `RunAtLoad` | true | 登录即启动，**关机重启后无需手动干预** |
| `KeepAlive.SuccessfulExit` | false | 非零退出时重启 |
| `ThrottleInterval` | 600 | 重启间隔 10 分钟 |
| `StandardOutPath` | `/tmp/czsc_paper.out` | 日志 |

```bash
launchctl bootstrap gui/$(id -u) ~/Library/LaunchAgents/com.czsc.paper-loop.plist
launchctl print gui/$(id -u)/com.czsc.paper-loop | head -12
launchctl bootout gui/$(id -u)/com.czsc.paper-loop
```

已知问题：`bootout` 紧跟 `bootstrap` 会返回 `Bootstrap failed: 5: Input/output error`，这是 launchd 的竞态，等 2–3 分钟单独重试即可。改完 plist 要用 `bootout` + `bootstrap`（`kickstart` 复用缓存定义，不重读 plist）。

### 一键自检

```bash
python3 scripts/check_live_status.py
```

检查服务状态、交易所持仓、保护单是否在位、状态文件新鲜度、日志尾部。退出码 `0` = 正常，`1` = 有问题。**开机后先跑这个**。

### 日志

```bash
tail -f /tmp/czsc_paper.out
```

每 20 分钟一条心跳，含当前权益、持仓、保护单状态。

日志含权益与持仓，**必须保持 0600**：plist 里设了 `Umask 077`，但只在下次加载时生效，已有文件需手工 `chmod 600`。否则默认 0644 会让同机其他用户读到全部盈亏，等于旁路了 `state/` 目录的 0700 加固。

---

## 测试

```bash
env -u PYTHONPATH /usr/local/bin/python3 -m pytest tests/ -q
# 281 passed
```

| 文件 | 覆盖 |
|---|---|
| `test_crypto_adapter.py` | 周期映射、DataFrame 转换、边界 |
| `test_live_loop.py` | tick 顺序、平仓记账、止损语义、持久化、权限校验 |
| `test_live_runner.py` | 下单精度、保护单、客户端传输层 |
| `test_risk.py` | 熔断、连亏降档、日亏损闸 |

`env -u PYTHONPATH` 是必要的：本机某些环境的 `sitecustomize` 会拦截 `os.makedirs` 并丢失 errno，导致 pytest 建临时目录时误报 `EEXIST`。

---

## 工具脚本

| 脚本 | 用途 |
|---|---|
| `live_loop.py` | 常驻主循环，无人值守运行器 |
| `live_runner.py` | 策略执行器 + broker 抽象（`DryRunBroker` / `BinanceFuturesDemoBroker`） |
| `risk.py` | 风控层 |
| `check_live_status.py` | 一键自检 |
| `backtest_risk.py` | 带风控层的 CSV 回放回测（支持 `--trail` / `--sizing` / `--ticks ohlc`） |
| `live_parity_test.py` | 上线前一致性检验：回测与实盘路径是否等价 |
| `live_loop_parity.py` | `tick()` 交易序列对账 |
| `fee_sensitivity.py` | 手续费敏感性：5bp 假设换成实际费率后结论是否成立 |
| `funding_cost.py` | 资金费率成本（回测里没算过的一项） |
| `cross_asset_validation.py` | 跨标的一致性验证：正期望是策略性质还是单标的偶然 |
| `smoke_order.py` | 最小额实单冒烟：下单 → 成交 → 持仓回读 → reduceOnly 平仓 |
| `smoke_backstop.py` | 交易所侧兜底保护单冒烟测试 |
| `binance_demo.py` / `binance_futures_demo.py` | 现货 / 合约 Demo 客户端（仅标准库） |
| `czsc_toolkit.py` | 缠论分析工具集（fetch / analyze / backtest / scan） |
| `crypto_adapter.py` | 周期与参数适配层 |
| `fix_launchd.sh` | launchd 启动失败的分层诊断 |

---

## 已知限制

1. **策略有效性未经证明。** 累计 27 笔平仓、胜率 55.6%、盈亏比 2.40，95% 置信区间仍宽到包含"抛硬币"。且约 40% 的利润来自单笔。样本量远不足以得出结论。
2. **回测未含滑点与资金费率**，仅按 5bp/往返计费（实际约 8bp）。`fee_sensitivity.py` 与 `funding_cost.py` 用于量化这部分偏差。
3. **`trades.jsonl` 只记录本地产生的事件。** 状态目录迁移或 broker 内存态重置会造成历史缺口，长期归因应以交易所 `/fapi/v1/income` 流水为准。
4. **单实例假设。** 两个进程共用同一 `--state` 目录会各自算出同一信号、各下一单。`_sync_protection` 采用"先撤后挂"，重叠运行会产生裸持仓窗口。
5. **仅 macOS 验证。** launchd 相关部分不适用于其他平台，核心逻辑与操作系统无关。

---

## 免责声明

仅供技术研究与学习。模拟盘无真实资金，但代码路径与实盘同构——**若改指向真实 API，请自行承担全部风险**。作者不对任何资金损失负责。

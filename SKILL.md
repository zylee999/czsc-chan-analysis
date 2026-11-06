---
name: czsc-chan-analysis
description: 用 czsc（缠中说禅技术分析库）做缠论结构识别、多级别联立、信号回测与可视化的完整工作流。触发场景：缠论分析、缠中说禅、czsc、分型/笔/中枢识别、拉 BTC 或加密行情做缠论、缠论信号回测、缠论结构图、多级别共振、笔表里关系信号。
agent_created: true
---

# czsc 缠论分析工作流

## 本机环境速查

| 项 | 值 |
|---|---|
| 解释器 | `/usr/local/bin/python3`（python.org 3.11.6，**就是终端默认 `python3`**） |
| 版本 | czsc **1.0.1**（核心是 Rust 扩展 PyO3） |
| CLI | `czsc`（软链 `~/.local/bin/czsc`，全局可直接调用） |
| 源码 | `~/czsc`，**官方示例在 `docs/examples/`（13 个，权威）** |
| 行情缓存 | `~/.czsc/__binance_fetch_ohlcv_once/*.pkl` |

**czsc 1.x 是 Rust 重写版，API 与网上 0.x 教程完全不兼容**：`czsc.core` 不存在、
`connectors.research` 已移除、`python -m czsc` 不可用。**一切以 `~/czsc/docs/examples/` 为准**，
不要照抄网上代码。

## 标准流程

### 1. 拉真实行情

```python
from czsc.connectors import ccxt_connector as cc
df = cc.get_raw_bars("BTCUSDT", "1d", "20240101", "20260930")   # 返回 DataFrame
```

- **period 必须用代码，且只有这 11 个可用**：`1m 5m 15m 30m 1h 2h 4h 6h 8h 12h 1d`
  —— 传中文「日线」或 `1w`/`1M` 都会 ValueError（`to_ccxt_period` 会提前拦住并说明）
- `exchange="币安期货"`（默认，binanceusdm）/ `"币安现货"`
- 日期格式 `%Y%m%d`；走代理设 `USE_PROXY=1`

### 2. 结构识别

```python
from czsc import CZSC
from crypto_adapter import build_bars

bars, base = build_bars(df, "日线")   # DataFrame -> List[RawBar]，自动处理数据/目标周期差异
c = CZSC(bars)

c.fx_list          # 分型（mark/d 顶底、power_str 强度）
c.bi_list          # 笔：direction / change / power / SNR / rsq / angle / length
c.zs_list          # 中枢序列 —— 1.0.1 新增，**用它，别手工 ZS()**
c.ubi              # 未完成笔（实盘状态）
c.last_bi_extend   # 最后一笔是否延伸中
```

### 3. 多级别联立

```python
from czsc import BarGenerator, freqs_sorted
bg = BarGenerator(base_freq="30分钟", freqs=["30分钟", "120分钟", "日线"], max_count=5000)
for bar in bars:
    bg.update(bar)
bg.bars["日线"]        # 各周期 K 线
bg.get_latest_date()
```

7×24 数据下 `30分钟 → 60分钟 / 120分钟 / 日线` 实测**均可用**
（3000 根 30分钟 → 1500 / 750 / 63 根，比例精确）；只有 `240分钟`/`360分钟` 会炸。

**⚠️ `240分钟`（4h）/ `360分钟`（6h）在 czsc 中任何路径都不可用**，实测四种入口全失败：

| 入口 | 结果 |
|---|---|
| `format_standard_kline(df, freq="240分钟")` | `KeyError: '240分钟'` |
| `BarGenerator(base_freq=..., freqs=[...,"240分钟"])` | `RuntimeError: 无法找到对应的结束时间` |
| `resample_bars(..., "240分钟")` | 同上 |
| 直接喂 4h 原始 K 线（`CZSC(bars)`） | `KeyError`（`format_standard_kline` 就拦住了） |

根因：czsc 的 F240/F360 是 A 股语义（一个交易日的交易时长），7×24 市场无法对齐；
`market` 参数只支持 默认/A股/期货（传 `"加密"` 直接 `解析market失败`）。
**⇒ crypto 场景只能用 `120分钟` 代替 4 小时，且必须降级而非「合成 4h」。**

### 3.5 周期适配层（`scripts/crypto_adapter.py`）

加密场景必须过这一层，否则会踩两类坑：

**坑 A —— 拉不到数据**：内置 `ccxt_connector` 只认
`1m 5m 15m 30m 1h 2h 4h 6h 8h 12h 1d` 这 11 个代码。
`周线`/`月线`/`季线`/`年线`/`3分钟`/`20分钟` 在 czsc 侧合法（`format_standard_kline` 接受），
但**没有对应的数据源周期**，`to_ccxt_period` 会直接报错而不是返回一个拉不到的代码。

**坑 B —— 静默口径错误（最危险）**：

```python
format_standard_kline(df_30m, freq="120分钟")   # ← 不报错、不警告
# 结果：17504 根 30分钟 K 线被原样贴上「120分钟」标签，笔/中枢全部失真
```

⇒ **禁止直接把任意 DataFrame 喂给 `format_standard_kline`**，一律走 `build_bars`：

```python
from crypto_adapter import build_bars, resolve_freq, to_ccxt_period

freq, warn = resolve_freq("4h")      # -> ("120分钟", "…已降级为 120分钟")
code, warn = to_ccxt_period("4h")    # -> ("2h", 同上) 拉数据也要同步降级
bars, base = build_bars(df, freq)    # 自动推断数据周期；比目标细时真正合成
```

| 场景 | `build_bars` 行为 |
|---|---|
| 数据周期 == 目标周期 | 直接转换，不重采样 |
| 数据周期比目标细（且整除） | `BarGenerator` 合成（30分钟 3000根 → 120分钟 750根） |
| 数据周期比目标粗 | **报错**（日线拆不出 30分钟） |
| 数据周期不整除目标 | **报错** |
| 数据周期本身是 240分钟/360分钟 | **报错**（czsc 无法标记） |
| 目标或数据是 月线/季线/年线 | **报错**（长度不固定，无法精确合成）；两者相同则直转可用 |
| 显式 `base_freq` 与数据实测不符 | **报错**（声明错误同样会静默污染口径） |
| 无法推断（K 线 < 2 根） | **报错**，要求显式传 `base_freq` |

**注意 `base_freq` 不走降级**：声明数据是 `4h` 会被解析成 `240分钟` 并直接报错，
而不是降级成 `120分钟` —— 数据周期是客观事实，不能商量。
显式声明还会与时间戳推断值**交叉校验**，不符即报错。

数据周期默认从 `dt` 列**间隔中位数**推断（对行情缺口稳健），也可用 `--base-freq` 显式声明。

### 4. 信号（246 个内置）

```bash
czsc signals list --json          # 全部信号（category 只有 kline 222 / trader 24）
czsc signals doc <name>           # 单个信号的参数模板
```

```python
from czsc import BarGenerator, CzscSignals, generate_czsc_signals
SIGNALS = [{"name": "cxt_bi_status_V230101", "freq": "30分钟"}]   # 笔的表里关系

# A. 流式（实盘/回放）
bg = BarGenerator(base_freq="30分钟", freqs=["30分钟"], max_count=5000)
cs = CzscSignals(bg, signals_config=SIGNALS)
for b in bars:
    cs.update_signals(b)
cs.s      # key={freq}_{k2}_{name}V{ver}   value={v1}_{v2}_{v3}_{score}
# 筛真信号：{k: v for k, v in cs.s.items() if len(k.split("_")) == 3}

# B. 批量（研究/特征工程）
sig_df = generate_czsc_signals(bars, signals_config=SIGNALS, df=True, sdt="2023-01-01")
```

### 5. 回测

```python
from czsc import CzscStrategyBase, Event, Position

def build_pos(symbol, freq, interval, timeout):
    opens = [
        Event.load({"operate": "开多", "signals_all": [f"{freq}_D1_表里关系V230101_向上_任意_任意_0"]}),
        Event.load({"operate": "开空", "signals_all": [f"{freq}_D1_表里关系V230101_向下_任意_任意_0"]}),
    ]
    return Position(name=f"{freq}笔非多即空", symbol=symbol, opens=opens, exits=[],
                    interval=interval, timeout=timeout, stop_loss=1000)

class S(CzscStrategyBase):
    @property
    def positions(self):
        return [build_pos(self.symbol, "30分钟", 3600*2, 480)]

res = S(symbol="BTCUSDT").backtest(bars, sdt="2025-10-01")   # bars 来自 build_bars
```

- `Position(symbol, opens, exits, interval=秒, timeout=根数, stop_loss=基点)`
- 子类**只需实现 `positions` 属性**，框架自动派生 `signals_config` / `freqs` / `base_freq`
- `res.pairs_arrow` / `holds_arrow` / `signals_arrow` 是 **Arrow IPC 字节**，需 `pyarrow.ipc.open_file` 读
- `pairs` 的 **`盈亏比例` 单位是基点(bp)**，不是百分比；列含 开仓时间/平仓时间/开仓价格/平仓价格/持仓天数/事件序列
- 落盘：`tactic.replay(bars, res_path=..., refresh=True)`；`tactic.save_positions(dir)` 可 dump JSON

### 6. 可视化

```bash
czsc plot czsc bars.csv --freq 日线 -o out.html --theme light --tail-bars 300
```

输出 lightweight-charts 单页 HTML（**CDN 加载，需联网**）。

## ⚠️ 核心实证结论：缠论信号的手续费陷阱

> **⚠️⚠️ 先读这条（2026-10-01 更新 + 成本口径已复核）**：
> 1. 下表的「120分钟 +37.19%」「日线 +41.76%」**只在 BTCUSDT 上成立**。
>    跨 BTC/ETH/SOL 验证后，120分钟 合并净期望是 **−1.30 bp**（不显著，三币不同号）。
> 2. **费率口径错了**：下表用 5bp/往返，实测**现货 20bp**（四周期全负）、**合约 4/8bp**。
>    **5 bp 不对应任何真实执行方式**。详见「硬坑 3」。
> 3. 现货**不能做空**，而 120分钟 的多头毛期望 ≈ 0 —— 必须用**合约**。
> 4. 现货与合约的 K 线**不是同一份数据**（基差 ±50 USDT），实测能让信号从 +1 翻成 −1。
>    回测走 `ccxt_connector` 默认 `币安期货` ⇒ 实盘也必须用合约源。
> 5. **回测里两项成本从未计算**：① **资金费率**（补算后 0.00–3.63 bp，量级小）；
>    ② **滑点**（$10k 名义下 <1 bp，很小）。**真正的问题是口径混用** ——
>    回测用**合约价格**却按**现货口径**记账。详见「成本口径复核」。
> 6. **⚠️ 绝不要用带 `--confirm-orders` 的命令去「测试」分支是否可达。**
>    2026-10-02 我就这么干过：以为现货信号是 −1（会被映射成 0、走「无需调仓」分支），
>    结果现货信号是 **+1**，**真的买入了 4,497 USDT**。见「安全铁律」一节。
>
> **⇒ 本表只用于说明手续费机制，不能当作策略有效性证据。**
> **复核后的正确表述**：不是「费率太高」，而是
> **「毛期望本身太薄（3.7–17.9 bp），扣掉任何真实费率后都不剩显著性」**。
> 现货上必亏；合约 maker 口径下 3/4 个周期为正，但 **bootstrap 95% CI 全部跨 0**。

同一信号（`cxt_bi_status_V230101`）在 BTCUSDT、统一时段 2025-10-01 → 2026-09-30、
统一 5bp/笔（单边往返）：

| 周期 | 交易数 | 胜率 | 盈亏比 | 持仓均值 | 单笔期望 | 累计（未计费） | 扣 5bp/笔 |
|---|---|---|---|---|---|---|---|
| 15分钟 | 3490 | 44.47% | 1.31 | 0.10 天 | **+1.06 bp** | +37.15% | **−137.35%** |
| 30分钟 | 1691 | 45.12% | 1.37 | 0.21 天 | **+3.69 bp** | +62.38% | **−22.17%** |
| 120分钟 | 348 | 47.70% | 1.36 | 0.93 天 | +15.69 bp | +54.59% | **+37.19%** |
| 日线 | 35 | 60.00% | 1.04 | 10.20 天 | +124.30 bp | +43.51% | **+41.76%** |

### 真正的判据不是「频率」，而是「单笔期望 vs 手续费」

| 周期 | 单笔毛期望 | 成本侵蚀比（5bp ÷ 毛期望） | 净期望 | 点估计 |
|---|---|---|---|---|
| 15分钟 | +1.06 bp | **4.7 倍** | −3.94 bp | 净亏 |
| 30分钟 | +3.69 bp | **1.4 倍** | −1.31 bp | 净亏 |
| 120分钟 | +15.69 bp | 0.32 倍 | +10.69 bp | 为正 |
| 日线 | +124.30 bp | 0.04 倍 | +119.30 bp | 为正 |

**关键洞察**：四个周期的胜率（44%–60%）与盈亏比（1.04–1.37）**差别很小**，
但单笔期望差 **117 倍**（1.06 → 124.30 bp）。原因是**单笔捕获的波动幅度随周期放大**，
而手续费是固定的 5 bp/笔。

⇒ 判据：**单笔毛期望 < 手续费 ⇒ 该周期必然亏损**，与胜率/盈亏比是否好看无关。
⇒ 15分钟 的胜率 44.47%、盈亏比 1.31 看起来「不算差」，却是四个里最惨的（−137%）。
⇒ **做缠论回测必须计手续费**，且交付时同时给「未计费」与「含费」两栏。

### ⚠️ 统计显著性：只有一个结论站得住

单笔期望的**点估计不能直接下结论**，必须看置信区间（含费，单尾检验）：

| 周期 | n | 净期望 | t | p 值 | 95% CI | 结论 |
|---|---|---|---|---|---|---|
| 15分钟 | 3490 | −3.94 bp | −3.13 | 0.999 | [−6.4, −1.5] | **显著亏损** |
| 30分钟 | 1691 | −1.31 bp | −0.53 | 0.701 | [−6.2, +3.5] | 不显著 |
| 120分钟 | 348 | +10.69 bp | 0.86 | 0.196 | [−13.1, +35.7] | 不显著 |
| 日线 | 35 | +119.30 bp | 0.84 | 0.202 | [−157, +402] | 不显著 |

**⇒ 四个周期里只有 15分钟 的亏损是统计显著的**（CI 完全在 0 以下）。
其余三个 CI 都跨 0 —— **不能断言它们盈利**，只能说「没测出亏损」。

尤其注意 **日线只有 35 笔**，CI 宽达 [−157, +402] bp，几乎没有信息量：
「日线 +41.76%」完全可能是运气。

**⚠️ 多重比较陷阱**：试了 4 个周期，即使全部无效，也总会有一个看起来最好。
看到「某个周期收益最高」时，先问样本量和置信区间。

### ⚠️⚠️ 跨币种验证：正期望**不可复制**（2026-09-30 实测，最重要的一条）

同一信号、同一数据源（30m 合成）、同一 5bp/笔，在 BTC / ETH / SOL 上分别回测：

| 周期 | BTCUSDT | ETHUSDT | SOLUSDT | 合并 n | 合并净期望 | p(单尾) | 三币同号 |
|---|---|---|---|---|---|---|---|
| 30分钟 | −1.31 (1691) | +0.15 (1681) | −1.08 (1679) | 5051 | **−0.75 bp** | 0.645 | 否 |
| 60分钟 | +1.94 (813) | +4.59 (773) | −3.62 (867) | 2453 | **+0.81 bp** | 0.417 | 否 |
| 120分钟 | **+10.69** (348) | **−6.28** (352) | **−7.36** (398) | 1098 | **−1.30 bp** | 0.560 | 否 |
| 日线 | −11.25 (77) | +84.01 (72) | −26.98 (82) | 231 | +12.86 bp | 0.423 | 否 |

（括号内为交易数；净期望单位 bp。30/60/120分钟 窗口 2025-09-30 起；
日线窗口 2023-04-30 起 —— 日线必须跨过 500 根预热期，见下文「预热期」一节。
四个周期的合并 bootstrap CI 全部跨 0。）

**⇒ 四个周期里，没有任何一个周期「三币同号」。**

关键点：**120分钟 的 +10.69 bp 只是 BTC 的个案。**
ETH 同期 −22.11%、SOL −29.31%（单利累计，含费）。合并三币后净期望 **−1.30 bp**，
比 0 还低。**「120分钟 平均效果最好」这个说法不成立** —— 它只是「BTC 上最好」。

**日线更值得警惕 —— 同一标的换个窗口就翻脸：**

| BTC 日线窗口 | n | 净期望 | 单利累计 |
|---|---|---|---|
| 2025-05 → 2026-09 | 46 | **+102.69 bp** | +47.24% |
| 2024-09 → 2026-09 | 77 | **−11.25 bp** | −8.66% |

⇒ **铁律：任何单标的回测结论，必须跨 ≥3 个标的复现后才能称为「策略有效」。**
⇒ 跨标的复现是最便宜的证伪手段：**一次 12 个回测（3 币 × 4 周期）就能把单标的的
假阳性打掉**，比费劲做样本外划分划算得多。用 `scripts/cross_asset_validation.py` 一键跑完。

### 资金曲线风险（含费）

| 周期 | 单利累计 | 单利最大回撤 | 复利累计 | 复利最大回撤 |
|---|---|---|---|---|
| 15分钟 | −137.35% | 159.08% | −76.99% | 81.00% |
| 30分钟 | −22.17% | 77.09% | −26.59% | 55.70% |
| 120分钟 | +37.19% | 37.49% | +32.44% | 32.26% |
| 日线 | +41.76% | **26.33%** | +34.36% | 25.90% |

⇒ 按**点估计**，日线在收益与回撤上都优于 120分钟；按**统计可靠性**，
120分钟（n=348）远好于日线（n=35）。**两个维度结论相反，所以不能说「120分钟最好」。**

### ⚠️ 时段敏感性：相邻两季结论完全相反（2026-09-30 实测）

120分钟 在相邻两个时段的表现（同一信号、同一币）：

| 时段 | n | 净期望 | t | 胜率 | 累计（单利，含费） |
|---|---|---|---|---|---|
| 2025Q4 | 62 | **−56.21 bp** | −2.09 | 30.65% | **−34.85%** |
| 2026 前 3 季 | 286 | **+25.19 bp** | 1.81 | 49.65% | **+72.04%** |

**胜率从 30.65% 跳到 49.65%** —— 同一策略、相邻时段、结论相反。
⇒ **单一时段回测不能作为策略有效性的证据。**

### ⚠️ 厚尾分布：t 检验会高估显著性

120分钟 2026 年单笔盈亏分布：偏度 **2.86**、峰度 **21.28**（正态=0），
Shapiro-Wilk **p=1.5e-17** ⇒ 强烈拒绝正态假设。

| 方法 | 结果 |
|---|---|
| t 检验（假设正态） | t=1.81，p=0.035 → **显著** |
| bootstrap 95% CI | [−1.4, +53.8] bp → **跨 0，不显著** |

⇒ 厚尾分布下 **t 检验的正态假设不成立，应以 bootstrap 为准**。
⇒ 120分钟 在 2026 年是「边缘，未达显著」。

### ★ 预热期恒为 500 根 K 线（不足则**静默返回 0 笔交易**）

**实测规律**（BTC，同一信号，同一数据源）：首笔交易出现的时间点，
换算成 K 线数后**四个周期完全一致**：

| 周期 | 数据起点 | 首笔时间 | 间隔天数 | **换算 K 线数** |
|---|---|---|---|---|
| 30分钟 | 2025-09-30 08:30 | 2025-10-10 18:30 | 10.4 | **500** |
| 60分钟 | 2025-09-30 08:30 | 2025-10-21 05:00 | 20.9 | **500** |
| 120分钟 | 2025-09-30 08:30 | 2025-11-11 02:00 | 41.7 | **501** |
| 日线 | 2024-01-02 08:00 | 2025-05-16 08:00 | 500.0 | **500** |

⇒ 预热期 = **500 根 K 线**（≈ `max_bi_num=50` 笔 × 约 10 根/笔），与周期无关。

**换算成最少数据量**：

| 周期 | 最少数据量 | 备注 |
|---|---|---|
| 15分钟 | 5.2 天 | |
| 30分钟 | 10.4 天 | |
| 120分钟 | 41.7 天 | |
| **日线** | **500 天（约 1.37 年）** | ⚠️ 最容易踩 |

**⚠️ 最危险的地方：数据不足时回测返回 0 笔交易，不抛异常、不告警。**
实测日线用 364 根 / 500 根 → **0 笔**；650 根 → 14 笔；800 根 → 27 笔；1002 根 → 46 笔。
所以「**日线回测跑出 0 笔交易**」几乎一定是数据窗口不够，不是信号没触发。

⇒ 做日线回测请拉 **≥3 年** 日线数据；`cross_asset_validation.py` 已内置自动扩展
（按 `500 × 2.5` 根准备总量）。

#### 根因（源码级）：这是**回测路径的硬编码常量**，不是信号的性质

```rust
// crates/czsc-trader/src/engine_v2/runtime/executor.rs:119
const INIT_N: usize = 500;
// 注释：「对齐 Python 基线 generate_czsc_signals(init_n=500) 的左右分段逻辑」
```

`sdt=None` 时 `start_idx = min(len(bars), 500)` —— **无条件丢弃前 500 根**。
`generate_czsc_signals` 也同源（`crates/czsc-python/src/trader/generate.rs:22`
`#[pyo3(signature = (bars, signals_config, sdt="20170101", init_n=500, df=false))]`）。

**⚠️ 关键后果：`backtest()` 无法调小这个值**（`_build_run_opts` 只暴露 `emit_signals`），
而**增量实盘路径 `CzscTrader` 没有这个限制**，从约第 60 根就开始交易。
⇒ **回测数字 ≠ 实盘预期**，详见下文「实盘/模拟盘」一节。

### 实盘 / 模拟盘：三层结构 + 两个硬坑（2026-09-30 实测）

#### 三层结构

| 层 | czsc 提供？ | 说明 |
|---|---|---|
| **信号层** | ✅ `CzscTrader` | 增量更新、状态快照热启动、幂等 |
| **执行层** | ❌ | 源码里**没有任何下单代码**（grep `create_order`/`place_order`/`api_key` 全空），必须自己写 |
| **风控层** | ❌ | 保证金、回撤熔断、单笔最大亏损上限，全要自己写 |

`CzscTrader` 的实盘接口（`crates/czsc-python/src/trader/czsc_trader.rs`）：

```python
CzscTrader(bg, positions, signals_config, ensemble_method=...)
  .update(bar) / .on_bar(bar)     # 逐根推进
  .pos_changed                    # 属性（不是方法！）持仓是否变化
  .get_position(name)             # 取 Position，.pos = +1/0/-1，.pairs = 成交序列
  .dump_state() / CzscTrader.restore_state(b)   # 全状态快照，零重放热启动
  .latest_price() / .bid() / .kas() / .end_dt()
```

#### 硬坑 1：回测 ≠ 实盘（`INIT_N=500`）

实测 BTCUSDT 120分钟（2025-09-30 → 2026-09-30）：

| 口径 | n | 胜率(毛) | 毛期望 | 净期望 | 单利累计 | 最大回撤 |
|---|---|---|---|---|---|---|
| `backtest()` | 348 | 47.70% | +15.69 bp | +10.69 bp | +37.19% | 37.49% |
| `CzscTrader` 增量（实盘同源） | **392** | 47.70% | +14.61 bp | +9.61 bp | +37.66% | 38.70% |

**按开仓时间对齐后 347/347 逐笔完全相同**（平仓时间/开仓价/平仓价/盈亏比例四项全等）。
⇒ 信号逻辑一致；差异**纯粹是回测丢掉了前 500 根 K 线对应的 45 笔**。
本次结论未变（+37.66% vs +37.19%），但**交易数差 13%，不能默认两者等价**。

#### 硬坑 2：喂什么周期的 K 线决定 FSM 的评估粒度

`CzscTrader.update(bar)` 的 bar 周期就是仓位状态机的评估粒度：

| 喂什么 | pos_changed 次数 |
|---|---|
| **120分钟 K 线**（正确） | **392**（与 backtest 对齐后逐笔一致） |
| 30分钟 K 线（错误） | 418（多出 26 笔，且在 :30 时刻产生交易） |

⇒ **必须喂目标周期 K 线**：`BarGenerator(base_freq=freq, freqs=[freq])`，
把 `build_bars(df, freq)` 的结果直接喂进去，**不要**用基础周期让它内部合成。

#### 已验证的工程属性（可放心依赖）

| 项 | 结果 |
|---|---|
| `dump_state` / `restore_state` 热启动 | ✅ 1,279,365 bytes 快照；续跑 392 笔 = 一次性喂完 392 笔 |
| 重复喂同一根 K 线 | ✅ 幂等（每根喂 2 次结果不变）⇒ 断线重连可安全重放 |

#### ⚠️⚠️ 硬坑 3：费率口径 —— 现货 20 bp，合约 4/8 bp（2026-10-01 实测）

回测用的是 `--fee-bp 5`（往返 5 bp）。两个市场的**实测**费率：

| 市场 | 端点 | 实测 | 往返 |
|---|---|---|---|
| 现货 | `/api/v3/account` → `commissionRates` | maker = taker = **0.1%/边** | **20 bp** |
| **合约** | `/fapi/v1/commissionRate` | maker **0.02%/边**、taker **0.04%/边** | **4 / 8 bp** |

`scripts/fee_sensitivity.py` 按四个档位重算（`cross_final/` 明细，三币合并）：

| 周期 | n | 毛期望 | t | 合约maker<br>4bp | 合约taker<br>8bp | 现货BNB<br>10bp | 现货VIP0<br>20bp |
|---|---|---|---|---|---|---|---|
| 30分钟 | 5051 | +4.25 | 2.12 | +0.25 | −3.75 | −5.75 | −15.75 |
| 60分钟 | 2453 | +5.81 | 1.50 | +1.81 | −2.19 | −4.19 | −14.19 |
| 120分钟 | 1098 | +3.70 | 0.43 | −0.30 | −4.30 | −6.30 | −16.30 |
| 日线 | 231 | +17.86 | 0.27 | +13.86 | +9.86 | +7.86 | −2.14 |

- **现货（20bp）：四个周期全部为负** ⇒ 现货上必亏。
- **合约（4/8bp）：3/4 或 1/4 个周期为正，但全部不显著**（见下）。

bootstrap 95% CI（2 万次重抽样，合约 maker 口径，净期望）：

| 周期 | 净@4bp | 95% CI | 下界 > 0？ |
|---|---|---|---|
| 30分钟 | +0.25 | [−3.59, +4.20] | ❌ |
| 60分钟 | +1.81 | [−5.63, +9.41] | ❌ |
| 120分钟 | −0.30 | [−17.08, +16.72] | ❌ |
| 日线 | +13.86 | [−114.64, +143.24] | ❌ |

**⇒ 即使按合约 maker 费率，也没有任何周期显著为正。**

> ⚠️ 而且「maker」对**信号驱动**的策略是拿不到的：回测假设在 K 线收盘价成交，
> 那是**吃单**行为。要做 maker 得挂限价单等成交，随之引入回测未建模的**未成交风险**。
> ⇒ 现实基准应是 **taker 8 bp**，此时只有日线为正（+9.86），而日线是 ETH +81 bp 撑起来的
> （BTC −14.25、SOL −29.98），t=0.27，是噪声。

#### ★★ 成本口径复核：回测里到底缺了什么（2026-10-01）

**复核动机**：既然合约费率只有 4/8 bp，之前「费率太高」的说法要重评。

| 成本项 | 回测取值 | 实测/合理值 | 评价 |
|---|---|---|---|
| **手续费** | `--fee-bp 5`（往返） | 合约 taker **8** / maker **4** / 现货 20 bp | **5 bp 不对应任何真实执行方式** |
| **资金费率** | **完全没算** | 30m 0.00 / 60m 0.10 / 120m 0.22 / 日线 3.63 bp | **缺失**，但量级小 |
| **滑点/点差** | **没算** | 主网 BTC 半价差 ≈ 0.006 bp；Demo ≈ 0.5 bp（$10k） | **缺失但很小** |
| **杠杆/强平** | 未建模（1× 名义） | — | 结构性缺失 |

**★ 最根本的问题不是费率数字，是口径混用**（实测三点采样）：

```
CSV dt=2025-09-30 08:30  close=114117.7 → 主网合约 openTime(UTC)=2025-09-30 00:00  offset −8.5h ✅
CSV dt=2026-03-16 00:30  close=71371.9  → 主网合约 openTime(UTC)=2026-03-15 16:00  offset −8.5h ✅
CSV dt=2026-09-19 12:30  close=81100.0  → 主网合约 openTime(UTC)=2026-09-19 04:00  offset −8.5h ✅
                                          主网现货 —— 前后 2 天内均无匹配 ❌
```

⇒ **回测用合约价格，却按现货口径记账**（不收资金费、无杠杆、无强平）。

**顺带钉死时区**：**CSV 时间戳 = K 线收盘时间，以 UTC+8 表示**
（偏移恒为 −8.5h = −8h 时区 − 0.5h 的 30 分钟 K 线长度）。
而资金费率结算点是 **UTC 的 00/08/16 点** ⇒ 算资金费前必须 `t_utc = t_csv − 8h`。

补上资金费率后的完整成本栈（三币合并，`scripts/funding_cost.py`）：

| 周期 | n | 毛期望 | −8bp(taker) | 资金费 | **净@8bp** | −4bp(maker) | **净@4bp** |
|---|---|---|---|---|---|---|---|
| 30分钟 | 5051 | +4.25 | −8.00 | −0.00 | **−3.75** | −4.00 | **+0.25** |
| 60分钟 | 2453 | +5.81 | −8.00 | −0.10 | **−2.29** | −4.00 | **+1.71** |
| 120分钟 | 1098 | +3.70 | −8.00 | −0.22 | **−4.51** | −4.00 | **−0.51** |
| 日线 | 231 | +17.86 | −8.00 | −3.63 | **+6.23** | −4.00 | **+10.23** |

**资金费率不是大问题**：多空基本对冲（多头均 +0.17 bp 付费、空头均 −0.21 bp 收费），
「涨了做空会系统性站在付费侧」这个猜测**实测不成立**。只有日线（持仓 9.66 天）承担 3.63 bp。

**⇒ 复核后的正确结论**：不是「费率太高」，而是
**「毛期望本身太薄（3.7–17.9 bp），扣掉任何真实费率后都不剩显著性」**。

#### ⚠️ 现货**不能做空**，而策略的边际主要在空头

`demo-api.binance.com` 的 `permissions = ["SPOT"]`，只能做多/空仓；
合约 `demo-fapi.binance.com` 单向持仓模式下 positionAmt 为负即空头，**可以做空**。

按交易方向拆解（三币合并，毛期望 bp）：

| 周期 | 多头 | 空头 |
|---|---|---|
| 30分钟 | +2.39 | +6.11 |
| 60分钟 | +3.07 | +8.54 |
| **120分钟** | **−0.05** | **+7.46** |
| 日线 | +78.98 | −42.73 |

⇒ **120分钟 多头毛期望 ≈ 0**，现货口径等于没有边际。**必须用合约。**

#### ⚠️⚠️ 硬坑 4：现货与合约的 K 线**不是同一份数据**

同一时刻、同一 `2h` K 线，两个 Demo 端点的收盘价差 ±50 USDT（基差）：

| 收盘时间 | 现货 demo | 合约 demo | 差 |
|---|---|---|---|
| 10-01 15:59 | 83,429.93 | 83,480.20 | **+50.27** |
| 10-01 13:59 | 84,291.48 | 84,259.90 | −31.58 |

**实测后果**：同一时刻做 `--live-check`，
**现货源给出目标仓位 `+1`，合约源给出 `−1`** —— 数据源直接翻转了信号。

⇒ 本技能的回测走 `ccxt_connector`，其默认 `exchange="币安期货"`（binanceusdm）
⇒ **回测用的是合约数据，实盘必须用合约源**（`demo-fapi.binance.com`），否则口径不一致。

#### ⚠️ 硬坑 5：`--equity` 默认 10,000，不校验账户余额与杠杆

`live_runner.py` 的 `--equity` 默认 **10,000 USDT**，是「固定名义本金」口径，
**与实际账户余额无关，也不做任何可用保证金校验**。

2026-10-01 实测该 Demo 账户：

| 项 | 值 |
|---|---|
| 可用余额 | **4,521.26 USDT** |
| 非零持仓 | 0（原 XAUUSDT 已平，账户干净） |
| BTCUSDT 杠杆 | **20× 全仓 cross** |
| 拟下单名义 | 9,992.58 USDT（0.1197 BTC） |

⇒ 20× 下保证金约 500 USDT，**能成交**；但这是**巧合**，不是设计：
杠杆一旦被调成 1×，同样参数直接 `-2019 Margin is insufficient`。

⇒ **跑实单前必须显式传** `--equity`（≤ 可用余额 × 杠杆）与 `--leverage`，不要吃默认值。
另注意：`--equity 10000` 在 4,521 的账户上等于**实际 2.2× 杠杆**，
回测的「1× 无强平」假设在此不成立。

查询账户与杠杆（只读，`/fapi/v1/positionRisk` 在 Demo 上是 **404**，必须用 **v2**）：

```python
c._call("GET", "/fapi/v2/account", signed=True)                       # positions 含全部持仓
c._call("GET", "/fapi/v2/positionRisk", {"symbol": "BTCUSDT"}, signed=True)  # leverage / marginType
```

#### Binance「模拟盘」选型：三种，缠论只能用其中两种

| 方案 | 端点 | 适合缠论？ |
|---|---|---|
| **Binance 模拟交易（Demo Mode）** | `demo-api.binance.com`（WS `demo-stream.binance.com`） | ✅ **推荐**。官方定位：用**生产级行情** + 独立撮合引擎模拟成交；2026-01-29 起支持现货。API key 需在模拟交易页面单独生成 |
| **Binance Testnet** | `testnet.binance.vision` | ❌ 官方明确「**不保证与实盘同步**」且「**数据会被重置**」。缠论对 K 线完整性极度敏感，缺口/重置会直接改变笔的划分 |
| **本地 dry-run** | 无 | ✅ 主网行情 + 本地撮合，最干净（本机 `~/freqtrade` 已是 `dry_run: true`） |

##### Demo Mode API key 申请入口（**不在主站 API 管理页**）

1. 登录币安主站 → 点「Binance 模拟交易」；或直接访问 `https://demo.binance.com`
2. 在模拟交易站点内打开 API 管理页：**`https://demo.binance.com/en/my/settings/api-management`**
3. 创建 key，**Secret 只显示一次**；权限只勾「读取」+「启用现货交易」，不要开提现

**★ 同一个 Demo key 在现货与合约端点上都可用**（2026-10-01 实测），无需分别申请；
但它**与主站 key 互不通用**。

⚠️ 上面这条「现货推荐」的选型表已过时 —— **缠论必须用合约**（可做空 + 费率 4/8 bp），
现货不可做空且费率 20 bp。以「成本口径复核」与「硬坑 4」为准。

端点对照（2026-10-01 实测）：

| 服务 | 现货模拟交易 | **合约模拟交易** | 实测 |
|---|---|---|---|
| REST | `https://demo-api.binance.com/api` | **`https://demo-fapi.binance.com/fapi`** | ✅ 两者 `/time` 均 200 |
| WS API | `wss://demo-ws-api.binance.com/ws-api/v3` | — | — |
| 行情流 | `wss://demo-stream.binance.com/ws` | `wss://demo-fstream.binance.com/ws` | — |
| FIX 下单 | `tcp+tls://demo-fix-oe.binance.com:9000` | — | — |

**★ 同一个 Demo key 在现货与合约端点上都可用**（实测），但两个端点的
`/api/v3/...` 与 `/fapi/v1|v2/...` 路径、账户结构、费率、K 线数据**全都不同**。

- **`interval=2h`（= 120分钟）可用**：`GET /api/v3/klines` 与 `GET /fapi/v1/klines` 均正常返回
- **无 key 调 `/api/v3/account` → `-1102`**、`/fapi/v2/account` → 同样要求签名（端点存活）

合约专有：
- `GET /fapi/v1/commissionRate?symbol=BTCUSDT` → `makerCommissionRate="0.0002"`、`takerCommissionRate="0.0004"`
- `GET /fapi/v1/positionSide/dual` → `{"dualSidePosition": false}`（**单向**，positionAmt 为负即空）
- `GET /fapi/v2/account` 的 `positions` 含**全部**持仓 —— **务必只按 symbol 过滤**，
  实测该账户另有一个 XAUUSDT 仓位，遍历平仓会误伤

Demo vs Testnet（官方原文）：Demo 余额可**随时**在界面重置（Testnet 每月重置）、
功能**始终与主站一致**（Testnet 会超前）、订单簿**与主站相似**（Testnet 独立）、
过滤器与主站**完全相同**。官方警告：**「在模拟交易中有效的交易策略在正式交易所未必有效。」**
维护期间无法下单/撤单，公告在 `CHANGELOG` 页。

#### 配套脚本

**⚠️ 在 Agent 的 Bash 工具里必须写全路径 `/usr/local/bin/python3`**：工具环境的 `python3`
会命中 WorkBuddy 托管解释器（无 numpy/pandas/czsc），直接报 `ModuleNotFoundError`。
终端里 `python3` 才是 `/usr/local/bin/python3`。

```bash
# ① 上线前必过：信号层一致性检验（退出码 0 才可上线）
/usr/local/bin/python3 scripts/live_parity_test.py --csv btc_30m.csv --freq 120分钟 --symbol BTCUSDT

# ①b 上线前必过（更严）：**整条 tick 链路**逐笔对账 —— 真的驱动 live_loop.tick()
/usr/local/bin/python3 scripts/live_loop_parity.py --csv btc_30m.csv --freq 120分钟 --symbol BTCUSDT

# ② 离线回放整条链路（不需要任何 API key）
/usr/local/bin/python3 scripts/live_runner.py --replay btc_30m.csv --symbol BTCUSDT --freq 120分钟

# ③ 真实费率敏感性（把 5bp 假设换成合约/现货的实际费率）
/usr/local/bin/python3 scripts/fee_sensitivity.py --dir <含 cross_final/ 的目录>

# ③b 资金费率成本（回测从未计算的一项）
/usr/local/bin/python3 scripts/funding_cost.py --dir <含 cross_final/ 的目录> --fee 8

# ④ 连通性探测
/usr/local/bin/python3 scripts/binance_futures_demo.py --probe --symbol BTCUSDT   # 合约（推荐）
/usr/local/bin/python3 scripts/binance_demo.py --probe                            # 现货

# ⑤ 算「此刻该持什么仓」，**不发单**（--market 默认 futures）
/usr/local/bin/python3 scripts/live_runner.py --live-check --symbol BTCUSDT --freq 120分钟
```

实测退出码 0，输出：`348 笔 / 392 笔`、`按开仓时间对齐 347 笔，四个字段逐笔相同：是 ✅`、
`T2 快照 1,279,365 bytes，续跑 392 笔 = 一次性喂完 392 笔 ✅`、`T3 幂等 ✅`。

**`live_loop_parity.py` 补的是另一个盲区**：`live_parity_test.py` 只比**信号层**
（`backtest()` vs 增量 `update()`），**从不经过 `live_loop.tick()`**。因此
「tick 里读仓位的时机」这类 bug（见踩坑清单的「目标仓位晚一根」）它抓不到。

```bash
# 逐 symbol 跑，全绿才算过
/usr/local/bin/python3 scripts/live_loop_parity.py --csv btc_30m.csv --freq 120分钟 --symbol BTCUSDT

# 自检：--lag 让参考路径复刻「晚一根 K 线」的旧行为，**必须**报出不一致
/usr/local/bin/python3 scripts/live_loop_parity.py --csv btc_30m.csv --freq 120分钟 --lag
```

实测：3 symbol × 120分钟 **逐笔完全一致**（K 线序号 / 方向 / 数量）；
`--lag` 自检成功检出 **696/696** 处错位 ⇒ 证明该脚本确实能抓到「晚一根」类 bug。

⚠️ **对账键必须是 K 线序号，不能用时间戳**：`tick()` 的成交时间戳取自
`datetime.now()`（本地时区），而 bar 的 `dt` 是 UTC ⇒ 按时间戳比会 100% 误报
（首次实现就踩了这个坑，696/696 全红）。

`live_runner.py` 把执行层抽象成 `Broker` 接口，实现了三个：
- `DryRunBroker` —— 纯本地撮合（口径与回测对齐：固定名义本金 + 5bp/笔，拆成 2.5bp 每次成交）。
  实测 696 笔成交 = 348 个来回，**+36.94%**，与回测 +37.19% 吻合。
  ⚠️ **2026-10-15 补 `capital` 参数**：`initial_equity` 是**单笔仓位规模**，
  `capital` 是**风控权益基准**（默认等于前者 ⇒ 旧行为不变）。
  风险优先定仓下两者必须分开，否则回撤/日亏损两个闸的尺度差 5 倍
  （实测：混用会让 20% 回撤闸在 10 天内误触发，整段回放只成交 17 笔）。
  与另外两个 broker 的 `capital` 同义。
- `BinanceDemoBroker` —— 现货模拟盘。**不能做空**，`target=-1` 映射为 0 并计入 `n_short_suppressed`。
- `BinanceFuturesDemoBroker` —— **合约模拟盘（推荐）**。能做空；**只读写 `self.symbol`**，
  不遍历、不平账户里的其他仓位。非 dry 时每笔成交后以交易所持仓回填，防止漏单漂移。

三者默认 `dry=True`：只读交易所、下单在本地模拟；加 `--confirm-orders` 才真的发单。

> ⚠️ **2026-10-01 修**：在此之前 `--live-check --confirm-orders` **不会发单** ——
> `live_check()` 打印完直接 `return`，代码库里根本没有下单路径。
> 现在已在 `live_check()` 末尾接上执行分支（先 `sync_from_exchange()` 对齐真实持仓再 `rebalance()`）。

`--live-check` 实测（2026-10-01，BTCUSDT 120分钟）：

```
✅ 合约 Demo Mode 连通：feeTier=0 canTrade=True 持仓模式=单向
   手续费 maker 2 bp/边、taker 4 bp/边 ⇒ **往返 4 / 8 bp**（现货实测 20 bp，回测假设 5 bp）
   ⚠️ 账户另有 1 个仓位（XAUUSDT），本工具只读写 BTCUSDT，不会碰它们
   取到 505 根已收盘 120分钟 K 线，末根 2026-10-01 06:00 收 83,480.20

   信号目标仓位 = -1
   交易所实际持仓（归一化）= +0.0000
   需调整 +0.0000 → -1：卖出 0.11970000 BTC（约 9,992.58 USDT，minNotional 50）
   下单模式：本地模拟（dry）
```

> 注：上面那句 XAUUSDT 提醒是**当时的**快照；该仓位后来被平掉，账户现已干净。
> 「只按 `symbol` 过滤」这条纪律仍然成立 —— 别因为某次账户为空就改成遍历全部持仓。

**★ 同一时刻切到 `--market spot`，目标仓位是 `+1`** —— 因为现货与合约的 K 线不同（见硬坑 4）。

##### ✅ 最小额实单冒烟：`smoke_order.py`（2026-10-01 / 2026-10-04 两次实测通过）

验证「下单 → 成交 → 持仓回读 → `reduceOnly` 平仓 → 归零」全链路。

```bash
# 只读看计划（不发单）
/usr/local/bin/python3 scripts/smoke_order.py --symbol BTCUSDT
# 真发最小额往返
/usr/local/bin/python3 scripts/smoke_order.py --symbol BTCUSDT --confirm
# 只平掉现有持仓
/usr/local/bin/python3 scripts/smoke_order.py --symbol BTCUSDT --confirm --close-only
```

`BTCUSDT` 过滤规则 `stepSize=0.0001` / `minQty=0.0001` / `minNotional=50`
⇒ 最小可成交量 **0.0006 BTC ≈ 50.3 USDT**。脚本的 `minimal_qty()` 按
`minNotional × 1.15` 反推并向上取整到 `stepSize`（留余量防标记价跳动被拒）。

**实测输出（2026-10-01）**：

```
  [开仓] SELL 0.0006 BTCUSDT
        轮询终态：status=FILLED executedQty=0.0006 avgPrice=83772.900000
        持仓回读：-0.0006
  [平仓] BUY 0.0006 BTCUSDT  reduceOnly=true
        轮询终态：status=FILLED executedQty=0.0006 avgPrice=83775.700000
        持仓回读：0.0
✅ 全链路通过
```

**实测输出（2026-10-04，**开 VPN 的真实环境**，与 launchd 同网络栈）**：

```
过滤规则：stepSize=0.0001  minQty=0.0001  minNotional=50.0
标记价 85,216.3 ⇒ 最小可成交量 0.0006 BTC ≈ 51.13 USDT

  [开仓] SELL 0.0006 BTCUSDT  cid=smoke17911208751
        响应：orderId=28617194702 status=NEW executedQty=0.0000 avgPrice=None
        轮询终态：status=FILLED executedQty=0.0006 avgPrice=85216.200000
        持仓回读：-0.0006
  [平仓] BUY 0.0006 BTCUSDT  reduceOnly=true  cid=smoke17911208792
        响应：orderId=28617194777 status=NEW executedQty=0.0000 avgPrice=None
        轮询终态：status=FILLED executedQty=0.0006 avgPrice=85216.300000
        持仓回读：0.0
✅ 全链路通过：下单 → 成交 → 持仓回读 → reduceOnly 平仓 → 归零   耗时 13.3s
```

⇒ 再次印证「先 `NEW`/`executedQty=0` 再轮询到 `FILLED`」是 Demo 的**常态**而非异常。
且独立回读账户确认 `BTCUSDT / XAUUSDT / ETHUSDT` 三个币种持仓**全部归零**。

**账目核对**（这是最有价值的验证）：

| 项 | 2026-10-01 | 2026-10-04 |
|---|---|---|
| 账户实际减少 | 0.04189164 | 0.04096379 |
| taker 手续费（成交名义 × 4 bp） | 0.04021200（名义 100.53） | 0.04090380（名义 102.26） |
| 价格滑点（卖→买） | 0.00168000（83772.9→83775.7） | 0.00006000（85216.2→85216.3） |
| **残差** | **−3.6e-07** | **−1e-08** |

⇒ ① 市价单**确实按 taker 4 bp 计费**（不是 maker）；② **无隐藏费用**；
③ `reduceOnly` 平仓后精确归零，单向模式方向处理正确；
④ 两次实测**残差都在 1e-7 量级**，记账模型可复现。

**硬约束**（写死在脚本里，不靠调用方自觉）：只碰 `--symbol`；已有持仓默认拒绝执行
（`--allow-existing` 覆盖）；名义超 `--max-notional`（默认 100 USDT）直接退出；
平仓一律 `reduceOnly=True`；默认不发单，必须显式 `--confirm`。

##### ⚠️ 市场单的两个返回坑

1. **Demo 上 `POST /fapi/v1/order` 常先返回 `status=NEW` 且 `executedQty=0`**，
   不是失败 —— 必须轮询 `GET /fapi/v1/order` 到 `FILLED` 再读 `avgPrice`。
   `smoke_order.py:wait_filled()` 就是干这个的。
2. **`reduceOnly` 只有在单向模式下才是「只减不增」**；双向模式下必须用
   `positionSide` 区分，写错会开出反向新仓。

##### 🚨 安全铁律：绝不用 `--confirm-orders` 去「测试」

**2026-10-02 真实事故**：为了验证 `live_check()` 新接的执行分支是否可达，
我跑了一条**自以为安全**的命令：

```bash
# 我的错误推理：现货不能做空 ⇒ 信号 -1 会被映射成 want=0 ⇒ 等于 actual=0 ⇒ 走「无需调仓」直接 return
live_runner.py --live-check --market spot --symbol BTCUSDT --freq 120分钟 --equity 4500 --confirm-orders
```

**前提错了**：现货与合约的 K 线不同（本技能**自己写过的**硬坑 4），
现货源算出的信号是 **`+1`** 而不是 `-1` ⇒ `want=+1 ≠ actual=0`
⇒ **真的买入 0.05299 BTC ≈ 4,497 USDT**。

平仓后净权益减少 **7.404 USDT**（现货往返 20 bp 手续费）。

**⇒ 两条铁律**：

1. **只要命令里带 `--confirm-orders`，就当作「它一定会发单」来对待。**
   想验证分支是否可达，用**读代码 / 写单测 / 打日志**，不要用真实下单权限去试。
2. **不要依赖「信号一定是某个值」这个前提。** 本项目已证：现货与合约的 K 线不同 ⇒
   信号会翻向。把已知的坑当成「这次不会发生」来推理，就是事故的起点。

**账户结构的同类陷阱**（该事故顺带暴露的 bug）：现货 `/api/v3/account`
**没有 `availableBalance` 字段**（那是合约 `/fapi/v2/account` 的），
现货要从 `balances[]` 按计价币找 `free`。
⇒ **现货与合约的差异不只在 K 线，账户返回结构也不同。** 已加 `available_of(acct, f)` 统一。

##### 接入 Binance Demo Mode 时踩到的两个环境坑（2026-10-01）

| 症状 | 根因 | 解法 |
|---|---|---|
| `SSLError: self-signed certificate in certificate chain` | 本机 python.org 3.11.6 的 `ssl.get_default_verify_paths().openssl_cafile` 指向 `/Library/Frameworks/Python.framework/Versions/3.11/etc/openssl/cert.pem`，**该文件不存在** | 显式 `ssl.create_default_context(cafile=certifi.where())`（certifi 2026.06.17 含 `DigiCert Global Root G2`） |
| `-1021 Timestamp for this request is outside of the recvWindow` | 本机时钟比 Demo 服务器**慢约 4.1 秒** | `BinanceDemoClient.now_ms()` 首次调用时测一次偏移，之后用「本地时钟 + 偏移」，不依赖本机对时 |

（`curl` 能通而 Python 不通，是因为 curl 走系统钥匙串、Python 走自带 CA 包 —— 别据此误判成网络问题。）

### ⚠️ 已知限制：无法做长历史回测（样本外做不了）

czsc 的 `CZSC` 默认 `max_bi_num=50`，只保留最近 50 笔对应的 K 线。
`btc_daily.csv` 有 1002 根（2024-01 起），但回测只能用到 2025-05 之后（46 笔）。

**直接构造 CZSC 时可用环境变量解除**（实测有效）：

| 设置 | K 线 | 笔数 | 首笔 |
|---|---|---|---|
| 默认 | 652 | 50 | 2024-12-18 |
| `CZSC_MAX_BI_NUM=10000`（或显式 `max_bi_num=10000`） | **993** | **76** | **2024-01-12** |

**但在 `CzscStrategyBase.backtest` 路径上无效**：两种环境变量写法（大写/小写）都不改变
回测结果（仍 46 笔）。回测走 `czsc-trader` 的 `engine_v2`，该参数未暴露。

⇒ **想用长历史做样本外检验，必须自己写回测循环**
（`CZSC(bars, max_bi_num=N)` + `generate_czsc_signals`），不能依赖现成回测。

### 附带结论：`interval` 的敏感性

`interval`（同类型开仓最小间隔）在细周期上**确实有轻微约束**：
30分钟 在 interval=4 根（7200s）时 1673 笔，2 根（3600s）时 1691 笔（+1.1%）。
但不足以翻转任何结论 —— 影响量级在 1% 上下，而周期选择带来的差异是数量级的。

### 附带结论：`interval` / `timeout` 的敏感性

`Position.interval` 的语义是**同类型**开仓间隔，不是任意两次开仓的间隔
（Rust 源码 `crates/czsc-core/src/objects/position.rs:443`：`同类型开仓间隔时间，单位：秒`）。
「非多即空」策略里同向开仓必然隔着一次反向开仓，所以同向间隔 ≈ 2 倍持仓时间。

- **粗周期基本无约束**：120分钟 从 14400s 一路放宽到 30 天才有反应（348 → 88 → 22 笔）；
  `timeout=120` 与 `timeout=1000` 都是 348 笔
- **细周期有轻微约束**：30分钟 在 interval=4 根（7200s）时 1673 笔，2 根（3600s）时 1691 笔（+1.1%）

⇒ 影响量级在 1% 上下，而**周期选择带来的差异是数量级的**，不足以翻转任何结论。
`crypto_position_params` 按公式推算（interval = 2 根、timeout ≈ 10 天）即落在合理范围。

## 口径说明：回测不涉及本金，输出的是纯收益率

`backtest()` **没有本金参数**（签名只有 `bars` + `sdt` / `emit_signals` / `include_sdt_bar`）。
`盈亏比例` 的定义（`crates/czsc-core/src/objects/position.rs:939`）：

- 做多：`平仓价 / 开仓价 - 1`
- 做空：`1 - 平仓价 / 开仓价`

**纯价格比值，不含本金、不含仓位数量。** 已实测验证：用价格比值重算 15分钟 全部 3490 笔，
与官方列最大偏差 **0.005 bp**（CSV 保留 2 位小数的存储精度）。

⇒ 所以「累计收益」必须**自己声明口径**，两者差别在亏损序列上很大：

| 周期 | 笔数 | 单利（固定仓位） | 复利（全仓滚动） |
|---|---|---|---|
| 15分钟 | 3490 | +37.15% ／ 含费 **−137.35%** | +31.78% ／ 含费 **−76.99%** |
| 120分钟 | 348 | +54.59% ／ 含费 +37.19% | +57.59% ／ 含费 +32.44% |
| 日线 | 35 | +41.45% ／ 含费 +39.70% | +34.22% ／ 含费 +31.90% |

- **单利** = `Σ 盈亏比例` —— 对应「每笔固定仓位」，更贴近实盘
- **复利** = `Π(1 + 盈亏比例) - 1` —— 对应「全仓滚动」

### 本金大小会影响手续费磨损吗？

**比例口径下不影响。** 手续费 = 本金 × 5bp，单笔收益 = 本金 × 收益率，
本金在相减时约掉 ⇒ 磨损率 = `5bp ÷ 收益率`，与本金无关。
（+37.19% 对 1 千和 100 万本金都是同样的百分比。）

**但真实交易中有四个机制会让本金产生实质影响：**

| 机制 | 方向 | 说明 |
|---|---|---|
| **强平** | 使小资金更差 | −137% 在真实账户**不可能出现**，归零前已被强平；杠杆下更早触发 |
| **滑点 / 市场冲击** | 使大资金更差 | 本回测假设**零滑点**，对大资金是乐观偏差；15分钟 每 0.1 天换一次仓，冲击成本尤其敏感 |
| 最小下单量 | 使小资金无法执行 | 币安 U 本位 BTCUSDT 最小 0.001 BTC（≈100 USDT 名义值） |
| 费率档位 | 使大资金更好 | 币安 VIP 按 30 天交易量分级，大资金费率更低（唯一对本金有利的机制） |

⇒ **本回测是「无限流动性 + 固定费率 + 无强平」的理想模型。**
实盘必须叠加上述机制，其中**强平**与**滑点**影响最大。
⇒ 报告任何回测结论时，都要同时给出「口径（单利/复利）+ 是否含费 + 是否含滑点」。

## 踩坑清单

| 坑 | 表现 | 解法 |
|---|---|---|
| `240分钟`/`360分钟` | 四种入口全失败（见 3.5） | crypto 用 `120分钟`，降级而非合成 |
| 中文周期名传给 ccxt | `ValueError: 不支持的时间周期: 日线` | 用 `1d` / `4h` |
| **`format_standard_kline` 静默接受任意 freq** | 30分钟 数据被贴上 120分钟 标签，**无报错无警告** | **一律走 `build_bars`** |
| **回测数据不足 500 根 K 线** | 返回 **0 笔交易**，不报错不告警（日线尤其易踩，需 ≥1.37 年） | 日线拉 ≥3 年；用 `cross_asset_validation.py` 自动扩展 |
| **单标的回测出正期望就下结论** | 假阳性（实测 BTC 120分钟 +10.69 bp，ETH/SOL 反向，合并 −1.30 bp） | 必须跨 ≥3 标的复现 |
| **把 `backtest()` 数字当实盘预期** | 回测硬编码丢弃前 500 根（`executor.rs:119` `INIT_N=500`），实盘无此限制 → 交易数差 13% | 用 `live_parity_test.py` 对账 |
| **用基础周期 K 线喂 `CzscTrader`** | 仓位 FSM 被按基础周期粒度评估（392 → 418 笔，多出 :30 时刻的交易） | 喂**目标周期** K 线 |
| **`pos_changed` 当方法调用** | `TypeError: 'bool' object is not callable` | 它是**属性**，写 `trader.pos_changed` |
| **用 `--fee-bp 5` 当真实费率** | 现货实测 maker=taker=0.1%/边 ⇒ **往返 20bp**；合约 maker 0.02%/边、taker 0.04%/边 ⇒ **往返 4/8bp**。**5bp 不对应任何真实执行方式** | 用 `fee_sensitivity.py` 按 4/8/10/20bp 重算 |
| **回测不扣资金费率** | 回测用**合约价格**却按现货记账；永续每 8h 收付一次。实测影响 30m 0.00 / 60m 0.10 / 120m 0.22 / 日线 3.63 bp | 用 `funding_cost.py` 补算 |
| **拿 CSV 时间戳直接对 UTC** | CSV 是**收盘时间、UTC+8**；资金费结算点是 UTC 00/08/16。不换算会算错资金费 | `t_utc = t_csv − 8h` |
| **在现货模拟盘上跑多空策略** | `demo-api` 的 `permissions=["SPOT"]`，**不能做空**；而 120分钟 多头毛期望仅 ≈0 | 用合约 `demo-fapi.binance.com` |
| **拿现货 K 线喂合约策略** | 两个 Demo 端点的同一根 2h K 线收盘价差 ±50 USDT，**实测能让信号从 +1 翻成 −1** | 回测走 `ccxt_connector` 默认 `币安期货` ⇒ 实盘也必须用合约源 |
| **把「仓位规模」和「权益基准」当成一个数** | `DryRunBroker` 原先只有 `initial_equity`。风险定仓下名义只有权益的 1/5 ⇒ 回撤/日亏损两闸的尺度差 5 倍，20% 回撤闸 10 天内误触发，整段回放只成交 17 笔（真实应 353 笔） | `DryRunBroker` 补 `capital` 参数（另两个 broker 早就有），与 `notional` 分开 |
| **回测里用 `datetime.now()` 当 K 线时间** | 所有 K 线落在真实「今天」⇒ `_roll_day()` 不跨日 ⇒ 日交易次数 / 日亏损两个闸**完全失真**（整段历史当一天，够 12 笔就永久停摆） | 回放时把模块级 `datetime` 换成返回 bar.dt 的子类 |
| **合约账户里遍历平仓** | `/fapi/v2/account` 的 `positions` 含**全部**持仓（实测有 XAUUSDT 仓位），会误伤别人的仓 | 一律按 `symbol` 过滤 |
| **Python 连 Binance 报 `self-signed certificate`** | python.org 3.11.6 的 `openssl_cafile` 指向不存在的 `etc/openssl/cert.pem`（curl 能通，极易误判成网络问题） | 显式 `ssl.create_default_context(cafile=certifi.where())` |
| **签名请求报 `-1021 recvWindow`** | 本机时钟比交易所慢约 4.1 秒 | 用服务器时间对齐（`now_ms()`），别信本机对时 |
| **`fetch_target_bars` 少一列** | `format_standard_kline: missing column 'symbol'` | DataFrame 必须带 `symbol` 列 |
| **用交易所 K 线喂 `CzscTrader`** | 最后一根是**未收盘**的，笔的划分会随盘中价抖动 | 丢掉 `klines` 返回的最后一根 |
| `周线`/`月线`/`3分钟`/`20分钟` 拉数据 | connector 没有对应 period 代码 | `to_ccxt_period` 会明确报错 |
| `get_raw_bars` 返回值 | 以为返回 RawBar 列表 | 返回 **DataFrame**，要过 `build_bars` |
| 手工构造中枢 | `ZS(c.bi_list[-7:])` → `is_valid()=False` | 用 `c.zs_list` |
| `signals list --category 缠论` | 返回 0 个 | category 只有 `kline` / `trader` |
| **用 mock 数据做集成测试** | 全绿但假绿 | mock 是 09:30–15:00 的 A 股日历，7×24 问题测不出来；手工构造连续 K 线 |
| macOS `timeout` | `command not found` | 无 GNU coreutils，别用 |
| **argparse 的 `help` 里写裸 `%`** | `--help` 直接 `ValueError: incomplete format`（argparse 会对 help 做 `%`-格式化），且**只在打印帮助时崩**，平时跑得好好的 | 写 `%%`，或干脆避开 `%` 字面量 |
| 日期格式 | `2022-01-01` 报错 | 必须 `%Y%m%d` |
| 生成 HTML 离线打开 | 空白 | 需联网加载 CDN |

## 配套脚本

`scripts/czsc_toolkit.py` 提供四个子命令，覆盖上面全流程：

```bash
python3 scripts/czsc_toolkit.py fetch    --symbol BTCUSDT --period 1d --sdt 20240101 --edt 20260930
python3 scripts/czsc_toolkit.py analyze  --csv btc_daily.csv --freq 日线
python3 scripts/czsc_toolkit.py backtest --csv btc_30m.csv --freq 120分钟 --fee-bp 5
python3 scripts/czsc_toolkit.py scan     --symbols BTCUSDT,ETHUSDT,SOLUSDT --period 1d
```

`analyze` / `backtest` 支持 `--base-freq`（默认自动推断数据周期）；
数据比目标细时自动合成并打印 `数据周期 30分钟 → 合成 120分钟：17504 根 → 4376 根`。

⚠️ 以上走的是 `czsc` 自带回测，**不含 `risk.py` 的任何风控**。
要评估 `--trail` / `--breakeven-after` / `--take-profit` 这类**风控层参数**，
必须用 `scripts/backtest_risk.py`（带风控层的 CSV 回放，见该脚本小节）。

`scripts/crypto_adapter.py` 是周期适配层（纯函数 + `build_bars`），
`tests/test_crypto_adapter.py` 有 **118 个测试**，其中包含：
- 从 `ccxt_connector` **源码**解析真实支持周期，断言映射表不越界
- 用 7×24 连续 K 线做负向对照，断言 `CZSC_UNUSABLE_CRYPTO` **恰好等于**实测失败集合

```bash
cd ~/.workbuddy-ai/skills/czsc-chan-analysis && /usr/local/bin/python3 -m pytest tests/ -q
```

### `scripts/cross_asset_validation.py` —— 跨标的证伪（强烈建议每次回测都跑）

单标的的正期望极易假阳性。这个脚本用同一信号跑多标的，**只要有一个标的反向，
就不能称为「策略有效」**：

```bash
python3 scripts/cross_asset_validation.py \
    --symbols BTCUSDT,ETHUSDT,SOLUSDT \
    --periods 30分钟,60分钟,120分钟,日线 \
    --sdt 20250930 --edt 20260930 --fee-bp 5 --outdir ./cross
```

输出每个组合的明细 CSV、`summary.csv`，以及每个周期「合并多标的」的
t 检验 + bootstrap CI + **同号判定**。

脚本会自动为粗周期扩展历史（日线需 500 根预热，见上文「预热期」一节），
并在某标的返回 0 笔交易时提示原因。

实测结论：**四个周期无一「三币同号」**，120分钟 合并净期望 **−1.30 bp**，
BTC 的 +10.69 bp 是孤例。

### `scripts/fee_sensitivity.py` —— 真实费率敏感性（**每次回测后必跑**）

```bash
/usr/local/bin/python3 scripts/fee_sensitivity.py --dir <含 cross_final/ 的目录>
```

把 5bp 假设换成 4/8/10/20 bp 四档，逐 (标的 × 周期) 与三币合并重算净期望，
并输出多空拆解。**实测：20bp 下四个周期全负；8bp 下 3/4 为负。**

### `scripts/funding_cost.py` —— 资金费率成本（**回测从未计算的一项**）

```bash
/usr/local/bin/python3 scripts/funding_cost.py --dir <含 cross_final 的目录> --fee 8
```

拉取主网 `fapi` 公开的资金费率历史（分页 + 磁盘缓存），按每笔交易的持仓区间求和，
按多空方向定符号（多头付、空头收），输出「手续费 + 资金费」后的净期望。

**⚠️ 时区**：CSV 时间戳是 **K 线收盘时间、UTC+8**；资金费结算点是 **UTC 00/08/16**。
脚本内部已做 `t_utc = t_csv − 8h`。

**实测**：资金费均值 30m 0.00 / 60m 0.10 / 120m 0.22 / 日线 3.63 bp ——
多空基本对冲（多头均 +0.17 bp 付费、空头均 −0.21 bp 收费），量级小。

### `scripts/binance_demo.py` / `scripts/binance_futures_demo.py` —— 模拟盘客户端（纯标准库）

```bash
/usr/local/bin/python3 scripts/binance_futures_demo.py --probe --symbol BTCUSDT   # 合约（推荐）
/usr/local/bin/python3 scripts/binance_demo.py --probe                            # 现货
```

凭证读 `~/.workbuddy-ai/secrets/binance-demo.json`（**不进工作区**）。**同一个 key 两个端点通用。**
内含 `now_ms()`（服务器时间对齐）与 `_ssl_context()`（certifi）两处环境适配。

合约客户端额外封装：`position_amt(symbol)`（**只读指定 symbol**）、`commission_rate`、
`set_leverage`、`dual_side`。

### `scripts/live_loop.py` + `scripts/risk.py` —— 常驻轮询（无人值守）

```bash
# 单次 tick（测试用，不发单）
/usr/local/bin/python3 scripts/live_loop.py --symbol BTCUSDT --freq 120分钟 --once
# 常驻 dry（只读交易所，下单在本地模拟）
/usr/local/bin/python3 scripts/live_loop.py --symbol BTCUSDT --freq 120分钟 --equity 4500 --poll 60
# 常驻 + 真发单（⚠️ 先跑够 dry）
/usr/local/bin/python3 scripts/live_loop.py --symbol BTCUSDT --freq 120分钟 --equity 4500 --confirm-orders
# 风险优先定仓（借鉴实盘系统；⚠️ 与回测的固定名义口径不可比）
/usr/local/bin/python3 scripts/live_loop.py --symbol BTCUSDT --freq 120分钟 --equity 4500 \
    --sizing risk --risk-pct 1.0 --daily-loss-cap 5.0
```

**五条设计要点**：

1. **按已收盘 K 线的 `dt` 去重** —— 信号只在 K 线收盘时变（120分钟 ⇒ 每 2h）。
   轮询（默认 60s）远密于信号频率 ⇒ **绝大多数 tick 什么都不做，这是预期行为**。
2. **预热不下单** —— 冷启动喂 500 根只把状态机推到位；真正调仓交给 `tick()`，
   每一笔都过风控。
3. **K 线缺口必须阻塞** —— `risk.check_bars_continuity()` 校验窗口内部连续性，
   不连续 ⇒ 本轮**不推进信号状态**、告警、计数。
4. **状态落盘 + 热启动** —— `trader_state.bin`（`CzscTrader.dump_state()`，免重放）
   + `loop_state.json`（含**风控状态**，否则重启就能绕过熔断）。
5. **对账** —— 每轮比对本地持仓 vs 交易所真实持仓，漂移 > `DRIFT_TOL` 就告警。
   ⚠️ **dry 模式跳过对账**：dry 从不下单 ⇒ 交易所恒为 0 ⇒ 只要本地有仓就必然「漂移」，
   是 100% 误报，会把真正的漏单告警淹掉。要对账只能用 `--confirm-orders`。

**风控七道闸**（`risk.py`，纯逻辑、可单测、不碰网络）：

| # | 闸 | 触发 | 动作 |
|---|---|---|---|
| 0 | 保证金（启动前） | `名义 / 杠杆 > 可用余额` | **拒绝启动**，退出码 2 |
| 1 | 峰值回撤熔断 | 权益从峰值回撤 ≥ `--max-drawdown`（默认 20%） | 平仓 + **停机**，退出码 4 |
| 2 | 单笔止损 | 单笔浮亏 ≥ `--max-loss`（默认 5%，相对**名义**） | 平仓 |
| 3 | 日交易次数 | 当日成交 ≥ `--max-trades-day`（默认 12） | 当日不再开新仓 |
| 4 | 名义上限 | 单笔名义 > 权益 × `--max-notional-pct` | 拒绝该笔 |
| 5 | **当日亏损上限** | 当日亏损 ≥ 当日起始权益 × `--daily-loss-cap`（默认 5%） | 当日停止开新仓 |
| 6 | **连亏降档** | 连亏 ≥ `--degrade-after-losses`（默认 3） | 风险降到 `--degrade-factor` 倍 |

闸 5、6 与「风险优先定仓」借鉴自知原在跑的实盘系统
（`~/Documents/Codex/.../trading_bot/autotrade.py` 的 `RISK_MODELS` /
`determine_model_and_phase` / `position_params`）。原系统用 defensive/balanced/aggressive
三档模型切换；本策略是**单标的单仓位**，不需要多模型 ⇒ 简化为「连亏降档 + 日亏损上限」。
**核心的「风险优先定仓」原样保留。**

**闸 1 与闸 5 是互补的，不是重复**：峰值口径抓不到「今天一天亏掉 30% 但还没跌破历史峰值」；
当日口径抓不到「连续 5 天各亏 5%」。**两个都要有。**

**`--risk-pct` 与 `--daily-loss-cap` 是一对，不可独立调**：
每笔到止损都亏 `权益 × risk_pct`，则满仓 N+1 笔时 `(N+1) × risk_pct ≤ cap`
⇒ **槽位数 = floor(cap / risk_pct)**。实盘系统的对应关系：
defensive 1%/2% → 2 槽、balanced 1%/5% → 5 槽、aggressive 3%/8% → 2 槽。

**`--sizing risk` 会连带应用「强平安全杠杆」**：`risk_first_notional()` 算出
`止损% × 杠杆 ≤ 0.9`（默认 5% ⇒ 18×），这个杠杆**真的会被用于保证金校验与 `set_leverage`**，
否则止损与强平会撞在一起。`--leverage` 显式给出时以它为准；
`fixed` 定仓下不动账户杠杆设置（保持只读）。

**熔断是单向的**：一旦触发就置位并落盘，**重启不会恢复交易**（退出码 3），
必须人工确认后清理 `loop_state.json` 里的 `halted` 才可恢复。
自动恢复等于把熔断变成「暂停」，那就失去意义了。

**平仓永远放行** —— 不受日交易次数与名义上限约束（止损/熔断时必须能出来）。

#### 七条「看起来对、其实会失效」的实现陷阱（2026-10-02 / 10-03 / 10-04 / 10-05 实测踩到）

1. **名义上限的基准不能用浮动权益，更不能用 `notional`**。
   固定名义下，首笔往返亏 8 bp 就让 `equity (4496.4) < notional (4500)`
   ⇒ 此后**每一笔**都被「名义超限」拒掉，循环等于停摆。
   ⇒ 当时用 `max(equity, notional)` 兜底，**但这个补丁只写进了 `fixed` 分支**。
   **2026-10-04 补完**：`risk` 定仓下 `notional` 只有权益的 1/5（1% ÷ 5%），
   而 `equity()` 当时返回的正是 `notional` ⇒ 「权益」与「名义」**塌缩成同一个数**，
   `max_notional_pct=100%` 的上限退化成**恰好等于需求名义**（900 vs 900），
   手续费一扣就超限 ⇒ **交易一笔即永久停摆**
   （实测：费用 0 时放行，0.72 起全部拒绝）。
   **根因是 `equity()` 把「单笔仓位规模」当成了「风控权益基准」** ——
   修法是把两者拆开：Broker 新增 `capital` 字段（默认 = `notional`，
   故固定名义下行为完全不变），`equity() = capital + realized − fees + 浮动`，
   而 `_floating()` 仍按 `notional` 缩放；`live_loop._make_broker()` 传
   `capital=--equity`，`initial_equity` 也改成 `--equity`。
   ⇒ 副作用一并修正：`risk` 下日亏损上限从 `900 × 5% = 45` 回到 `4500 × 5% = 225`，
   **槽位从 1 恢复到文档写的 5**。回归测试见
   `tests/test_live_loop.py::test_broker_equity_uses_capital_not_notional`。
2. **`broker.mark(price)` 必须每轮都调**，不能只在「有新 K 线」时调。
   否则首个无新 K 线的 tick 里 `_last` 仍是 0，`_floating()` 拿价格 0 去算 ——
   实测把 4,453.72 算成 **9,000.00**（`pos=-1` 时 `0/entry-1 = -1`，负负得正）。
3. **平仓必须走 `_rebalance()` 而不是直接 `broker.rebalance()`**。
   前者才把已实现盈亏回喂 `risk.on_close()`；绕过它 ⇒ 止损造成的亏损进不了
   `daily_loss` ⇒ **闸 5 永不触发**。
   反之，**从空仓开新仓不能记账** —— 那也会产生手续费，但计进去会让
   `consecutive_losses` 每次开仓都 +1，「连亏 3 笔降档」变成「开 3 次仓降档」。

记账口径 = `Δ(已实现盈亏 − 累计手续费)`。用「已实现权益」增量而非毛盈亏，
是因为**手续费必须计入当日亏损**（taker 4 bp × 往返不是零头）。

4. **风控闸不能写在「有新 K 线」分支之后**。原实现是 `if not new: return` 在前、
   止损/熔断检查在后 ⇒ 止损最晚要等下一根 K 线才检查（120分钟 下 **最多晚 2 小时**），
   而且**把轮询调到 60s 也毫无改善** —— 现象上很像「轮询根本没用」。
   ⇒ 拆成两层：**风控层**（止损 / 熔断 / 日亏损上限）**每轮都跑**，只需
   price + position + equity 三个量；**信号层**才受 K 线闸约束。
5. **`state.target` 必须在 `trader.update()` 之后读**。写在前面会让目标**晚一根
   K 线**。实测 A/B（真实数据）：BTC 权益 4,276.69 → 6,162.26（**+1,885.57**，
   约合账户 42%），但 ETH **−167.95**、SOL **+267.66** —— **符号不一致**，
   说明它是**错误信号**而非系统性偏移；**只看总收益根本发现不了**，
   必须用 `live_loop_parity.py` 逐笔对账才能抓到。
6. **`fixed` 定仓不会改动账户杠杆 ⇒ 止损可能与强平撞在一起**（2026-10-04 实测）。
   `fixed` 的 `_effective_leverage()` 返回 `None` ⇒ **沿用账户现值**。
   实测该账户为 **20×**，而单笔止损是 `--max-loss 5` ⇒
   `5% × 20× = 100% 保证金`，扣掉维持保证金（~0.4%）后**强平约在 4.6% 处先触发**
   ⇒ **止损永远等不到**，保护形同虚设（现象上「止损明明配了却从没触发过」）。
   `--sizing risk` 会自动把杠杆设成 **18×**（`5% × 18× = 90% ≤ 90%`）从而避开；
   **要保住回测可比的固定名义口径，就必须显式 `--leverage 18`**（此时每笔风险
   5% 权益 = 全天额度，槽位只有 1）。
7. **交易所返回的是字符串，`float(r.get("x") or default)` 的 `or` 永远不会兜底**
   （2026-10-05 实盘首笔踩到）。Demo 的 `POST /fapi/v1/order` **常先返回
   `status=NEW` 且 `executedQty="0.0000"`**（不是失败），而 `"0.0000"` 是
   **非空字符串 ⇒ 真值** ⇒ `or` 短路失效，`float("0.0000")` 直接得 0。
   后果：真实成交 **0.0103 BTC** 被记成 `qty=0`、`fee=0`、开仓价退回 K 线收盘价
   （86,580 而非真实的 86,391.70），日志打成
   `✅ 买入 0 @ 86,580.00  fee=0.0000  权益=4,500.00`
   —— **看起来像下单失败，其实成交了**；且 `fees_paid` 漏计
   ⇒ 当日亏损口径系统性低估。
   ⇒ **两手都要做**：
   (a) **必须轮询到终态**再读成交明细 —— 已上收为
   `BinanceFuturesDemoClient.wait_filled()`（`smoke_order.py` 也改为调它）；
   (b) 字段解析一律走 `live_runner._num()`（先 `float()` 再 `or` 兜底），
   且 **拒单/撤单（`REJECTED`/`CANCELED`/`EXPIRED`）绝不能当成交**
   —— 否则会凭空多出一个仓位、并漏记风控。
   回归测试：`tests/test_live_runner.py`（6 条）。

#### 实测验证（2026-10-02 全程 dry，**未发任何订单**；2026-10-04/05 实单补验，末三行为实盘链路）

| 场景 | 结果 |
|---|---|
| 冷启动 | 预热 505 根，末根 2026-10-02 00:00 收 84,863.80，目标 +1 |
| 热启动 `--resume` | 恢复 702,987 bytes 快照，不再重放 |
| 新 K 线检测 + 调仓 | 检测到 2 根新 K 线 → 买入 0.053 @ 84,863.80，fee 1.7991（= 4500 × 4bp ✅） |
| 回撤熔断 | 注入峰值 12,000 ⇒ 回撤 62.5% ⇒ **熔断 → 平仓 → 退出** |
| 熔断态重启 | 恢复 `halted=True`，**拒绝交易**，退出码 3 |
| 保证金校验 | `--equity 200000` → 拒绝启动（需 10,000 > 可用 4,521） |
| 多轮循环 | `--max-ticks 3 --poll 1` 正常 |
| **真实新 K 线端到端**（1分钟，26 tick） | 冷启动 505 根 → 新 K 线 03:02 → 买入 0.0527 @ 85,312.20，fee 1.7984（= 4,496 × 4bp ✅）；心跳显示「当日亏损 0.00/225.00」（= 4500 × 5% ✅） |
| **止损 → 记账 → 日亏损上限**（1分钟，3 tick） | 注入开仓价 90,000 ⇒ 浮亏 5.18% ≥ 5.00% ⇒ 止损平仓，记账 `-234.9567`（= 已实现 −233.25 − 手续费 1.7067，**精确吻合**）⇒ 连亏 1 笔，当日亏损 5.22% ≥ 5.00% ⇒ **后续开仓被闸 5 拒绝** |
| **风控状态跨重启** | `--resume` 后当日基准仍是 **4,500.00**（未被浮亏后的 4,265 覆盖）⇒ 日亏损上限**不会因重启而重置** |
| **`--sizing risk`** | 名义 4,500 → 900（风险 1% ÷ 止损 5%）；杠杆 **18×**（止损 5% × 18× = 90% ≤ 90%）；保证金校验按 18× 走 |
| **launchd 参数复现（冷启动）** | state 空目录 + `--resume` **不崩**：重建 505 根，末根 2026-10-03 12:00 收 84,798.20，退出码 0 |
| **launchd 参数复现（热启动）** | 第 2 次运行 → `♻️ 热启动：恢复状态快照（683,604 bytes），last_bar=2026-10-03 12:00:00，熔断=否` |
| **launchd 端到端（真实环境，开 VPN）** | 服务自动重试成功：`state=running, pid=39588, runs=2`；日志 20:34 写入「可用 4,521.22 / 热启动 683,604 bytes / **新 K 线 ×11** / 🧪 买入 0.0527 @ 85,230.00，fee=1.7966」；state 落盘 `pos=1.0 entry=85230.0 n_orders=1` |
| **launchd 故障自愈（VPN 未开）** | 崩溃 `网络错误: timed out`（退出码 1）⇒ `ThrottleInterval 600` **抑制了重启风暴**（`state=spawn scheduled, active count=0`）⇒ VPN 就绪后的第一个重试窗口**自动恢复**，无需人工 kickstart |
| **整链路逐笔对账** | `live_loop_parity.py` 3 symbol × 120分钟 **逐笔完全一致**；`--lag` 自检检出 696/696 错位 |
| **实单冒烟（2026-10-04，VPN 环境 = launchd 同网络栈）** | `smoke_order.py --symbol BTCUSDT --confirm` **全链路通过**：SELL 0.0006 @ 85,216.20 FILLED（orderId 28617194702）→ 回读 −0.0006 → `reduceOnly` BUY 0.0006 @ 85,216.30 FILLED（orderId 28617194777）→ 回读 0.0；耗时 13.3s；账户 4,521.21683455 → 4,521.17587076（−0.04096379 = 手续费 0.04090380 + 滑点 0.00006，**残差 1e-8**）；独立回读三币种持仓全部归零 |
| **`--sizing risk` 风控基准（2026-10-04，修复前后对比）** | 修复前：`notional=900` 被当成权益 ⇒ `equity()=900`、日上限 45、**槽位 1**，且费用 ≥0.72 时闸 2 全部拒绝（**一笔即停摆**）；修复后：`equity()=4500`、日上限 225、**槽位 5**，费用 0/0.72/2.16/20.0 全部放行。`fixed` 口径完全不变 |
| **实盘首笔（2026-10-05，`--confirm-orders` 常驻）** | 热启动 → 交易所持仓为准把 dry 时代的 `pos=1.0` **清成 0** → 检测到新 K 线（末根 2026-10-05 00:00 收 86,580）→ **真实下单**：`czsc17911704541` `BUY MARKET 0.0103` **FILLED** @ **86,391.70**，名义 889.85 USDT、保证金 49.44（**18×**，杠杆已由 `set_leverage` 从 20× 改过来）；账户 `4,521.17587076 → 4,520.81993696`（**−0.35593 = 889.83 × 4bp，精确吻合**）；全账户仅此一笔持仓 |
| **实盘首笔的日志 bug（同日修复）** | 同上那笔成交，日志却打成 `✅ 买入 0 @ 86,580.00  fee=0.0000  权益=4,500.00` —— 见陷阱 7（字符串真值陷阱 + 未轮询终态）。修复后用 `wait_filled` 复读该订单：`FILLED / executedQty=0.0103 / avgPrice=86391.7 / cumQuote=889.834510` ✅ |
| **兜底保护单实盘冒烟（2026-10-05，真持仓 +0.0103 BTC）** | 挂 `STOP_MARKET @ 73,396.80`（−15%，绝不可能触发）→ 交易所回读 `orderType=STOP_MARKET trigger=73396.8 algoStatus=NEW closePosition=True qty=0.0` ✅ → 撤单后剩 0 张 → 同价重挂两次仍只有 1 张（幂等，不撞 `-4045`）→ 清空。**持仓全程未被触碰**（`+0.01030000`）。同批顺带清掉 1 张历史残留 algo 单 |
| **移动止损 dry 验证（2026-10-08，state 副本，不碰实盘）**<br>（历史：该配置已于 10-15 回退为 `--trail 0`，见下节回测结论） | 用 plist 完整参数（含 `--trail 5`）跑 `--once`：`best_price=83,082.4` ⇒ 策略止损从 90,540.66（初始）收紧到 **87,236.52**（移动）、`stop_kind` 落盘为「移动」；兜底单从写死的 92,696.30 改为**跟随**的 `STOP_MARKET @ 89,417.40`（= `87,236.52 × 1.025`）。新日志格式：`🛡 兜底止损：在**策略止损价**之外再宽 2.50%（倍率 1.5×、策略止损 5.0%）` |

`pytest tests/` **253 passed**，按文件：

| 文件 | 用例数 | 覆盖 |
|---|---|---|
| `test_crypto_adapter.py` | 118 | 周期映射 / 降级 / 重采样 / 时间戳推断 |
| `test_risk.py` | 72 | 五道闸 + **保本/移动止损/固定止盈** + **杠杆安全** + 持仓级状态落盘 |
| `test_live_loop.py` | 44 | 状态落盘 / 平仓记账 / **tick 分层顺序** / 重入冷却 / **兜底单跟随策略止损 + 节流与自愈** / **冷启动交易所不可达的报错与退出码** |
| `test_live_runner.py` | 19 | 成交回报（字符串真值 + 轮询终态）/ **数量空间判定** / Algo 参数守卫 / 兜底单 / **日志价 == 发单价** |

> 沙箱内直接跑会因 `sitecustomize.py` 的 mkdir broker 报 11 个 `PermissionError: EEXIST`；
> 用 `env -u PYTHONPATH /usr/local/bin/python3 -m pytest tests/ -q` 可拿到干净的 253 passed。

##### 已修：归一化仓位不得与整数目标做精确相等比较（2026-10-05）

**症状**：`actual_position()` 归一化后**永远不等于**整数目标仓位。

实盘回填走 `round(amt × price / notional, 4)` —— 受 `stepSize` 取整与价格波动影响，
回不到整数。实测首笔成交 0.0103 BTC：在 86,580 价位归一化成 **0.9909**、
在 86,247 价位是 **0.9871**、在 86,221 价位是 **0.9868**，而目标 `target` 恒为 **1.0**。

⇒ `tgt != self.broker.position()` **必然为真**，后果有三：

1. 每个新 K 线 tick 都白跑一遍风控闸（调 `pre_trade`）；
2. 该 tick 的 `_reconcile()` 漂移检查被**跳过**；
3. 进入 `_rebalance()` 后，`_amt(tgt, 现价)` 与 `_amt(_pos, 开仓价)` **两个价格不同源**
   ⇒ 算出的 delta **不是 0**（实测 **+0.0002 BTC / 17.25 USDT**）。

**⚠️ 这里曾有一个错误结论，2026-10-05 离线复刻推翻：**
原来写的是「`_amt(1.0) == _amt(0.9909)` ⇒ `delta == 0` ⇒ 不会重复下单」。**错的。**
真正挡住那笔单的是 **`minNotional` 闸**（17.25 < 50.00），不是 `delta == 0`
—— 两者可靠性不同级。**教训：别用「两个数应该相等」推结论，
要把公式两边的取值来源分别写出来。**

**⇒ 由此暴露一条真隐患**：delta 随价格漂移线性增长。
令 `900×(entry−price)/entry > 50` 得 **price < 0.944 × entry**（跌 5.6%）
⇒ 若价格跌破开仓价 5.6%，循环会真的下单「补仓到恒定名义」。
而单笔止损在 **5%** 触发 ⇒ 只差 0.6 个百分点。做空同理（涨 5.6%）。
原实现只是**侥幸**没撞上。

**修复（2026-10-05 二次修正，`live_runner.py` + `live_loop.py`）**：

第一版修复引入了 `POS_TOL = 0.5` 的**容差比较**，后来发现容差是错的抽象 ——
「容差多大算噪声」永远说不清，而且判定与执行是**两份口径**，迟早漂移。
现在改成**判定与执行共用同一份净下单量**：

```python
# live_runner.py —— 唯一的净下单量口径，needs_rebalance() 与 rebalance() 共用
def _net_amt(self, target, price):
    if target == self._pos:
        return 0.0
    return self._desired_amt(target, price) \
        - self._amt(self._pos, self._entry or price) * (1 if self._pos > 0 else -1)

def needs_rebalance(self, target, price):
    delta = self._net_amt(target, price)
    if delta == 0:
        return False
    return target == 0 or abs(delta) * price >= self.f["minNotional"]
```

三处配套修正：

1. **`_desired_amt()` 锁定规模** —— 目标量**只在方向变化时**按现价重算，
   方向不变就锁定。这直接掐死了「delta 随价格漂移增长」那条隐患
   （原实现跌破开仓价 5.6% 就会补仓，而止损在 5%，只差 0.6pp），
   也与回测口径自洽（回测是「开仓定规模，持有到反向信号」）。
2. **`actual_position()` 的分母锚在 `_entry`，不锚现价** ——
   一笔正常建立的满仓恒为 ≈±1，与行情无关（实测 0.0103 BTC @ 86,349.27 ⇒ **0.9882**）。
3. **`_flatten()` 平仓前先从交易所同步真实持仓** —— 否则交易所侧兜底单已先成交时，
   本地还以为有仓，再发一张「平仓」单会在空仓账户上**开出反向新仓**。

顺带修掉两处**同类的落盘缺口**（`run()` 只在 `action != "idle"` 时保存）：
- 「无需调仓的新 K 线 tick」现在显式 `_save_snapshot()` —— 否则
  `trader.update()` 推进的状态机与 `last_bar_dt` 会丢，**重启后重放这些 K 线**；
- 「风控拒绝」分支同理（原先也不落盘）。

> ⚠️ 但 `state.pos` 落盘的仍是**归一化浮点**（0.9882），不是整数。
> 这是有意的：它记录的是「交易所真实持仓的归一化值」。
> 判定一律走 `needs_rebalance()`，**不要再引入容差或精确相等比较**。

> 顺带删掉了一处死代码：`tick()` 里 `actual = self.broker.actual_position(price)`
> 赋值后从未被使用 —— 而它是**每 tick 一次签名端点调用**（1440 次/天），
> 在签名端点不稳时纯属浪费配额。

#### ★★ 止损 / 止盈 / 仓位风险管理全貌（2026-10-05 补齐）

##### 三层止损（**兜底在交易所，策略在进程内**）

| 层 | 位置 | 触发价 | 何时生效 |
|---|---|---|---|
| **兜底止损** | **交易所**（`STOP_MARKET` + `closePosition`） | **策略止损价**再宽 2.5% | **进程死了也在** |
| 策略止损 | 进程内（`risk.check_stop_loss`） | `entry × (1 ∓ 5%)`，会被保本/移动止损上移 | 正常路径 |
| 保本止损 | 进程内 | 浮盈 ≥ 阈值后抬到 `entry ± 0.12%` | 默认**关闭** |
| **移动止损** | 进程内 | `best_price × (1 ∓ trail%)` | **关闭**（10-15 回测证明有害，见下节） |

**为什么必须有交易所侧那一层**：本策略的止损原本是**纯进程内**检查，
进程一停就完全失效。2026-10-05 实测：服务停机约 40 分钟，
那笔 `0.0103 BTC` 持仓**裸奔** —— `openAlgoOrders` 返回 `[]`，一张保护单都没有。
兜底价**故意设得比策略止损宽**，保证正常运行时进程内止损先触发，
兜底单只在「进程不在」时兜住。更宽的代价是进程死掉时多亏一点 —— 这是保险的必然成本。

```bash
--stop-backstop-mult 1.5     # 兜底 = 策略止损价再放宽 (1.5-1)×5% = 2.5%；设 0 则完全不挂（不建议）
```

⚠️ **兜底必须「跟随」策略止损，不能写死在入场价上**（2026-10-08 修）。
旧实现按 `entry × (1 ∓ 7.5%)` 算固定价，`plan` 只被用来取 `take_price`、
**止损价被完全忽略** ⇒ 开了移动止损后进程一停，保护就退回固定位置 ——
**等于关机后移动止损白开**。现在改成「策略止损价 ± `(mult−1) × max_loss%`」，
跟着策略止损一起移动。配套副作用：兜底价会随 `best_price` 变化，
所以指纹比较**必须用取整后的价**，否则 tick 以下的尾数抖动会触发无谓重挂
（60s 轮询下这是每天几千次的差别）。

##### ⚠️ 条件单必须走 Algo Order API（2025-12-09 起）

往 `/fapi/v1/order` 发 `STOP_MARKET` 会得到
`-4120 Order type not supported for this endpoint`。新契约见 `binance_futures_demo.py`
的 `algo_order()` docstring，要点：

- 端点 `POST /fapi/v1/algoOrder`；列挂单 `GET /fapi/v1/openAlgoOrders`（**裸列表**）；
  撤单 `DELETE /fapi/v1/algoOrder`（**没有批量端点**，`/fapi/v1/algoOrders` 实测 404）
- 四处改名：`stopPrice`→**`triggerPrice`**、`clientOrderId`→**`clientAlgoId`**、
  响应 `orderId`→**`algoId`**、响应 `status`/`type`→**`algoStatus`**/`orderType`
- 必须带 `algoType=CONDITIONAL`；`triggerPrice` 按 `tickSize` **严格**校验（`-1111`）
- **`closePosition=true` 实测可用**（返回 `GTE_GTC` + `quantity="0.0000"`）——
  有第三方指南说它不支持，**是错的**。用它才能「自动跟随仓位、不留残仓」
- ⚠️ 条件单**既不设 `reduceOnly` 也不设 `closePosition` 是危险的**：触发时可能反向开仓。
  代码里直接拒绝这种组合
- 每 symbol 上限 **10 张** algo 单（`-4045`）⇒ 空仓必须撤掉兜底单

##### 止盈与保本 / 移动止损（**默认全部关闭**）

```bash
--take-profit 0         # 固定止盈 %。⚠️ 会封顶上行，与「持有到反向信号」冲突最大
--breakeven-after 0     # 浮盈达此 % 后止损抬到开仓价 + 手续费缓冲
--trail 0               # 移动止损：从最有利价回撤此 % 离场（**实测有害，见下节**）
--reentry-cooldown 0    # 止损/止盈离场后 N 分钟不再开新仓
```

**为什么默认全关**：本策略的出场是**反向信号**，回测口径是「开仓后一直持有到反向信号」。
加任何一项都会**偏离回测口径**，必须重跑回测验证，不能凭「感觉更安全」打开。

其中 **保本止损最需要配 `--reentry-cooldown`**：它会造成
「被噪音打掉 → 信号仍是原方向 → 立刻重入 → 再被打掉」的反复进出，
而 120分钟 周期下每根 K 线都可能重入一次 ⇒ 手续费会失控。
冷却期挡的正是这段「信号滞后窗口」。**平仓永远不受冷却约束。**

##### ★★ 移动止损的回测对照结论：**已改回 `--trail 0`**（2026-10-15）

2026-10-08 按「感觉更安全」开了 `--trail 5`，当天就写了「必须重跑回测验证」。
10-15 补跑完了，**结论是反的：这个策略上移动止损是净负收益，且宽度越紧伤得越狠。**
当天已按结论把 plist 改回 `--trail 0`（该参数从未生效过，见文末行动项）。

跑法：`scripts/backtest_risk.py`（带风控层的 CSV 回放，见该脚本小节）。
数据 2025-09-30 → 2026-09-30（120分钟，预热 500 根，比 3876 根），
`--sizing risk --equity 4500 --max-loss 5`（与 plist 同口径），
`--max-drawdown 100` 放开熔断以免序列被截断。

**① 三种采样口径 × 3 标的的收益率**

| 采样 | 标的 | trail=0 | trail=5 | Δ |
|---|---|---|---|---|
| `close`（每根一个收盘价，**零假设但低估触发**） | BTC | +6.58% | +5.35% | −1.23 |
| | ETH | −6.80% | −6.71% | +0.09 |
| | SOL | −6.93% | −6.50% | +0.43 |
| | **均值** | | | **−0.24 pp** |
| `ohlc/hl`（补盘中极值，先高后低） | BTC | +4.12% | +0.10% | −4.02 |
| | ETH | −11.49% | −28.82% | −17.33 |
| | SOL | −19.40% | −43.31% | −23.91 |
| | **均值** | | | **−15.09 pp** |
| `ohlc/lh`（先低后高） | BTC | +7.31% | −3.96% | −11.27 |
| | ETH | −14.02% | −48.38% | −34.36 |
| | SOL | −16.60% | −43.58% | −26.98 |
| | **均值** | | | **−24.20 pp** |

> **为什么要跑 `ohlc`**：`close` 口径每根 K 线只喂一个价，`best_price` 只按收盘价推进，
> 会**低估**移动止损的触发频率（实测只触发 7/22/23 次）。实盘每 60s 采样一次，
> 2 小时 120 个点 ⇒ 真实触发次数在 `ohlc` 那一档（32/101/121 次）。
> **`close` 的「−0.24pp」是采样伪影，`ohlc` 的 −15 ~ −24pp 才是实盘量级。**
> `hl` / `lh` 两种顺序对多空的作用相反 ⇒ 两者夹出的区间才是诚实的估计。

**② 宽度扫描：没有可用档位**（均值 Δ vs `trail=0`，pp）

| trail | `close` | `ohlc/lh` | `ohlc/hl` | 移动止损触发（BTC/ETH/SOL） |
|---|---|---|---|---|
| 0 | — | — | — | 0 / 0 / 0 |
| **5** | −0.24 | **−24.20** | **−15.09** | 33 / 101 / 121 |
| 8 | −0.44 | −3.39 | −1.98 | 2 / 10 / 11 |
| 10 | +0.14 | −1.59 | −0.38 | 1 / 3 / 5 |
| 15 | 0.00 | −0.54 | −0.51 | 0 / 0 / 2 |

⇒ **单调**：越紧越伤。而**宽到不伤收益时它已经形同不存在**（触发 0–2 次）。
「选一个合适的宽度」在本策略上无解 —— 这是「早出场」与「信号出场」争夺同一件事的必然结果。

**③ 机制：移动止损锁的不是利润，是「砍短盈利 + 多出亏损」**

拆到逐笔（`ohlc/lh`，SOL / BTC）：

| | 平仓次数 | 盈利笔数（均） | 亏损笔数（均） | 毛利 / 毛亏 | 手续费 |
|---|---|---|---|---|---|
| SOL trail=0 | 430 | 189（**+20.26**） | 241（−19.05） | +3,829 / −4,591 | 193.72 |
| SOL trail=5 | 504 | 201（**+16.97**） | **303**（−17.71） | +3,410 / **−5,366** | 227.02 |
| BTC trail=0 | 354 | 166（**+15.40**） | 188（−11.85） | +2,556 / −2,228 | 159.52 |
| BTC trail=5 | 379 | 175（**+14.08**） | **204**（−12.92） | +2,463 / **−2,637** | 170.77 |

两个方向同时变坏：
1. **均盈被砍 9–16%** —— 趋势里正常回撤 5% 就走人，尾部收益拿不到；
2. **亏损笔数 +9 ~ +26%** —— 提前离场后**信号没变**（缠论要等新 K 线才可能转向），
   循环立刻按同一信号重入 ⇒ 一次持仓被拆成多次，每次都重新暴露在 5% 初始止损下。

⚠️ 还有一条容易忽略的：`best × 0.95` 要**高于开仓价**，需要先浮盈 **> 5.26%**。
浮盈不到 5.26% 就回撤 5%，移动止损是在**亏损位上**离场 —— 它锁的不是利润。

**④ 局限（不要过度外推）**
- 只测了 **120分钟** 一个周期（实盘就是这个）。其他周期未验。
- `ohlc` 的 H/L 顺序是假设；真实路径未知 ⇒ 只能给区间，不能给点估计。
- 未建模滑点、资金费率；手续费用 `DryRunBroker` 的 5 bp/往返（合约实测 8 bp），
  trail 交易更频繁 ⇒ 真实成本比上表**更差**。

⇒ **已完成（2026-10-15）：plist 已改回 `--trail 0`。**

该参数**从未真正生效过** —— 服务自 10-08 起一直没重启（`state.risk.limits.trail_pct`
始终是 `0.0`、`stop_kind` 始终是「初始」），所以这次改动零副作用，
也**不涉及棘轮复位**（`stop_override` 一直就等于初始止损价）。

改回后的实测数值（确定性探针跑真代码：`plan_stops` + `_sync_protection`，
持仓 0.0106 BTC 空头 / 入场 83,487.2 / 权益 4,552 / 兜底倍率 1.5）：

| | 策略止损 | 层级 | 交易所兜底 | 关机时最坏亏损 |
|---|---|---|---|---|
| `--trail 0`（当前） | 87,661.56 | 初始 | 89,853.10 | **67.48 USDT（1.48%）** |
| `--trail 5`（已弃） | 85,617.21 | 移动 | 87,757.64 | 45.27 USDT（0.99%） |

即：关掉移动止损让「关机最坏亏损」从 0.99% 放宽到 1.48% —— 这是
「不做与信号无关的早出场」所付的保险费，远低于回测里 15–24pp 的收益拖累。

要真的防「趋势反转后一路吐回」，正确做法是**让信号自己出场**（它本来就是干这个的），
而不是加一层与信号无关的早出场。


##### 四处「日志会骗人」的坑（2026-10-05 / 10-07 实测，全部已修）

这四条的共同点是：**止损/止盈的实际行为是对的，但日志会描述成另一件事** ——
事后复盘时会得出完全相反的结论。写风控时这类 bug 比逻辑错误更危险。

1. **棘轮胜出后 `kind` 会退回「初始」**（`risk.plan_stops`）。
   保本层靠 `move_pct`（**当前价**）命中 ⇒ 价格一撤，本轮算出的 `kind` 就退回「初始」，
   而止损价被棘轮保住仍是保本价。实测：多头 100000，保本后价回 101000
   ⇒ `stop` 仍 `100120`，但 `kind` 报「初始」⇒ 日志谎报「初始止损触发」，
   复盘会误判「保本/移动止损从未生效」。修法：棘轮胜出时**沿用产生该价的那一层**的名字。

2. **有仓但兜底被显式关闭时，返回串报「（空仓）」**（`live_runner.sync_protective_orders`）。
   `--stop-backstop-mult=0` ⇒ 调用方传 `(0, 0, pos)`，旧实现复用「（空仓）」那句
   ⇒ 复盘会以为**已平仓**，实际是「有仓、无保护」。两者风险天差地别。
   修法：`pos == 0` 才说「空仓」，否则以 `❌` 走告警通道。

3. **止盈的边界判定不能用百分比**（`risk.check_take_profit`）。
   `90000/100000` 的浮点结果是 `9.999999999999998`，**卡在 10% 门槛下沿不触发**。
   更根本的问题是**同一个价有两个来源**：进程内按百分比算、交易所止盈单按挂单价算，
   边界上两者会互相打架，谁先成交取决于浮点尾数，事后无法解释。
   修法：与止损对称，加 `take_price` 参数，**和交易所侧止盈单共用 `plan.take_price`**。

> 这条与 `StopPlan` 的设计原则是同一件事：**「价格从哪来」必须收在一处**。
> 止损路径早就这么做了（`check_stop_loss(stop_price=plan.stop_price)`），
> 止盈路径当时漏了 —— 发现方式是写边界测试。

4. **日志报的挂单价是取整前的**（`live_runner.sync_protective_orders`，2026-10-07 实测）。
   旧实现先构造 `want=[("STOP_MARKET", 92_696.39)]`（**原始价**），
   直到发单那一刻才 `_round_step(px, tick)` ⇒ 日志打 `92,696.39`、
   交易所实际挂 **`92,696.30`**（tickSize 0.1）。差 0.09 看着微不足道，
   但**事后按日志复盘会对不上交易所的账**，而且 tick 越大偏差越明显。
   修法：取整提前到构造 `want` 时做，**日志与下单共用同一份值**
   （与 `_net_amt` 是同一条原则：判定与执行不能有两份口径）。
   顺带确认取整方向是安全的：`_round_step` 向下取整 ⇒ 多头 SELL 止损价更低、
   空头 BUY 止损价也更低，两个方向都等于「更宽松」，不会提前误触发。

##### 仓位风控：四道新增的硬闸

1. **止损必须先于强平**（`check_leverage_safety`）—— 启动时硬校验
   `止损% × 杠杆 ≤ 90%`，不满足**拒绝启动**。
   此前这条只在 `--sizing risk` 的定仓路径里算过，而 `--sizing fixed`（**默认口径**）
   完全不校验 ⇒ 账户杠杆 20×（本账户默认值）+ 止损 5% = **100% 保证金**
   ⇒ 强平抢在止损之前，**默认配置下止损其实是失效的**。止损 5% ⇒ 杠杆上限 **18×**。
2. **重入冷却**（见上）。
3. **目标数量锁定**（`_desired_amt`）—— 目标量**只在方向变化时**按现价重算，
   方向不变则锁定。否则价格一漂就不停「补仓到恒定名义」：实测跌破开仓价
   **5.6%** 就会真的发单，而止损在 5%，只差 0.6pp —— 原实现纯属侥幸没撞上。
4. **平仓前先同步交易所**（`_flatten`）—— 否则交易所侧兜底单已先成交时，
   本地还以为有仓，再发一张「平仓」单会在已空仓的账户上**开出反向新仓**
   （以为在平仓，实际在开仓）。

##### 仓位判定的口径修正（**数量空间，不是归一化空间**）

`position()` 是归一化值，且 `stepSize` 是**截断**不是四舍五入 ⇒ 满仓 0.0103 BTC
归一化后是 **0.9909**，永远回不到整数。所以：

- 判定一律走 `broker.needs_rebalance()`，它与 `rebalance()` **共用同一份净下单量口径**；
- `actual_position()` 的归一化分母**锚在开仓价 `_entry`**，不锚现价 ——
  锚现价会让这个值随行情漂移（实测同一笔仓在 86,580 是 0.9909、86,247 是 0.9871）。

**⚠️ 同时修掉一个真实的止损 bug**：`check_stop_loss` 原写
`pos × (price/entry − 1)`，而实盘传进来的 `pos` 是那个漂移的归一化值
⇒ `|pos| = 0.79` 时 5% 的止损要跌 **6.3%** 才触发，且**阈值随价格变化**。
现在只用 `pos` 的**符号**定方向，幅度判据与仓位大小无关 ——
这也才与「风险优先定仓」自洽（`notional = 权益 × risk% ÷ 止损%`）。

#### ⚠️ 常驻运行的两个环境限制（本机实测）

1. **后台长驻进程会在发起它的调用结束时被回收** —— `nohup cmd &` 无效。
2. **沙箱无法注册 launchd 服务** —— `launchctl bootstrap` 一律
   `Bootstrap failed: 5: Input/output error`（用最小化 plist 复测同样失败，
   说明是执行环境被整体阻断，不是 plist 配置问题）。

⇒ **常驻运行需要你在真实终端里自己起**；或用 `--once` / `--max-ticks`
配合定时任务。别指望 Agent 帮你把进程挂住。

#### launchd 常驻部署（**2026-10-04 已切实单运行**，`plutil -lint` 通过）

> ⚠️⚠️ **硬前置条件：本机必须开着 VPN。**（2026-10-04 实测踩到）
>
> 本机**直连 `demo-fapi.binance.com` 会被 DNS 污染**：解析到
> `108.160.165.147`（**Dropbox 网段** 108.160.160.0/20），连接 **30s 超时**。
> 本机**未安装任何代理软件**（`/Applications`、`~/Applications` 均无
> clash/surge/v2ray/xray/mihomo/sing-box；`scutil --proxy` 无系统代理；
> czsc 默认的 `127.0.0.1:10808` 未监听）⇒ **VPN 是唯一出网通道**。
>
> 开 VPN 后：DNS → `18.179.135.188`（AWS 东京），**直连 0.95s 成功** ✅
>
> **VPN 断开时的行为**（不需要人工干预，但要知道）：`preflight()` 连不上
> ⇒ `return 2` ⇒ launchd 按 `ThrottleInterval 600` **10 分钟后重试**
> ⇒ VPN 恢复即自愈。长期断网则每 10 分钟空转重试一次。
>
> ⚠️ **别把沙箱代理写进 plist**：Bash 工具注入的
> `HTTP_PROXY=http://127.0.0.1:<随机端口>` 是**会话级**的
> （端口每次会话都变，会话结束 `sandbox-c` 进程即消失）⇒ 写进 plist 只会让服务
> 在下次会话后**静默挂死**。

现成文件：`~/Library/LaunchAgents/com.czsc.paper-loop.plist`。

**当前参数（2026-10-04 起，实单）**：

```
--symbol BTCUSDT --freq 120分钟 --equity 4500 --sizing risk
--state ~/.workbuddy-ai/skills/czsc-chan-analysis/state/btc_paper
--resume --confirm-orders --poll 60
```

⇒ 名义 900 / 18× / 每笔到止损 45 USDT（权益 1%）/ 日上限 225（5%）/ **5 个槽位**。

- `--sizing risk` **不可省**：默认 `fixed` 会沿用账户现值杠杆（该账户为 **20×**），
  此时 `止损 5% × 20× = 100% 保证金` ⇒ **强平先于止损触发**（见陷阱 6）。
  `risk` 会把杠杆设成 18×，保证 `5% × 18× = 90% ≤ 90%`。
- `--confirm-orders` **是实单开关**：去掉即回到 dry（本地模拟，交易所永远空仓）。

改完 plist 必须**先 `bootout` 再 `bootstrap`**（`bootstrap` 在沙箱里被拦，只能在终端做）：

```bash
launchctl bootout gui/$(id -u)/com.czsc.paper-loop
launchctl bootstrap gui/$(id -u) ~/Library/LaunchAgents/com.czsc.paper-loop.plist
launchctl print gui/$(id -u)/com.czsc.paper-loop | head -20
tail -f /tmp/czsc_paper.out
```

##### 🚨 plist 注释里不能出现连续两个减号（2026-10-05 实测踩到）

**症状**：`bootstrap` 报 `Bootstrap failed: 5: Input/output error`，
但 **`plutil -lint` 返回 `OK`**，看不出任何问题。

**根因**：XML 规范**禁止注释内容里出现 `--`**（注释必须以 `--` 之外的内容构成）。
`plutil -lint` 用的是**宽松**解析器会放过，而 **launchd 的 `CFXMLParser` 严格**，
解析失败就统一报 EIO（不给具体行号）。
本次是注释里写了 `live_loop.py --once 调试同一个 --state 目录` 触发的。

**⇒ 铁律：plist 注释里一律不写命令行参数全称**（`--once`、`--state` 等），
改用「调试入口」「state 目录」这类描述。`<string>--symbol</string>` 这类**元素内容**不受影响
（只有注释有这条限制）。

**正确的校验姿势**（`plutil -lint` 不够）：

```bash
/usr/local/bin/python3 -c "import plistlib,pathlib;plistlib.loads(pathlib.Path('$HOME/Library/LaunchAgents/com.czsc.paper-loop.plist').read_bytes());print('OK')"
```

`plistlib` 底层是 expat，**严格**，能抓到 `plutil` 漏掉的注释非法字符。
另外也可用 `xml.etree.ElementTree.parse()` 复核。

**排查 EIO 的完整清单**（本次逐条排除后锁定为注释问题）：
1. 严格 XML/plistlib 解析 —— 注释里的 `--`、未转义的 `&`、`<`；
2. 标签是否被 `disable` —— `launchctl print-disabled gui/501 | grep <label>`；
3. 是否仍残留加载 —— `launchctl print gui/501/<label>` 应为 `Could not find service`；
4. 文件权限 —— 不能 world-writable（`ls -l` 应为 `-rw-r--r--`）；
5. `ProgramArguments` 里的可执行文件是否真实存在。

> **首次切实单时会发生什么**（已实测推演）：热启动恢复 `trader_state.bin`（`last_bar` 是
> 上一次的已收盘 K 线），随后 `_align_local_to_exchange()` 以**交易所持仓为准**覆盖本地
> `pos`（dry 时代攒下的 `pos=1.0` 会被清成 0），再在 `tick()` 里按目标仓位
> **立刻真实开一笔 ≈900 USDT 名义的多单**（保证金约 50 USDT）。
> 这是设计行为，不是 bug —— 但要**提前知道它会马上下单**。

**三处不能照抄普通常驻服务的地方**：

| 项 | 取值 | 为什么 |
|---|---|---|
| `KeepAlive` | `{SuccessfulExit: false}`，**不是** `true` | 熔断是**有意终态**（退出码 3/4，非 0）。用 `true` ⇒ launchd 无限重启 ⇒ 重启风暴 + 日志爆炸。`SuccessfulExit: false` = 只在**非 0** 时重启（preflight 失败 / 崩溃可自愈），正常退出（0，含 SIGTERM）不重启 |
| `ThrottleInterval` | `600` | 把熔断后的重试压到 10 分钟一次；也防崩溃时的快速重启循环 |
| `PYTHONUNBUFFERED` | `1` | 否则无 TTY 时 stdout 全缓冲，`/tmp/czsc_paper.out` 长时间看不到日志 |

**state 目录不要放会话工作区**：`/Users/lizhiyuan/WorkBuddy AI/<时间戳>/` 下已有数十个会话目录，
清理即丢 state ⇒ **熔断状态丢失 = 风控被绕过**。plist 用
`~/.workbuddy-ai/skills/czsc-chan-analysis/state/btc_paper`（持久、路径无空格）。

**`--state` 必须是绝对路径且专用**：用相对路径或共用目录 ⇒ 熔断状态可能读不到。
plist 里带 `--resume`：首次是空目录（等价冷启动，已验证不崩），之后每次重启都恢复风控状态。

**SIGTERM 边界（2026-10-05 已修）**：`_on_signal` 置停机标志，主循环用
**`_STOP.wait(--poll)`**（原来是 `time.sleep(--poll)`）。用 `Event` 之后
SIGTERM 能**立刻**唤醒休眠，进程在毫秒级干净退出（实测 0.5s，即定时器本身的延迟）。

> ⚠️ **为什么这个改动很关键 —— 它会伪装成 plist 损坏**（2026-10-05 实测踩到）：
> 旧写法 `time.sleep(60)` **完全不响应信号**（信号只置了一个 bool），进程最多拖
> **60 秒**才退出，而 launchd 的 SIGTERM→SIGKILL 宽限只有 **20 秒**
> ⇒ 每次 `bootout` 都要等满 20 秒被 **SIGKILL**（退出码 137）收尾；
> 在这段拆除期内，紧接着执行的 `launchctl bootstrap` 会报
> **`Bootstrap failed: 5: Input/output error`** —— 看起来像 plist 有问题，
> 实际是**竞态**。证据：两次失败都是 `bootout` 紧跟 `bootstrap`，
> 唯一一次成功是单独跑 `bootstrap`（服务早已卸载完）。
> ⇒ **排查 EIO 时先确认「bootout 是否已经真正完成」**（`launchctl print` 应为
> `Could not find service`），不要在 `bootout` 后立刻 `bootstrap`。
> 回归测试：`tests/test_live_loop.py::test_stop_is_event_not_bool`。

**启动期网络故障的退出码**：交易所异常类（`BinanceFuturesError` / `BinanceDemoError`，
都是 `RuntimeError` 的子类）⇒ `main()` 捕获 ⇒ **退出码 1**
（不是文档里写的 2；`2` 只在「保证金校验不通过」时返回）。
功能上无差别 —— 1 与 2 都非 0，`KeepAlive {SuccessfulExit:false}` 都会在
`ThrottleInterval` 后重试 ⇒ **交易所/网络恢复即自愈**。

**⚠️ 冷启动的坑（2026-10-15 修）**：`LiveLoop.__init__` 里的 `_make_broker()`
**要先联网**拉 `exchangeInfo`，早于 `preflight()`。所以「冷启动时 VPN 没开」
走的是**未捕获异常 → 一整页裸 traceback**，而不是上面那条路径 ——
原因是 `LiveLoop(args)` 当时写在 `try` **之外**。已收进统一处理：

```
❌ 连接交易所失败：GET /fapi/v1/exchangeInfo → 网络错误: timed out
   ⇒ 退出码 1，launchd 每 10 分钟自动重试一次；VPN 恢复后也可手动 kickstart 立即拉起。
```

两个交易所异常类**必须排在 `except RuntimeError` 之前**（它们是子类，否则永不命中）。
非交易所的 `RuntimeError`（如「历史 K 线不连续」）仍走 `❌ {e}`，
**不套用「会重试」话术** —— 那不是网络问题，重试也不会好。
回归测试：`test_main_reports_exchange_unreachable_without_traceback` +
`test_main_keeps_plain_runtime_error_path`。

> ⚠️ `urllib` 的 `timeout=10` **不覆盖 DNS 解析**。VPN 断时 `getaddrinfo`
> 会阻塞很久（实测冷启动卡 >4 分钟才吐错），所以「冷启动无网」可能表现为
> **长时间零输出**，而不是 10 秒就退出。排查时别误判成死锁。

> 实测（2026-10-05 11:4x）：Binance Demo 的**签名端点**持续返回
> `HTTP 408 {"code":-1007,"msg":"Timeout waiting for response from backend server"}`，
> 而**公开端点完全正常**（`/fapi/v1/time` 0.9s、`/fapi/v1/ping` 0.9s、
> `/fapi/v1/exchangeInfo` 2.3s）⇒ 是**交易所账户后端故障**，与本机网络、与代码无关。
> 判据：公开端点通 + 签名端点 408 = 服务端问题；两者都不通 = 本机网络（查 VPN/DNS）。

**多 symbol 需各自一份 plist + 各自 state 目录**（Label 也要不同），
不要共用一个 state。

> ⚠️ **必须保证单实例**：两个进程写同一个 `--state` 目录会互相覆盖状态。
> **另一个更隐蔽的冲突**（2026-10-15 实测）：即使 `--state` 不同，
> 两个进程操作**同一个 symbol** 也会互相拆保护 —— `_sync_protection()` 是
> 「**先撤净、再重挂**」，所以第二个进程会把第一个进程的兜底单撤掉再挂自己的。
> 本次两张单价恰好相同（公式一样）所以无损，但若参数不同（如 `entry` 已变），
> **撤单与重挂之间的窗口内持仓是裸奔的**，进程若在此刻被杀就永久失去保护。
> ⇒ **调试探测绝不要与 launchd 服务同时操作同一 symbol。**
> 2026-10-04 实测踩到：手动跑 `--once` 调试时恰好 launchd 服务同时启动，
> 两者都检测到同样的 11 根新 K 线、都执行了买入 —— dry 模式下无害（结果幂等），
> **但加 `--confirm-orders` 后会真的重复下单**。
> ⇒ 调试前先确认服务已停（`launchctl print gui/$(id -u)/com.czsc.paper-loop`
> 看 `state`），或改用**独立的临时 state 目录**（如 `--state /tmp/probe`）。

### `scripts/live_runner.py` 的 `--live-check`

```bash
/usr/local/bin/python3 scripts/live_runner.py --live-check --symbol BTCUSDT --freq 120分钟 --equity 4500
```

连模拟盘 → 取真实已收盘 K 线 → 预热 → 打印**此刻**该持什么仓与拟下单量。
不加 `--confirm-orders` 时**不发单**（纯只读）。

`--market futures|spot` 切换市场（默认 `futures`）；`--equity` 决定名义规模
（**默认 10,000，务必按账户可用余额显式传**）；`--leverage` 不传则不动账户设置。

**加 `--confirm-orders` 会真的发单**（2026-10-01 起接通；此前该参数在 `--live-check` 下无效）。
执行前会先 `sync_from_exchange()` 把本地持仓对齐交易所，再 `rebalance()` 到目标。

### `scripts/smoke_order.py` —— 最小额实单冒烟（**上线前必跑**）

```bash
/usr/local/bin/python3 scripts/smoke_order.py --symbol BTCUSDT            # 只读看计划
/usr/local/bin/python3 scripts/smoke_order.py --symbol BTCUSDT --confirm  # 真发最小额往返
```

验证「下单 → 成交 → 持仓回读 → `reduceOnly` 平仓 → 归零」。
`--keep` 保留仓位；`--close-only` 只平现有仓；`--max-notional`（默认 100 USDT）为硬上限。

实测（BTCUSDT）：最小量 0.0006 BTC ≈ 50.3 USDT；账户扣减 0.04189164 =
taker 手续费 0.040212 + 滑点 0.001680，**残差 3.6e-07** ⇒ 无隐藏费用、费率确实是 taker 4 bp。

### `scripts/smoke_backstop.py` —— 交易所侧兜底保护单冒烟（**上线前必跑**）

```bash
/usr/local/bin/python3 scripts/smoke_backstop.py --symbol BTCUSDT            # 只读看计划
/usr/local/bin/python3 scripts/smoke_backstop.py --symbol BTCUSDT --confirm  # 真挂真撤
```

验证「挂 `STOP_MARKET`+`closePosition` → 从交易所读回 → 撤净 → 重挂幂等 → 再撤净」
五个环节。这是**单测覆盖不到**的一层，而它的失效模式全是静默的：
进程一停就裸奔、`-4120` 端点迁移、撤不净撞 `-4045`。

止损价默认挂到距现价 **15%**（`--offset-pct`）—— 冒烟测试，不可能触发；
`finally` 块保证异常时也撤净；`--keep` 保留挂单供人工在 App 里查看。

实测（BTCUSDT，真持仓 +0.0103 BTC）：挂 `STOP_MARKET @ 73,396.80`
→ 回读 `orderType=STOP_MARKET trigger=73396.8 algoStatus=NEW closePosition=True qty=0.0`
→ 撤净 → 同价重挂两次仍只 1 张 → 清空。**持仓全程未被触碰。**

### `scripts/backtest_risk.py` —— 带风控层的 CSV 回放（**改风控参数前必跑**）

```bash
cd scripts
env -u PYTHONPATH /usr/local/bin/python3 backtest_risk.py \
    --csv btc_30m.csv --freq 120分钟 --sizing risk --trail 0 --json
```

**为什么不能用 `live_runner.py --replay`**：`--replay` 走 `run_loop()`，
**完全不经过 `risk.py`** —— 没有止损、没有熔断、没有日亏损上限。
而 `trail_pct` / `breakeven_after_pct` / `take_profit_pct` 只存在于风控层
⇒ 「开了 X 的对照」只能在 `LiveLoop.tick()` 上跑。

做法：把 `tick()` 的行情来源换成 CSV 滚动窗口，其余（风控顺序、调仓、记账）**一行不改**。
四处替换：`datetime.now()` → 当前 K 线的 dt（否则 `_roll_day` 不跨日，
日交易次数与日亏损两个闸失真）；`fut=False` ⇒ `_sync_protection()` 不碰交易所；
`_save_snapshot()` → no-op；冷启动空仓。

**三个关键开关**：

| 开关 | 作用 |
|---|---|
| `--sizing fixed` / `risk` | `fixed` = 权益全仓（与 czsc 回测口径一致）；`risk` = `权益×risk%÷止损%`（**实盘用的**）。两者收益率不可比 |
| `--ticks close` / `ohlc` | `close` = 每根一个收盘价（零假设，但**低估**止损触发）；`ohlc` = 补盘中极值（≈实盘 60s 轮询） |
| `--path hl` / `lh` | `ohlc` 下 H/L 的先后顺序，**对多空作用相反** ⇒ 两种都跑，夹出区间 |

⚠️ `--max-drawdown` 记得放开（如 100）：默认 20% 会在早期熔断并**截断序列**，
之后比的就是「截断 vs 未截断」，不是 A/B。

实测（2026-10-15，3 标的 × 3 采样口径）：见上文
「★★ 移动止损的回测对照结论」—— 该脚本就是这么得出 `--trail 0` 的结论的。

### `scripts/check_live_status.py` —— 常驻服务一键自检（**开机后 / 怀疑掉线时跑**）

```bash
env -u PYTHONPATH /usr/local/bin/python3 scripts/check_live_status.py
env -u PYTHONPATH /usr/local/bin/python3 scripts/check_live_status.py --symbol BTCUSDT
```

只读，一次回答五个问题：**服务在不在跑**（`launchctl print` 的 `state`/`pid`/是否被
`disable`）、**交易所真实持仓与浮盈**、**有没有交易所侧保护**（有仓却无 algo 单 ⇒
`❌` 裸奔告警）、**state 文件是否还在更新**（进程卡死探测）、**日志尾部异常计数**。
退出码 `0` = 全好，`1` = 有问题并打印对应修复命令。

它是**唯一一条「不用登录 App 就能确认持仓有没有保护」的路径** —— 而这正是
2026-10-05 那次 40 分钟裸奔里最缺的东西。

### `scripts/live_loop.py` + `scripts/risk.py` —— 常驻轮询与风控（**无人值守前必须用**）

完整说明见上文「[常驻轮询（无人值守）](#scripts-live_looppy--scripts-riskpy--常驻轮询无人值守)」一节
（七道闸、`--sizing risk`、三条实现陷阱、实测记录）。

`risk.py` 是**纯逻辑、无副作用、不碰网络**的独立模块 —— 风控是唯一不能靠
「跑起来看」验证的东西，必须能单测（`tests/test_risk.py` **72** 个用例 +
`tests/test_live_loop.py` **42** 个状态/记账/tick分层/冷却/兜底单用例）。

## 产物目录约定

工作区 `czsc-demo/btc/`：`btc_daily.csv` / `btc_30m.csv` / `btc_structure.html` / `pairs_*.csv`

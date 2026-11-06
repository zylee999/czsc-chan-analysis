"""加密货币适配层 —— 把加密场景的周期/参数写法翻译成 czsc 真正能接受的输入。

## 为什么需要这一层

czsc 的周期体系带有 A 股假设。`240分钟`（4h）与 `360分钟`（6h）在 czsc 里
是按「一个交易日的交易时长」划分的，而加密市场 7×24 无休市，K 线时间戳
无法对齐到这种周期边界，运行时必然抛错（2026-09-30 实测）：

    RuntimeError: 无法找到对应的结束时间: 时间=08:30, 频率=F240, 市场=Default

该限制贯穿 `BarGenerator` 与 `resample_bars`，且 `market` 参数只支持
默认/A股/期货（传 "加密" 直接解析失败），换哪个都一样。

## 本层做四件事

1. `resolve_freq` —— 统一 ccxt 代码（`4h`）与 czsc 中文名（`120分钟`）两套写法，
   并把不可用周期降级到 120分钟，**同时返回警告**（不静默改语义）
2. `to_ccxt_period` —— 反查出拉数据用的 ccxt 代码，保证「拉数口径 == 分析口径」
3. `crypto_position_params` —— 加密场景的 Position 参数预设（按周期推断）
4. `build_bars` —— 区分「数据周期」与「目标周期」，目标更粗时真正合成

第 4 点是本模块最重要的修复。`format_standard_kline(df_30m, freq="120分钟")`
**不会报错**，它会把 30分钟 K 线原样贴上 120分钟 标签，笔/中枢全部失真
（2026-09-30 实测）。`build_bars` 是「原始行情 → 分析输入」的唯一入口。

第 1、2 点的共同契约：返回一个 czsc 认、但运行时炸掉（或拉不到数据）的值，
是最糟糕的失败模式 —— 因此本层所有输出都经实测校验。
"""

from __future__ import annotations

import pandas as pd
from czsc import BarGenerator, format_standard_kline

# --------------------------------------------------------------------------- #
# 周期表
# --------------------------------------------------------------------------- #

#: 实测在 crypto 数据下 czsc 必然失败的周期（A 股交易日语义）
CZSC_UNUSABLE_CRYPTO: set[str] = {"240分钟", "360分钟"}

#: czsc 中文周期名，实测在 crypto 数据下可用，原样透传
CZSC_USABLE: set[str] = {
    "1分钟", "2分钟", "3分钟", "4分钟", "5分钟", "6分钟",
    "10分钟", "12分钟", "15分钟", "20分钟", "30分钟",
    "60分钟", "120分钟",
    "日线", "周线", "月线", "季线", "年线",
}

#: ccxt period 代码 -> czsc 中文周期名。
#: **这是纯名称翻译表，不代表该周期能被内置 connector 拉到数据。**
#: 例如 ``1w``/``1M`` 是合法的 ccxt 代码，czsc 也认 ``周线``/``月线``，
#: 但 ``ccxt_connector.get_raw_bars`` 没有对应的 timeframes 项。
CCXT_TO_CZSC: dict[str, str] = {
    "1m": "1分钟",
    "2m": "2分钟",
    "3m": "3分钟",
    "5m": "5分钟",
    "15m": "15分钟",
    "20m": "20分钟",
    "30m": "30分钟",
    "1h": "60分钟",
    "2h": "120分钟",
    "1d": "日线",
    "1w": "周线",
    "1M": "月线",
}

#: czsc 内置 ``ccxt_connector`` 实测支持的 period 代码
#: （2026-09-30 从源码 ``get_raw_bars`` 的 timeframes 表读出）
CONNECTOR_PULLABLE: frozenset[str] = frozenset(
    {"1m", "5m", "15m", "30m", "1h", "2h", "4h", "6h", "8h", "12h", "1d"}
)

#: 需要降级的别名 -> 它们对应的标准不可用周期名
#: 只收录加密场景常用、且降级幅度可接受（2~3 倍）的周期。
#: 8h / 12h 刻意不收：降级到 2h 跨度太远，静默降级会误导。
DEGRADE_ALIASES: dict[str, str] = {
    "4h": "240分钟",
    "4小时": "240分钟",
    "6h": "360分钟",
    "6小时": "360分钟",
}

#: 降级目标：crypto 下最接近的可用户内级别
DEGRADE_TARGET = "120分钟"

#: 反向映射：czsc 周期名 -> ccxt period 代码，**仅由可拉取的周期构成**。
#: 这是 ``to_ccxt_period`` 的输出域，保证「解析出来的代码一定拉得到数据」。
CZSC_TO_CCXT: dict[str, str] = {
    v: k for k, v in CCXT_TO_CZSC.items() if k in CONNECTOR_PULLABLE
}

#: czsc 周期名 -> 秒数。用于推断数据周期、判断能否整除合成。
#: 含 240分钟/360分钟 以便对 4h/6h 原始数据给出精确报错。
_FREQ_SECONDS: dict[str, int] = {
    "1分钟": 60,
    "2分钟": 120,
    "3分钟": 180,
    "4分钟": 240,
    "5分钟": 300,
    "6分钟": 360,
    "10分钟": 600,
    "12分钟": 720,
    "15分钟": 900,
    "20分钟": 1200,
    "30分钟": 1800,
    "60分钟": 3600,
    "120分钟": 7200,
    "240分钟": 14400,
    "360分钟": 21600,
    "日线": 86400,
    "周线": 604800,
}

_SECONDS_TO_FREQ: dict[int, str] = {v: k for k, v in _FREQ_SECONDS.items()}

#: 长度不固定的周期（自然月/季/年天数不一），无法参与精确合成
_NON_FIXED_FREQS: frozenset[str] = frozenset({"月线", "季线", "年线"})

#: Position 预设：同类型开仓最小间隔 = 2 根 K 线
_INTERVAL_BARS = 2

#: Position 预设：持仓超时按「约 10 天」折算成根数，并设下限避免细周期过大
_TIMEOUT_DAYS = 10
_TIMEOUT_MIN_BARS = 10


# --------------------------------------------------------------------------- #
# 公开接口
# --------------------------------------------------------------------------- #


def resolve_freq(freq: str) -> tuple[str, str | None]:
    """把任意周期写法解析为 czsc 可用的周期名。

    Args:
        freq: 周期写法，支持三类 ——
            ccxt 代码（``"4h"`` / ``"1d"``）、czsc 中文名（``"120分钟"``）、
            中文别名（``"4小时"``）

    Returns:
        ``(czsc 周期名, 警告信息)``。无需降级时警告为 ``None``。

    Raises:
        ValueError: 无法识别，或该周期在 crypto 场景无法安全降级
    """
    if not isinstance(freq, str) or not freq.strip():
        raise ValueError(f"周期不能为空: {freq!r}")

    f = freq.strip()

    # 1) czsc 中文名且实测可用 —— 原样透传
    if f in CZSC_USABLE:
        return f, None

    # 2) 已知的不可用周期（含别名映射后的标准名）—— 降级并警告
    canonical = DEGRADE_ALIASES.get(f, f)
    if canonical in CZSC_UNUSABLE_CRYPTO:
        warn = (
            f"czsc 的 {canonical} 按 A 股交易日语义划分，7×24 市场无法对齐"
            f"（实测 RuntimeError: 无法找到对应的结束时间），已降级为 {DEGRADE_TARGET}"
        )
        return DEGRADE_TARGET, warn

    # 3) ccxt 周期代码 —— 直接映射
    if f in CCXT_TO_CZSC:
        return CCXT_TO_CZSC[f], None

    # 4) 其余一律报错，绝不静默猜测
    raise ValueError(
        f"无法识别的周期: {f!r}。支持 ccxt 代码（{'/'.join(sorted(CCXT_TO_CZSC))}）、"
        f"czsc 中文名（{'/'.join(sorted(CZSC_USABLE))}）、"
        f"以及可降级别名（{'/'.join(sorted(DEGRADE_ALIASES))}）"
    )


def _parse_base_freq(freq: str) -> str:
    """解析「数据自身周期」—— 与 :func:`resolve_freq` 的关键区别：**不做降级**。

    数据周期是客观事实，不是可商量的参数。用户声明数据是 4h，那就是
    ``240分钟``；czsc 处理不了它，我们必须报错，而不是把它降级成
    ``120分钟`` 再拿 4h 数据冒充 2h —— 那正是本模块要杜绝的静默口径错误。

    Returns:
        czsc 周期名，**可能返回 ``240分钟``/``360分钟``**（由调用方拦截）
    """
    if not isinstance(freq, str) or not freq.strip():
        raise ValueError(f"数据周期不能为空: {freq!r}")

    f = freq.strip()
    if f in CZSC_USABLE:
        return f
    canonical = DEGRADE_ALIASES.get(f, f)
    if canonical in _FREQ_SECONDS:
        return canonical
    if f in CCXT_TO_CZSC:
        return CCXT_TO_CZSC[f]
    raise ValueError(
        f"无法识别的数据周期: {f!r}。支持 ccxt 代码（{'/'.join(sorted(CCXT_TO_CZSC))}）、"
        f"czsc 中文名（{'/'.join(sorted(CZSC_USABLE))}）、以及 4h/6h 这类别名"
    )


def crypto_position_params(freq: str) -> tuple[int, int]:
    """返回加密场景下的 ``Position`` 参数预设。

    按周期时长**推算**而非逐个硬编码，因此覆盖 czsc 全部固定长度周期：

    - ``interval`` = 2 根 K 线（同类型开仓最小间隔）
    - ``timeout`` = 约 10 天折算的根数，下限 10 根

    实测「非多即空」策略下这两个参数几乎不产生约束（同向开仓必然隔着
    反向开仓，间隔 ≈ 2 倍持仓时间），所以预设值只需落在合理范围，
    精确性不影响回测结论。

    Args:
        freq: 周期写法，同 :func:`resolve_freq`

    Returns:
        ``(interval 秒, timeout 根数)``

    Raises:
        ValueError: 周期无法识别，或长度不固定（月线/季线/年线）无法折算
    """
    resolved, _ = resolve_freq(freq)
    sec = _FREQ_SECONDS.get(resolved)
    if sec is None:
        raise ValueError(
            f"周期 {resolved} 长度不固定，无法折算 Position 参数；"
            f"请改用固定长度周期（分钟级 / 日线 / 周线）"
        )
    return sec * _INTERVAL_BARS, max(_TIMEOUT_MIN_BARS, int(_TIMEOUT_DAYS * 86400 / sec))


def to_ccxt_period(freq: str) -> tuple[str, str | None]:
    """把周期写法转成 ccxt period 代码，用于**拉数据**。

    与 :func:`resolve_freq` 配对使用，保证「拉数据的周期」与「分析的周期」
    始终一致：用户要 ``4h`` 时，分析降级为 ``120分钟``，拉数据也必须同步
    降到 ``2h`` —— 否则会拿 4h 数据去标 120分钟，是静默的口径错误。

    Args:
        freq: 周期写法，同 :func:`resolve_freq`

    Returns:
        ``(ccxt period 代码, 警告信息)``

    Raises:
        ValueError: 周期无法识别，或该 czsc 周期没有对应的内置数据源周期
    """
    resolved, warn = resolve_freq(freq)
    code = CZSC_TO_CCXT.get(resolved)
    if code is None:
        raise ValueError(
            f"czsc 周期 {resolved} 没有对应的内置数据源周期：ccxt_connector 仅支持 "
            f"{'/'.join(sorted(CONNECTOR_PULLABLE))}。"
            f"请改用支持的周期，或自行准备 CSV 后走 build_bars / analyze"
        )
    return code, warn


def infer_base_freq(df: pd.DataFrame) -> str:
    """从 K 线时间戳推断数据**自身**的周期。

    用**最小正间隔**而非中位数或众数：真实行情常有缺口，而缺口只会让间隔
    变大，取最小能稳定还原原始周期。中位数在数据量少时会被缺口带偏
    （3 根 K 线含 1 处缺口 → 中位数落在两个值之间 → 映射到错误周期）。

    Args:
        df: 含 ``dt`` 列的行情 DataFrame

    Returns:
        czsc 周期名。可能返回 ``240分钟``/``360分钟``（czsc 本身不支持），
        由调用方决定如何处置 —— 这里不替调用方做降级决策。

    Raises:
        ValueError: 缺 ``dt`` 列、K 线少于 2 根，或间隔无法映射到已知周期
    """
    if "dt" not in df.columns:
        raise ValueError(f"DataFrame 缺少 'dt' 列，无法推断数据周期；现有列: {list(df.columns)}")

    dt = pd.to_datetime(df["dt"])
    if len(dt) < 2:
        raise ValueError("K 线少于 2 根，无法从时间戳推断数据周期，请显式指定 base_freq")

    deltas = dt.diff().dt.total_seconds().dropna()
    deltas = deltas[deltas > 0]
    if deltas.empty:
        raise ValueError("K 线时间戳全部相同或非递增，无法推断数据周期")

    delta = deltas.min()
    freq = _SECONDS_TO_FREQ.get(int(delta))
    if freq is None:
        raise ValueError(
            f"K 线间隔 {delta:.0f} 秒无法映射到 czsc 周期，请显式指定 base_freq"
            f"（可用: {'/'.join(sorted(_FREQ_SECONDS))}）"
        )
    return freq


def _infer_base_freq_opt(df: pd.DataFrame) -> str | None:
    """推断数据周期；**仅当 K 线不足 2 根**（真的无从推断）时返回 ``None``。

    其余推断失败（间隔无法映射、缺 dt 列）一律上抛。把它们当成「数据不足」
    会让显式声明的 ``base_freq`` 绕过校验 —— 8h 数据声明成 30分钟 就会被
    静默接受，比不声明还危险。
    """
    if len(df) < 2:
        return None
    return infer_base_freq(df)


def build_bars(
    df: pd.DataFrame, target_freq: str, base_freq: str | None = None
) -> tuple[list, str]:
    """把行情 DataFrame 转成目标周期的 czsc K 线序列。

    这是「原始行情 → 分析输入」的**唯一入口**，用于堵住一个静默失败的坑：
    ``format_standard_kline(df_30m, freq="120分钟")`` 不会报错，它会把
    30分钟 K 线原样贴上 120分钟 标签（2026-09-30 实测），后续笔/中枢
    全部失真且无任何警告。本函数强制区分「数据周期」与「目标周期」，
    目标更粗时用 ``BarGenerator`` 真正合成。

    Args:
        df: 含 ``dt`` 列的行情 DataFrame
        target_freq: 目标周期，写法同 :func:`resolve_freq`
        base_freq: 数据**自身**的周期；``None`` 时从时间戳推断。
            显式传入时会与推断值交叉校验，不符即报错 —— 声明错误同样
            会造成静默口径错误，不能无条件信任。

    Returns:
        ``(K 线列表, 实际使用的数据周期)``

    Raises:
        ValueError: 数据周期在 czsc 中不可用、声明与实测不符、目标比数据更细，
            或目标不是数据周期的整数倍
    """
    target, _ = resolve_freq(target_freq)

    if base_freq is not None:
        base = _parse_base_freq(base_freq)
        if base not in _NON_FIXED_FREQS:
            # 月线/季线/年线 无法从间隔推断（自然月天数不一），只能信任声明；
            # 其余周期一律交叉校验 —— 声明错误同样会静默污染口径
            inferred = _infer_base_freq_opt(df)
            if inferred is not None and inferred != base:
                raise ValueError(
                    f"声明的数据周期 {base} 与实际不符：按时间戳推断为 {inferred}，请修正 base_freq"
                )
    else:
        base = infer_base_freq(df)

    if base not in CZSC_USABLE:
        raise ValueError(
            f"数据周期 {base} 在 czsc 中不可用（按 A 股交易日语义划分，7×24 市场无法对齐）；"
            f"请提供更细的 K 线，由本函数合成到目标周期"
        )

    if base == target:
        return format_standard_kline(df, freq=target), base

    for label, name in (("数据周期", base), ("目标周期", target)):
        if name in _NON_FIXED_FREQS:
            raise ValueError(
                f"{label} {name} 长度不固定（自然月/季/年天数不一），无法精确合成；"
                f"请直接提供该周期的数据"
            )

    base_sec, target_sec = _FREQ_SECONDS[base], _FREQ_SECONDS[target]
    if target_sec < base_sec:
        raise ValueError(
            f"目标周期 {target} 比数据周期 {base} 更细，无法合成；"
            f"请提供 {target} 或更细的原始数据"
        )
    if target_sec % base_sec:
        raise ValueError(
            f"目标周期 {target} 不是数据周期 {base} 的整数倍"
            f"（{target_sec} / {base_sec}），无法精确合成"
        )

    bg = BarGenerator(base_freq=base, freqs=[base, target], max_count=len(df) + 10)
    for bar in format_standard_kline(df, freq=base):
        bg.update(bar)
    return bg.bars[target], base

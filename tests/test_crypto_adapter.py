"""crypto_adapter 单元测试

覆盖四类 seam：
1. resolve_freq / to_ccxt_period —— 周期写法互译，且输出必须真的可用/可拉
2. crypto_position_params —— 加密场景的 Position 参数预设
3. build_bars —— 「原始行情 → 分析输入」唯一入口，杜绝静默口径错误
4. 防回归 —— 映射表 vs connector 真实能力、7×24 日历负向对照

运行：
    /usr/local/bin/python3 -m pytest tests/ -v
"""

from __future__ import annotations

import inspect
import re
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))

from crypto_adapter import (  # noqa: E402
    CCXT_TO_CZSC,
    CZSC_TO_CCXT,
    CZSC_UNUSABLE_CRYPTO,
    DEGRADE_TARGET,
    build_bars,
    crypto_position_params,
    infer_base_freq,
    resolve_freq,
    to_ccxt_period,
)


class TestResolveFreqCCXTCodes:
    """ccxt 周期代码 → czsc 中文周期名。"""

    @pytest.mark.parametrize(
        ("ccxt_code", "expected"),
        [
            ("1m", "1分钟"),
            ("5m", "5分钟"),
            ("15m", "15分钟"),
            ("30m", "30分钟"),
            ("1h", "60分钟"),
            ("2h", "120分钟"),
            ("1d", "日线"),
            ("1w", "周线"),
        ],
    )
    def test_supported_codes(self, ccxt_code: str, expected: str) -> None:
        freq, warn = resolve_freq(ccxt_code)
        assert freq == expected
        assert warn is None


class TestResolveFreqPassthrough:
    """czsc 中文周期名原样透传（且不产生警告）。"""

    @pytest.mark.parametrize("name", ["1分钟", "30分钟", "60分钟", "120分钟", "日线", "周线", "月线"])
    def test_passthrough(self, name: str) -> None:
        freq, warn = resolve_freq(name)
        assert freq == name
        assert warn is None


class TestResolveFreqDegrade:
    """4h / 240分钟 / 360分钟 必须降级到 120分钟 并给出警告。"""

    @pytest.mark.parametrize("alias", ["4h", "4小时", "240分钟"])
    def test_4h_degrades(self, alias: str) -> None:
        freq, warn = resolve_freq(alias)
        assert freq == "120分钟"
        assert warn is not None
        assert "240分钟" in warn and "120分钟" in warn, "警告必须说清从哪个周期降到哪个周期"

    @pytest.mark.parametrize("alias", ["6h", "360分钟"])
    def test_6h_degrades(self, alias: str) -> None:
        freq, warn = resolve_freq(alias)
        assert freq == "120分钟"
        assert warn is not None

    def test_degrade_target_is_itself_usable(self) -> None:
        """降级目标不能是另一个不可用周期（否则降级毫无意义）。"""
        assert DEGRADE_TARGET not in CZSC_UNUSABLE_CRYPTO
        assert resolve_freq(DEGRADE_TARGET)[0] == DEGRADE_TARGET
        assert DEGRADE_TARGET in CZSC_TO_CCXT, "降级目标必须能反查回 ccxt 代码，否则拉不到数据"


class TestResolveFreqErrors:
    """既不认识、也无法降级的输入必须报错，不能静默返回错误周期。"""

    @pytest.mark.parametrize("bad", ["3d", "8h", "12h", "乱写", "", "1x"])
    def test_raises(self, bad: str) -> None:
        with pytest.raises(ValueError):
            resolve_freq(bad)


class TestCryptoPositionParams:
    """Position 参数预设：interval(秒) / timeout(根数)。

    按周期时长推算而非硬编码，覆盖所有固定长度周期。
    """

    @pytest.mark.parametrize(
        "freq",
        ["1分钟", "5分钟", "15分钟", "30分钟", "60分钟", "120分钟", "日线", "周线"],
    )
    def test_returns_positive_pair(self, freq: str) -> None:
        interval, timeout = crypto_position_params(freq)
        assert interval > 0
        assert timeout > 0

    def test_accepts_ccxt_alias(self) -> None:
        """传 ccxt 代码也应工作（内部先 resolve）。"""
        assert crypto_position_params("1d") == crypto_position_params("日线")

    def test_4h_alias_resolves_to_2h_params(self) -> None:
        assert crypto_position_params("4h") == crypto_position_params("120分钟")

    def test_interval_scales_with_freq(self) -> None:
        """interval 应随周期变长而变大（2 根 K 线）。"""
        assert crypto_position_params("15分钟")[0] == 900 * 2
        assert crypto_position_params("30分钟")[0] == 1800 * 2
        assert crypto_position_params("日线")[0] == 86400 * 2

    def test_timeout_shrinks_with_freq(self) -> None:
        """timeout 按「约 10 天」折算，周期越细根数越多。"""
        assert crypto_position_params("15分钟")[1] == 960
        assert crypto_position_params("30分钟")[1] == 480
        assert crypto_position_params("日线")[1] == 10

    def test_timeout_has_floor(self) -> None:
        """周线按 10 天折算不足 1 根，应落到下限而不是 0。"""
        assert crypto_position_params("周线")[1] == 10

    @pytest.mark.parametrize("freq", ["月线", "季线", "年线"])
    def test_non_fixed_length_freq_raises(self, freq: str) -> None:
        """长度不固定的周期无法折算参数，必须报错。"""
        with pytest.raises(ValueError):
            crypto_position_params(freq)

    def test_unknown_freq_raises(self) -> None:
        with pytest.raises(ValueError):
            crypto_position_params("3d")


class TestResolvedFreqIsActuallyUsable:
    """集成 seam：resolve_freq 的返回值必须能被 BarGenerator 真正接受。

    这是本次适配层的核心契约 —— 返回一个 czsc 认、但运行时炸掉的周期名
    是最糟糕的失败模式。
    """

    def test_all_resolvable_freqs_work_with_bargenerator(self) -> None:
        """用 7×24 连续 K 线验证。

        刻意不用 ``czsc.mock.generate_symbol_kines`` —— 那是 09:30–15:00 的
        A 股日历，恰好能掩盖 F240 这类 7×24 才暴露的问题（假绿）。
        """
        from czsc import BarGenerator, format_standard_kline

        bars = format_standard_kline(_ohlcv_df("30min", 3000), freq="30分钟")

        for alias in ["30m", "1h", "2h", "4h", "6h", "1d"]:
            freq, _ = resolve_freq(alias)
            bg = BarGenerator(base_freq="30分钟", freqs=["30分钟", freq], max_count=5000)
            for bar in bars:
                bg.update(bar)
            assert len(bg.bars[freq]) > 0, f"{alias} -> {freq} 合成为空"

    def test_degrades_never_emit_unusable_freq(self) -> None:
        """任何能成功 resolve 的输入，都不该返回 crypto 不可用周期。"""
        for alias in ["4h", "6h", "240分钟", "360分钟"]:
            freq, _ = resolve_freq(alias)
            assert freq not in CZSC_UNUSABLE_CRYPTO


class TestToCCXTPeriod:
    """czsc 周期名 -> ccxt period 代码。

    用途：降级后**拉数据的周期必须同步降级**。若用户要 4h、我们降级分析为
    120分钟，却仍去拉 4h 数据再标成 120分钟，就是静默的口径错误。
    """

    @pytest.mark.parametrize(
        ("freq", "expected_code"),
        [
            ("日线", "1d"),
            ("30分钟", "30m"),
            ("60分钟", "1h"),
            ("120分钟", "2h"),
            ("15分钟", "15m"),
        ],
    )
    def test_chinese_to_code(self, freq: str, expected_code: str) -> None:
        code, warn = to_ccxt_period(freq)
        assert code == expected_code
        assert warn is None

    @pytest.mark.parametrize("alias", ["4h", "4小时", "240分钟", "6h", "360分钟"])
    def test_degraded_alias_pulls_degraded_data(self, alias: str) -> None:
        """降级别名拉数据时也必须降到 2h，并透传警告。"""
        code, warn = to_ccxt_period(alias)
        assert code == "2h"
        assert warn is not None

    @pytest.mark.parametrize("alias", ["30m", "1h", "2h", "4h", "6h", "1d"])
    def test_roundtrip_consistency(self, alias: str) -> None:
        """to_ccxt_period 的输出再 resolve 回来，必须与直接 resolve 同一周期。

        这是「数据口径 == 分析口径」的核心保证。
        """
        code, _ = to_ccxt_period(alias)
        assert resolve_freq(code)[0] == resolve_freq(alias)[0]

    def test_unknown_freq_raises(self) -> None:
        with pytest.raises(ValueError):
            to_ccxt_period("3d")


# --------------------------------------------------------------------------- #
# 防回归：映射表 vs ccxt_connector 的真实能力
# --------------------------------------------------------------------------- #


def _connector_supported_periods() -> set[str]:
    """从 ccxt_connector 源码读出它实际接受的 period 代码。

    刻意用源码解析而非硬编码：上游若改了周期表，这里能测出来。
    """
    from czsc.connectors import ccxt_connector

    src = inspect.getsource(ccxt_connector.get_raw_bars)
    body = src.split("timeframes", 1)[1]
    return set(re.findall(r'"(\d+[mhd])"\s*:', body))


class TestConnectorConsistency:
    """映射表必须与 ccxt_connector 实际支持的周期一致。

    这是最危险的失败模式：映射表里只要有一个 connector 不认的代码，
    fetch / scan 就会在拉数据时崩掉，而纯字符串单测依然全绿。
    """

    def test_connector_parse_is_valid(self) -> None:
        """先确认解析器本身有效，否则下面的断言可能是假绿。"""
        supported = _connector_supported_periods()
        assert {"1m", "30m", "1d"} <= supported

    def test_all_mapped_codes_supported_by_connector(self) -> None:
        """CZSC_TO_CCXT 是 to_ccxt_period 的输出域，必须全部可拉取。

        注意这里断言的是 CZSC_TO_CCXT 而非 CCXT_TO_CZSC：后者是纯名称
        翻译表（含 connector 拉不到的 1w/1M），前者才是拉数据的实际取值域。
        """
        supported = _connector_supported_periods()
        unsupported = set(CZSC_TO_CCXT.values()) - supported
        assert not unsupported, (
            f"拉数取值域含 ccxt_connector 不支持的周期 {sorted(unsupported)}；"
            f"这些周期会让 fetch/scan 拉数据时抛 ValueError"
        )

    def test_ccxt_to_czsc_is_consistent_with_reverse(self) -> None:
        """CZSC_TO_CCXT 必须是 CCXT_TO_CZSC 的可拉取子集的反转，不能各写一份。"""
        expected = {v: k for k, v in CCXT_TO_CZSC.items() if k in _connector_supported_periods()}
        assert CZSC_TO_CCXT == expected

    @pytest.mark.parametrize("alias", ["1m", "5m", "15m", "30m", "1h", "2h", "4h", "6h", "1d"])
    def test_roundtrip_output_is_connector_supported(self, alias: str) -> None:
        """to_ccxt_period 的每个输出都必须是 connector 真能拉的周期。"""
        code, _ = to_ccxt_period(alias)
        assert code in _connector_supported_periods(), f"{alias} -> {code} 无法被 connector 拉取"

    def test_non_pullable_czsc_freqs_raise(self) -> None:
        """czsc 能用但内置 connector 拉不到的周期必须明确报错，而不是返回错误代码。

        周线/月线/季线/年线 在 czsc 侧是合法周期（format_standard_kline 接受），
        但内置 ccxt_connector 没有对应的 period 代码，拉数据必然失败。
        """
        for freq in ["周线", "月线", "季线", "年线", "3分钟", "20分钟", "2分钟"]:
            with pytest.raises(ValueError):
                to_ccxt_period(freq)

    def test_pullable_freqs_still_work(self) -> None:
        """收窄映射表不能误伤真能拉的周期。"""
        for freq, code in [("1分钟", "1m"), ("30分钟", "30m"), ("120分钟", "2h"), ("日线", "1d")]:
            assert to_ccxt_period(freq)[0] == code


# --------------------------------------------------------------------------- #
# 防回归：必须用 7×24 数据验证，mock 数据会假绿
# --------------------------------------------------------------------------- #


class TestRealWorld724Calendar:
    """负向对照：mock 数据测不出 F240 问题。

    czsc 的 mock 数据是 09:30–15:00 的 A 股式日历；而 F240/F360 的失败
    恰恰源于 7×24 市场的时间戳无法对齐 A 股周期边界。用 mock 数据做集成
    测试会给出假绿 —— 这里手工构造真正连续的 7×24 K 线。
    """

    @staticmethod
    def _crypto_30m_bars(n: int = 2400):
        import pandas as pd

        from czsc import format_standard_kline

        dt = pd.date_range("2025-01-01 00:30", periods=n, freq="30min")
        df = pd.DataFrame(
            {
                "dt": dt,
                "symbol": "BTCUSDT",
                "open": 100.0,
                "close": 101.0,
                "high": 102.0,
                "low": 99.0,
                "vol": 1000.0,
                "amount": 100000.0,
            }
        )
        return format_standard_kline(df, freq="30分钟")

    @pytest.mark.parametrize("freq", ["60分钟", "120分钟", "日线"])
    def test_usable_freqs_work_on_724(self, freq: str) -> None:
        from czsc import BarGenerator

        bg = BarGenerator(base_freq="30分钟", freqs=["30分钟", freq], max_count=2000)
        for bar in self._crypto_30m_bars():
            bg.update(bar)
        assert len(bg.bars[freq]) > 0

    def test_degrade_set_is_exactly_the_failing_ones(self) -> None:
        """CZSC_UNUSABLE_CRYPTO 必须恰好等于实测失败的集合 —— 不多不少。

        比「断言常量等于字面量」有信息量：多收了会白白降级，少收了会运行时炸。
        """
        from czsc import BarGenerator

        bars = self._crypto_30m_bars()
        actually_failed = set()
        for freq in ["60分钟", "120分钟", "240分钟", "360分钟", "日线"]:
            bg = BarGenerator(base_freq="30分钟", freqs=["30分钟", freq], max_count=2000)
            try:
                for bar in bars:
                    bg.update(bar)
            except Exception:
                actually_failed.add(freq)
        assert actually_failed == CZSC_UNUSABLE_CRYPTO


# --------------------------------------------------------------------------- #
# 防回归：静默口径错误（把 30分钟 数据原样标成 120分钟）
# --------------------------------------------------------------------------- #


def _ohlcv_df(pd_freq: str, n: int, start: str = "2025-01-01 00:30"):
    """构造 7×24 连续 K 线（价格单调上升，保证有笔可识别）。"""
    import pandas as pd

    dt = pd.date_range(start, periods=n, freq=pd_freq)
    base = pd.Series(range(n), dtype="float64") * 0.1 + 100.0
    return pd.DataFrame(
        {
            "dt": dt,
            "symbol": "BTCUSDT",
            "open": base,
            "close": base + 0.5,
            "high": base + 1.0,
            "low": base - 1.0,
            "vol": 1000.0,
            "amount": 100000.0,
        }
    )


class TestInferBaseFreq:
    """从 K 线时间戳推断数据自身周期 —— 不让用户手填，也不允许我们瞎猜。"""

    @pytest.mark.parametrize(
        ("pd_freq", "expected"),
        [
            ("1min", "1分钟"),
            ("5min", "5分钟"),
            ("30min", "30分钟"),
            ("1h", "60分钟"),
            ("2h", "120分钟"),
            ("4h", "240分钟"),
            ("1D", "日线"),
        ],
    )
    def test_infer_from_timestamps(self, pd_freq: str, expected: str) -> None:
        assert infer_base_freq(_ohlcv_df(pd_freq, 200)) == expected

    def test_single_bar_raises(self) -> None:
        """单根 K 线没有间隔可测，必须报错而不是猜一个。"""
        with pytest.raises(ValueError):
            infer_base_freq(_ohlcv_df("30min", 1))

    def test_missing_dt_column_raises(self) -> None:
        import pandas as pd

        with pytest.raises(ValueError):
            infer_base_freq(pd.DataFrame({"open": [1.0]}))


class TestBuildBars:
    """build_bars —— 统一入口，消除「把 30分钟 数据原样标成 120分钟」的口径错误。

    这是本轮最重要的修复：``format_standard_kline(df_30m, freq="120分钟")``
    会**静默成功**，把 30分钟 K 线贴上 120分钟 标签，笔/中枢全部失真，
    而且没有任何异常或警告（2026-09-30 实测）。
    """

    def test_same_freq_passthrough(self) -> None:
        bars, base = build_bars(_ohlcv_df("30min", 300), "30分钟")
        assert base == "30分钟"
        assert len(bars) == 300

    def test_accepts_ccxt_code_as_target(self) -> None:
        bars, base = build_bars(_ohlcv_df("30min", 300), "30m")
        assert base == "30分钟"
        assert len(bars) == 300

    def test_resample_30m_to_120m(self) -> None:
        bars, base = build_bars(_ohlcv_df("30min", 3000), "120分钟")
        assert base == "30分钟"
        assert len(bars) == 750, f"期望 3000/4=750 根，实得 {len(bars)} 根"

    def test_resample_30m_to_60m(self) -> None:
        bars, _ = build_bars(_ohlcv_df("30min", 3000), "60分钟")
        assert len(bars) == 1500

    def test_resample_30m_to_daily(self) -> None:
        bars, _ = build_bars(_ohlcv_df("30min", 3000), "日线")
        assert len(bars) == 63

    def test_explicit_base_freq_overrides_inference(self) -> None:
        bars, base = build_bars(_ohlcv_df("30min", 3000), "120分钟", base_freq="30分钟")
        assert base == "30分钟"
        assert len(bars) == 750

    def test_no_silent_relabel(self) -> None:
        """核心防回归：请求 120分钟 时必须真的合成，而不是原样返回 3000 根。"""
        bars, _ = build_bars(_ohlcv_df("30min", 3000), "120分钟")
        assert len(bars) != 3000, "30分钟 数据被原样标成 120分钟 = 静默口径错误"

    def test_raises_when_target_finer_than_base(self) -> None:
        """不能反向拆解：日线数据变不出 30分钟。"""
        with pytest.raises(ValueError):
            build_bars(_ohlcv_df("1D", 100), "30分钟")

    def test_raises_when_base_not_usable_in_czsc(self) -> None:
        """4h 原始数据在 czsc 中连标签都不接受，必须明确报错而非硬塞。"""
        with pytest.raises(ValueError):
            build_bars(_ohlcv_df("4h", 300), "120分钟")

    def test_degraded_target_still_resamples(self) -> None:
        """目标 4h 被降级为 120分钟 后，仍必须按 120分钟 真正合成。"""
        bars, base = build_bars(_ohlcv_df("30min", 3000), "4h")
        assert base == "30分钟"
        assert len(bars) == 750


class TestBuildBarsGuards:
    """build_bars 的所有失败路径都必须是 ValueError。

    CLI（``czsc_toolkit.main``）只捕 ValueError；抛 KeyError/TypeError
    会把 traceback 直接甩给用户。
    """

    def test_explicit_base_freq_alias_not_silently_degraded(self) -> None:
        """声明数据是 4h 时必须报错，不能静默当成 120分钟。

        这是最隐蔽的静默口径错误：base 与 target 都被 ``resolve_freq``
        降级成 120分钟，于是 ``base == target`` 分支直接返回原始 K 线，
        把 4h 数据贴上 120分钟 标签 —— 正是本模块要杜绝的失败模式。
        """
        with pytest.raises(ValueError):
            build_bars(_ohlcv_df("4h", 300), "120分钟", base_freq="4h")

    def test_explicit_base_freq_inconsistent_with_data_raises(self) -> None:
        """声明 1h 但数据其实是 30分钟 → 报错，不能把 30分钟 当 1h 用。"""
        with pytest.raises(ValueError):
            build_bars(_ohlcv_df("30min", 3000), "60分钟", base_freq="1h")

    def test_explicit_base_freq_consistent_still_works(self) -> None:
        """一致性校验不能误伤正确声明。"""
        bars, base = build_bars(_ohlcv_df("30min", 3000), "120分钟", base_freq="30分钟")
        assert base == "30分钟"
        assert len(bars) == 750

    @pytest.mark.parametrize("bad", ["4h", "6h", "240分钟", "360分钟"])
    def test_unusable_base_freq_raises_valueerror(self, bad: str) -> None:
        """czsc 不支持的周期作数据周期时，必须报 ValueError 而非 KeyError。"""
        with pytest.raises(ValueError):
            build_bars(_ohlcv_df("4h", 300), "120分钟", base_freq=bad)

    @pytest.mark.parametrize("target", ["月线", "季线", "年线"])
    def test_non_fixed_length_target_raises_valueerror(self, target: str) -> None:
        """月线/季线/年线 无固定长度，不能从细周期合成 —— 且必须报 ValueError。"""
        with pytest.raises(ValueError):
            build_bars(_ohlcv_df("1D", 300), target)

    def test_non_fixed_length_passthrough_when_base_matches(self) -> None:
        """数据本身就是月线时，同周期直转应可用。

        间隔 30 天推断不出周期（自然月长度不一），此时信任显式声明。
        """
        bars, base = build_bars(_ohlcv_df("30D", 100), "月线", base_freq="月线")
        assert base == "月线"
        assert len(bars) == 100

    def test_base_freq_unmappable_interval_raises(self) -> None:
        """数据间隔无法映射时必须报错，不能因为「推断失败」就无条件信任声明。

        ``8h``/``12h`` 是 connector 可拉周期，但 czsc 侧无对应中文名，
        间隔 28800s / 43200s 映射不到任何周期。若此时信任声明，就会把
        8h 数据当成 30分钟 用 —— 显式声明反而比不声明更不安全。
        """
        with pytest.raises(ValueError):
            build_bars(_ohlcv_df("8h", 300), "120分钟", base_freq="30分钟")

    def test_base_freq_fewer_than_two_bars_trusts_declaration(self) -> None:
        """只有 1 根 K 线时确实无从推断，此时才信任声明。"""
        bars, base = build_bars(_ohlcv_df("30min", 1), "30分钟", base_freq="30分钟")
        assert base == "30分钟"
        assert len(bars) == 1

    @pytest.mark.parametrize("bad", ["3d", "8h", "", "   "])
    def test_unparseable_base_freq_raises(self, bad: str) -> None:
        with pytest.raises(ValueError):
            build_bars(_ohlcv_df("30min", 300), "30分钟", base_freq=bad)

    def test_non_fixed_base_freq_raises_when_target_differs(self) -> None:
        """数据是月线、目标是日线 —— 必须报 ValueError（而不是 KeyError）。"""
        with pytest.raises(ValueError):
            build_bars(_ohlcv_df("30D", 100), "日线", base_freq="月线")

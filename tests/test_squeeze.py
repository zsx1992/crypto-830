"""
squeeze 模块单测 —— 不联网，纯逻辑验证

核心断言：模块必须能区分「正在充能的挤压」和「已经引爆的挤压」。
这是它存在的唯一理由。如果 EVAA（OI 降）和 RIVER（OI 涨）拿一样的分，
那这个模块就是废的。
"""

import unittest

from src.squeeze import (
    DerivSnapshot,
    SqueezeAnalyzer,
    to_ccy,
    to_inst_id,
)

CFG = {
    "thresholds": {
        "funding_neg_watch": -0.0005,
        "funding_neg_severe": -0.0030,
        "funding_pos_watch": 0.0005,
        "funding_pos_severe": 0.0015,
        "ls_ratio_low": 0.80,
        "ls_ratio_high": 2.00,
        "oi_surge_pct": 20.0,
        "oi_drain_pct": -15.0,
        "min_score": 55.0,
        "high_score": 72.0,
        "extreme_score": 85.0,
    }
}


def snap(symbol="TESTUSDT", funding=None, oi_series=None, ls_series=None):
    return DerivSnapshot(
        symbol=symbol,
        inst_id=to_inst_id(symbol),
        ccy=to_ccy(symbol),
        funding_now=funding,
        oi_series=oi_series or [],
        ls_series=ls_series or [],
        oi_now=oi_series[-1] if oi_series else None,
    )


class TestSymbolConversion(unittest.TestCase):
    def test_inst_id(self):
        self.assertEqual(to_inst_id("BTCUSDT"), "BTC-USDT-SWAP")
        self.assertEqual(to_inst_id("btcusdt"), "BTC-USDT-SWAP")

    def test_ccy_strips_leverage_prefix(self):
        self.assertEqual(to_ccy("BTCUSDT"), "BTC")
        self.assertEqual(to_ccy("1000PEPEUSDT"), "PEPE")
        self.assertEqual(to_ccy("1000SHIBUSDT"), "SHIB")

    def test_ccy_plain(self):
        self.assertEqual(to_ccy("KITEUSDT"), "KITE")
        self.assertEqual(to_ccy("RIVERUSDT"), "RIVER")


class TestFundingScore(unittest.TestCase):
    def setUp(self):
        self.a = SqueezeAnalyzer(CFG)

    def test_negative_funding_is_short_squeeze(self):
        score, direction = self.a._funding_score(-0.0036)
        self.assertEqual(direction, "short_squeeze")
        self.assertAlmostEqual(score, 40.0, places=1)

    def test_positive_funding_is_long_squeeze(self):
        score, direction = self.a._funding_score(0.0015)
        self.assertEqual(direction, "long_squeeze")
        self.assertAlmostEqual(score, 40.0, places=1)

    def test_neutral_funding_no_direction(self):
        score, direction = self.a._funding_score(0.0001)
        self.assertIsNone(direction)
        self.assertEqual(score, 0.0)

    def test_missing_funding(self):
        score, direction = self.a._funding_score(None)
        self.assertIsNone(direction)
        self.assertEqual(score, 0.0)


class TestOiTrend(unittest.TestCase):
    def setUp(self):
        self.a = SqueezeAnalyzer(CFG)

    def test_rising_oi_full_score(self):
        score, trend = self.a._oi_score(35.0)
        self.assertEqual(trend, "rising")
        self.assertAlmostEqual(score, 35.0, places=1)

    def test_falling_oi_low_score(self):
        score, trend = self.a._oi_score(-17.0)
        self.assertEqual(trend, "falling")
        self.assertAlmostEqual(score, 6.0, places=1)

    def test_flat_oi_mid_score(self):
        score, trend = self.a._oi_score(0.0)
        self.assertEqual(trend, "flat")
        self.assertTrue(10 < score < 25)

    def test_unknown_oi_neutral(self):
        score, trend = self.a._oi_score(None)
        self.assertEqual(trend, "unknown")
        self.assertAlmostEqual(score, 17.5, places=1)


class TestRealCases(unittest.TestCase):
    """
    用 2026-11-30 的真实结构做回归样本。
    数字来自 CoinGlass / FXStreet 的公开快照，取近似值。
    """

    def setUp(self):
        self.a = SqueezeAnalyzer(CFG)

    def test_river_type_charging_squeeze_scores_high(self):
        """
        RIVER：费率 -0.36%，OI 涨 114%，空头还在加仓 → 弹药充足
        """
        s = snap(
            "RIVERUSDT",
            funding=-0.0036,
            oi_series=[100.0] * 5 + [214.0],   # +114%
            ls_series=[0.72, 0.68, 0.65],      # 空头主导
        )
        r = self.a.evaluate(s)
        self.assertIsNotNone(r)
        self.assertEqual(r.direction, "short_squeeze")
        self.assertEqual(r.oi_trend, "rising")
        self.assertGreaterEqual(r.score, 85.0)
        self.assertEqual(r.level, "extreme")

    def test_evaa_type_spent_squeeze_scores_lower(self):
        """
        EVAA：价格已涨 400%，但 OI 下降 17% —— 强平买盘打完了。
        同样的费率方向，分数必须显著低于充能中的情形。
        这正是「别追最后一棒」的量化表达。
        """
        s = snap(
            "EVAAUSDT",
            funding=0.0010,                     # 费率已转正，多头开始付费
            oi_series=[120.0] * 5 + [99.6],    # -17%
            ls_series=[1.5, 1.8, 2.1],         # 已经翻多
        )
        r = self.a.evaluate(s)

        # 费率 0.001 刚进正向观察区，强度低 → 总分够不到 min_score
        self.assertIsNone(
            r,
            "EVAA 型（费率仅小幅转正 + OI 缩水）不应触发预警，"
            "否则就是追高信号"
        )

    def test_kite_type_long_squeeze(self):
        """
        KITE：多头拥挤（账户多空比 36.7% 多≈0.58? 实际 CMC 口径不同），
        这里用「费率正 + 多空比高 + OI 增」构造多头踩踏结构
        """
        s = snap(
            "KITEUSDT",
            funding=0.0015,
            oi_series=[100.0] * 5 + [125.0],
            ls_series=[2.4, 2.5, 2.6],
        )
        r = self.a.evaluate(s)
        self.assertIsNotNone(r)
        self.assertEqual(r.direction, "long_squeeze")
        self.assertEqual(r.level, "extreme")

    def test_quiet_market_returns_none(self):
        s = snap("BTCUSDT", funding=0.0001, oi_series=[100.0, 101.0],
                 ls_series=[1.0, 1.02])
        self.assertIsNone(self.a.evaluate(s))

    def test_no_data_returns_none(self):
        self.assertIsNone(self.a.evaluate(DerivSnapshot("XUSDT", "X-USDT-SWAP", "X")))


class TestScoringInvariant(unittest.TestCase):
    """不变量：同样拥挤，OI 越大涨分越高"""

    def test_oi_rising_beats_oi_falling(self):
        """
        不变量：同样的拥挤度，OI 在涨的分必须高于 OI 在撤的分。
        费率/多空比调到足够强，保证两边都能过触发线，才测得出差异。
        """
        a = SqueezeAnalyzer(CFG)
        base = dict(funding=-0.003, ls_series=[0.3])

        rising = a.evaluate(snap("AUSDT", oi_series=[100.0] * 5 + [130.0], **base))
        falling = a.evaluate(snap("BUSDT", oi_series=[100.0] * 5 + [85.0], **base))

        self.assertIsNotNone(rising)
        self.assertIsNotNone(falling)
        self.assertEqual(rising.oi_trend, "rising")
        self.assertEqual(falling.oi_trend, "falling")
        self.assertGreater(rising.score, falling.score)

    def test_score_bounded_0_100(self):
        a = SqueezeAnalyzer(CFG)
        r = a.evaluate(snap(
            "ZUSDT",
            funding=-0.01,                  # 极端负
            oi_series=[100.0] * 5 + [500.0],  # 极端增
            ls_series=[0.3],                # 极端空头
        ))
        self.assertIsNotNone(r)
        self.assertLessEqual(r.score, 100.0)
        self.assertGreater(r.score, 0)


if __name__ == "__main__":
    unittest.main(verbosity=2)

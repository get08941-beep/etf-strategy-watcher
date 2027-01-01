#!/usr/bin/env python3
"""
Offline Unit & Strategy-Invariant Test Suite for Market Signal Watcher.
- Runs 100% offline with synthetic dummy portfolio data (ZERO real holdings, target prices, or secrets).
- Guards against regressions across all critical buying rules, premium gates, macro brakes,
  intraday volume normalization, leveraged time-stops, and public-repo privacy hygiene.
"""
import os
import re
import sys
import unittest
from datetime import datetime, timedelta, timezone

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if REPO_ROOT not in sys.path:
    sys.path.insert(0, REPO_ROOT)

import adversarial_review as ar
import monitor_portfolio as mp

TW_TZ = timezone(timedelta(hours=8))


def make_synthetic_cfg():
    """Return a purely synthetic portfolio config with round placeholder values."""
    return {
        "twse_deep_discount_pct": -0.50,
        "holdings": [
            {"code": "0050", "category": "國內ETF", "yf_symbol": "0050.TW", "units": 1000, "currency": "TWD", "reference_price": 100.0},
            {"code": "00713", "category": "國內ETF", "yf_symbol": "00713.TW", "units": 1000, "currency": "TWD", "reference_price": 50.0},
            {"code": "00878", "category": "國內ETF", "yf_symbol": "00878.TW", "units": 1000, "currency": "TWD", "reference_price": 20.0},
            {"code": "00406A", "category": "國內ETF", "yf_symbol": "00406A.TW", "units": 1000, "currency": "TWD", "reference_price": 10.0},
            {"code": "00931B", "category": "國內ETF", "yf_symbol": "00931B.TWO", "units": 1000, "currency": "TWD", "reference_price": 15.0},
            {"code": "00687B", "category": "國內ETF", "yf_symbol": "00687B.TWO", "units": 1000, "currency": "TWD", "reference_price": 30.0},
            {"code": "00937B", "category": "國內ETF", "yf_symbol": "00937B.TWO", "units": 1000, "currency": "TWD", "reference_price": 15.0},
            {"code": "00933B", "category": "國內ETF", "yf_symbol": "00933B.TWO", "units": 1000, "currency": "TWD", "reference_price": 16.0},
        ],
        "custom_strategies": {
            "0050": {
                "yf_symbol": "0050.TW",
                "max_abs_premium_pct": 0.30,
                "near_alert_pct": 1.5,
                "deep_floor_bias20_pct": -6.0,
                "deep_floor_vol_mult": 1.5,
                "floor_bias20_min_pct": -4.89,
                "floor_rsi14_max": 35.0,
                "tiers": [
                    {"tier": "第2階", "price": 90.0, "shares": 1000, "est_twd": 90000},
                    {"tier": "第3階", "price": 80.0, "shares": 2000, "est_twd": 160000},
                ],
            },
            "00713": {
                "yf_symbol": "00713.TW",
                "max_abs_premium_pct": 0.30,
                "confirm_rsi14": 32.0,
                "nhi_safe_max_lots": 10,
                "held_lots": 2,
                "target_prices": [
                    {"label": "第1目標", "price": 48.0},
                    {"label": "第2目標", "price": 45.0},
                ],
            },
            "00878": {
                "yf_symbol": "00878.TW",
                "max_abs_premium_pct": 0.30,
                "confirm_rsi14": 32.0,
                "nhi_safe_max_lots": 20,
                "held_lots": 5,
                "target_prices": [{"label": "第1目標", "price": 18.0}],
            },
            "00406A": {
                "yf_symbol": "00406A.TW",
                "no_chase_premium_pct": 1.0,
                "max_total_asset_pct": 5.0,
                "friday_tdcc_reminder": True,
            },
            "00685L": {
                "yf_symbol": "00685L.TW",
                "safe_premium_pct": 0.50,
                "hard_stop_premium_pct": 0.80,
                "track_a_0050_bias20_pct": -3.0,
                "track_b_0050_rsi14": 32.0,
                "hard_stop_loss_pct": -10.0,
                "tp1_gain_pct": 15.0,
                "tp2_gain_min_pct": 25.0,
                "max_hold_trading_days": 25,
                "entry_cost": None,
                "entry_date": None,
            },
            "00931B": {"yf_symbol": "00931B.TWO"},
            "00687B": {"yf_symbol": "00687B.TWO"},
            "00937B": {"yf_symbol": "00937B.TWO"},
            "00933B": {"yf_symbol": "00933B.TWO"},
            "00864B": {"yf_symbol": "00864B.TWO"},
            "VOO": {
                "yf_symbol": "VOO",
                "reserve_usd": 10000,
                "correction_drawdown_pct": -10.0,
                "tier1_drawdown_pct": -15.0,
                "tier2_drawdown_pct": -20.0,
                "tier1_alloc_pct": 35,
                "tier2_alloc_pct": 65,
            },
            "GLDM": {
                "yf_symbol": "GLDM",
                "target_min_pct": 3.0,
                "target_max_pct": 5.0,
                "uptrend_dip_pct": -5.0,
                "downtrend_rsi_reclaim": 40.0,
                "downtrend_rsi_floor": 35.0,
            },
        },
        "credit_spread": {
            "levels_bps": {"yellow_min": 120, "orange_min": 150, "red_min": 200},
            "bond_etf_drawdown_orange_pct": -10.0,
        },
    }


def make_snap(
    price=100.0,
    prev_close=100.0,
    prev_adj=None,
    ma5_p=100.0,
    ma5_p_prev=100.0,
    ma20_p=100.0,
    ma20_p_prev=None,
    ma60=95.0,
    ma200=90.0,
    ma200_prev=None,
    ma200_history=None,
    bb_up_p=115.0,
    bias20_pct=0.0,
    min_bias20_5d=0.0,
    rsi2=50.0,
    rsi14=50.0,
    rsi14_prev=None,
    min_rsi14_5d=50.0,
    min_rsi14_10d=50.0,
    min_rsi14_15d=50.0,
    vol_ratio=1.0,
    dd_52w_pct=-2.0,
    prev_dd_52w_pct=None,
    dd_60d_pct=-2.0,
    dd_120d_pct=-2.0,
    hi_52w=105.0,
    date="2026-12-31",
    dates=None,
    date_highs=None,
):
    return {
        "date": date,
        "dates": dates or [date],
        "date_highs": date_highs if date_highs is not None else [(d, price) for d in (dates or [date])],
        "price": price,
        "prev_close": prev_close,
        "adj": price,
        "prev_adj": prev_close if prev_adj is None else prev_adj,
        "high": price,
        "low": price,
        "prev_low": prev_close,
        "vol": 1000.0,
        "avg_vol20": 1000.0,
        "raw_vol_ratio": vol_ratio,
        "vol_mult": 1.0,
        "vol_projected": False,
        "vol_ratio": vol_ratio,
        "day_chg_pct": 0.0,
        "ma5_p": ma5_p,
        "ma5_p_prev": ma5_p_prev,
        "ma20_p": ma20_p,
        "ma20_p_prev": ma20_p if ma20_p_prev is None else ma20_p_prev,
        "bb_up_p": bb_up_p,
        "bb_lo_p": 85.0,
        "bias20_pct": bias20_pct,
        "min_bias20_5d": min_bias20_5d,
        "hi_52w": hi_52w,
        "hi_120d": hi_52w,
        "hi_60d": hi_52w,
        "lo_20d": 90.0,
        "dd_52w_pct": dd_52w_pct,
        "prev_dd_52w_pct": dd_52w_pct if prev_dd_52w_pct is None else prev_dd_52w_pct,
        "dd_120d_pct": dd_120d_pct,
        "dd_60d_pct": dd_60d_pct,
        "ma10": ma5_p,
        "ma20": ma20_p,
        "ma60": ma60,
        "ma200": ma200,
        "ma200_prev": ma200 if ma200_prev is None else ma200_prev,
        "ma200_history": ma200_history,
        "above_ma200": price > ma200,
        "ma20_prev": ma20_p,
        "ma60_prev": ma60,
        "rsi2": rsi2,
        "rsi14": rsi14,
        "rsi14_prev": rsi14 if rsi14_prev is None else rsi14_prev,
        "min_rsi14_5d": min_rsi14_5d,
        "min_rsi14_10d": min_rsi14_10d,
        "min_rsi14_15d": min_rsi14_15d,
        "bb_lo": 85.0,
        "bb_up": bb_up_p,
        "z20": 0.0,
        "slope20_score": None,
        "slope20_r2": None,
        "slope20_score_prev": None,
        "slope20_r2_prev": None,
        "ewmac": None,
        "ewmac_prev": None,
    }


class TestStrategyInvariants(unittest.TestCase):
    def test_deep_discount_strict_whitelist_blocks_long_bonds_and_satellites(self):
        """Regression guard: long-duration bonds (00931B/00687B), satellites (00406A),
        short bonds (00864B), leveraged ETFs (00685L), and green-light IG bonds (00937B/00933B)
        must NEVER emit deep-discount buy alerts.
        """
        cfg = make_synthetic_cfg()
        snaps = {
            "0050": make_snap(price=100.0),
            "00713": make_snap(price=55.0),
            "00878": make_snap(price=22.0),
            "00406A": make_snap(price=10.0),
            "00685L": make_snap(price=80.0),
        }
        twse_nav = {
            "00931B": {"market_price": 14.5, "est_nav": 14.8, "premium_pct": -2.03},
            "00687B": {"market_price": 29.0, "est_nav": 29.5, "premium_pct": -1.69},
            "00937B": {"market_price": 14.7, "est_nav": 15.0, "premium_pct": -2.00},
            "00933B": {"market_price": 15.7, "est_nav": 16.0, "premium_pct": -1.88},
            "00406A": {"market_price": 9.8, "est_nav": 10.0, "premium_pct": -2.00},
            "00864B": {"market_price": 40.0, "est_nav": 40.5, "premium_pct": -1.23},
            "00685L": {"market_price": 78.0, "est_nav": 80.0, "premium_pct": -2.50},
            "0050": {"market_price": 99.2, "est_nav": 100.0, "premium_pct": -0.80},
        }
        alerts = mp.evaluate_custom_tw_strategies(cfg, snaps, twse_nav, total_twd=1_000_000, is_friday=False)
        disc_codes = {a["code"] for a in alerts if "DEEP_DISCOUNT" in a["key_suffix"]}
        self.assertEqual(disc_codes, {"0050"})
        forbidden = {"00931B", "00687B", "00937B", "00933B", "00406A", "00864B", "00685L"}
        for a in alerts:
            self.assertNotIn(a["code"], forbidden, f"Forbidden code emitted alert: {a}")

    def test_00685l_premium_hard_stop_never_triggers_urgent_buy(self):
        """Bug 1 regression: 00685L V3 entry blocked by > +0.80% premium MUST NOT enter buy_hits."""
        cfg = make_synthetic_cfg()
        snaps = {
            "0050": make_snap(price=98.0, ma60=95.0, min_bias20_5d=-3.5),
            "00685L": make_snap(price=82.0, prev_close=79.5, ma5_p=81.0, ma5_p_prev=80.0),
        }
        twse_nav = {"00685L": {"market_price": 82.0, "est_nav": 81.1, "premium_pct": 1.11}}
        alerts = mp.evaluate_custom_tw_strategies(cfg, snaps, twse_nav, total_twd=1_000_000, is_friday=False)
        v3_alerts = [a for a in alerts if "00685L:V3_TRACK_A" in a["key_suffix"]]
        self.assertEqual(len(v3_alerts), 1)
        self.assertTrue(v3_alerts[0].get("blocked"))
        self.assertIn(":PREM_BLOCKED", v3_alerts[0]["key_suffix"])
        self.assertLessEqual(v3_alerts[0]["level"], 3)

        buy_hits, max_prio = mp.classify_alerts(alerts)
        self.assertEqual(buy_hits, [])
        self.assertLess(max_prio, 5)

    def test_tw_spot_premium_hard_gate_blocks_overpriced_0050_and_00713(self):
        """Bug 3 regression: 0050/00713 hitting target price with premium > +0.30% must be blocked."""
        cfg = make_synthetic_cfg()
        snaps = {
            "0050": make_snap(price=89.5, prev_close=89.5),
            "00713": make_snap(price=47.5, prev_close=47.5, rsi14=29.0),
        }
        # Overpriced premium (+0.55%) -> blocked
        nav_high = {
            "0050": {"market_price": 89.5, "est_nav": 89.0, "premium_pct": 0.56},
            "00713": {"market_price": 47.5, "est_nav": 47.2, "premium_pct": 0.64},
        }
        alerts_blocked = mp.evaluate_custom_tw_strategies(cfg, snaps, nav_high, total_twd=1_000_000, is_friday=False)
        buy_hits_blocked, _ = mp.classify_alerts(alerts_blocked)
        self.assertEqual(buy_hits_blocked, [])
        self.assertTrue(all(a.get("blocked") for a in alerts_blocked))

        # Clean premium (+0.10%) -> fires normally
        nav_ok = {
            "0050": {"market_price": 89.5, "est_nav": 89.41, "premium_pct": 0.10},
            "00713": {"market_price": 47.5, "est_nav": 47.45, "premium_pct": 0.11},
        }
        alerts_ok = mp.evaluate_custom_tw_strategies(cfg, snaps, nav_ok, total_twd=1_000_000, is_friday=False)
        buy_hits_ok, max_prio_ok = mp.classify_alerts(alerts_ok)
        self.assertEqual({a["code"] for a in buy_hits_ok}, {"0050", "00713"})
        self.assertEqual(max_prio_ok, 5)

    def test_macro_gate_blocks_00685l_and_guards_spot_buys_but_preserves_stops_and_crash(self):
        """Bug 2 regression: DAA red (2/2) or VIX panic inversion (>=1.05) must gate leveraged & spot buys,
        while preserving stop-losses and generational crash alerts (VOO -20%, IG OAS RED).
        """
        raw_alerts = [
            {"level": 5, "key_suffix": "00685L:V3_TRACK_A", "code": "00685L", "headline": "685 buy", "detail": "d"},
            {"level": 5, "key_suffix": "0050:TIER_90.0", "code": "0050", "headline": "50 tier", "detail": "d"},
            {"level": 5, "key_suffix": "VOO:DD15", "code": "VOO", "headline": "voo -15%", "detail": "d"},
            {"level": 5, "key_suffix": "VOO:DD20", "code": "VOO", "headline": "voo -20%", "detail": "d"},
            {"level": 5, "key_suffix": "IG_OAS:RED", "code": "債券燈號", "headline": "oas red", "detail": "d"},
            {"level": 5, "key_suffix": "00685L:HARD_STOP", "code": "00685L", "headline": "hard stop", "detail": "d"},
        ]
        daa_red = {"bad": 2, "vwo_pct": -5.0, "agg_pct": -2.0, "lamp": "🔴 紅燈"}
        vix_inv = {"panic_brake": True, "ratio": 1.12, "lamp": "🔴 恐慌倒掛煞車"}

        gated = mp.apply_macro_gates(raw_alerts, daa_canary=daa_red, vix_term=vix_inv)
        by_orig = {a["key_suffix"].split(":MACRO_")[0]: a for a in gated}

        self.assertTrue(by_orig["00685L:V3_TRACK_A"].get("blocked"))
        self.assertTrue(by_orig["0050:TIER_90.0"].get("blocked"))
        self.assertTrue(by_orig["VOO:DD15"].get("blocked"))
        self.assertFalse(by_orig["VOO:DD20"].get("blocked", False))
        self.assertFalse(by_orig["IG_OAS:RED"].get("blocked", False))
        self.assertFalse(by_orig["00685L:HARD_STOP"].get("blocked", False))
        self.assertEqual(by_orig["00685L:HARD_STOP"]["level"], 5)

        buy_hits, _ = mp.classify_alerts(gated)
        self.assertEqual({a["key_suffix"] for a in buy_hits}, {"VOO:DD20", "IG_OAS:RED"})

    def test_intraday_volume_multiplier_and_zero_stale_volume(self):
        """Bug 4 regression: time-of-day volume multiplier normalizes partial TW session volume,
        and zero-volume synthetic bars never produce fake 1.5x spikes.
        """
        # 11:15 TST on Wednesday = 135 mins elapsed -> 270 / 135 = 2.0x
        midday = datetime(2026, 12, 30, 11, 15, tzinfo=TW_TZ)
        self.assertAlmostEqual(mp.estimate_tw_intraday_vol_multiplier(midday), 2.0, places=3)

        # 09:05 TST -> floored at 15 mins -> 270 / 15 = 18 -> capped at 8.0x
        early = datetime(2026, 12, 30, 9, 5, tzinfo=TW_TZ)
        self.assertAlmostEqual(mp.estimate_tw_intraday_vol_multiplier(early), 8.0, places=3)

        # 14:00 TST (after close) & Saturday -> 1.0x
        after_close = datetime(2026, 12, 30, 14, 0, tzinfo=TW_TZ)
        weekend = datetime(2026, 12, 26, 10, 30, tzinfo=TW_TZ)
        self.assertEqual(mp.estimate_tw_intraday_vol_multiplier(after_close), 1.0)
        self.assertEqual(mp.estimate_tw_intraday_vol_multiplier(weekend), 1.0)

        # Snapshot volume projection & zero-volume safety
        rows = [
            {"date": f"2026-11-{d:02d}", "close": 100.0, "adj": 100.0, "high": 101.0, "low": 99.0, "vol": 1000.0}
            for d in range(1, 25)
        ]
        rows.append({"date": "2026-12-01", "close": 93.0, "adj": 93.0, "high": 94.0, "low": 92.0, "vol": 800.0})
        snap_proj = mp.calc_snapshot(rows, intraday_vol_mult=2.0)
        self.assertAlmostEqual(snap_proj["raw_vol_ratio"], 0.8, places=3)
        self.assertAlmostEqual(snap_proj["vol_ratio"], 1.6, places=3)
        self.assertTrue(snap_proj["vol_projected"])

        rows[-1]["vol"] = 0.0
        snap_zero = mp.calc_snapshot(rows, intraday_vol_mult=2.0)
        self.assertEqual(snap_zero["vol_ratio"], 0.0)
        self.assertFalse(snap_zero["vol_projected"])

    def test_00685l_time_stop_triggers_at_25_trading_days(self):
        """Bug 5 regression: 00685L triggers TIME_STOP once >= 25 trading days have elapsed."""
        cfg = make_synthetic_cfg()
        cfg["custom_strategies"]["00685L"]["entry_cost"] = 80.0
        cfg["custom_strategies"]["00685L"]["entry_date"] = "2026-11-01"
        cfg["custom_strategies"]["00685L"]["max_hold_trading_days"] = 25

        # 26 trading dates strictly after 2026-11-01
        dates_26 = [f"2026-11-{d:02d}" for d in range(2, 28)]
        snaps = {
            "0050": make_snap(price=100.0, bb_up_p=120.0),
            "00685L": make_snap(price=81.0, ma20_p=85.0, date=dates_26[-1], dates=dates_26),
        }
        alerts = mp.evaluate_custom_tw_strategies(cfg, snaps, {}, total_twd=1_000_000, is_friday=False)
        self.assertTrue(any(a["key_suffix"] == "00685L:TIME_STOP" and a["level"] == 5 for a in alerts))

        # Only 10 trading dates elapsed -> must NOT fire TIME_STOP
        dates_10 = dates_26[:10]
        snaps["00685L"] = make_snap(price=81.0, ma20_p=85.0, date=dates_10[-1], dates=dates_10)
        alerts_early = mp.evaluate_custom_tw_strategies(cfg, snaps, {}, total_twd=1_000_000, is_friday=False)
        self.assertFalse(any(a["key_suffix"] == "00685L:TIME_STOP" for a in alerts_early))

    def test_adversarial_review_macro_badges_read_lamp_keys(self):
        """Bug 6 regression: adversarial_review.format_macro_badges must extract 'lamp' keys cleanly."""
        daa = {"bad": 0, "lamp": "🟢 綠燈 (0/2 正常執行風險策略)"}
        vix_ts = {"ratio": 0.88, "lamp": "🟢 平靜正價差 (0.880)"}
        badges = ar.format_macro_badges(daa, vix_ts)
        self.assertEqual(len(badges), 2)
        self.assertIn("DAA金絲雀:🟢 綠燈", badges[0])
        self.assertIn("VIX/VIX3M=0.88(🟢 平靜正價差 (0.880))", badges[1])

    def test_gldm_falling_knife_guard_vs_uptrend_dip(self):
        """Verify GLDM blocks blind -10% catching below MA200, and fires -5% dip above MA200."""
        cfg = make_synthetic_cfg()
        snaps_knife = {
            "GLDM": make_snap(price=80.0, ma20_p=86.0, ma200=90.0, dd_60d_pct=-12.0, rsi14=28.0),
        }
        alerts_knife, _ = mp.evaluate_us_and_macro_strategies(cfg, snaps_knife, {}, 90.0, "TEST", 1_000_000)
        self.assertTrue(any(a["key_suffix"] == "GLDM:FALLING_KNIFE_GUARD" for a in alerts_knife))
        buy_hits_knife, _ = mp.classify_alerts(alerts_knife)
        self.assertEqual(buy_hits_knife, [])

        snaps_up = {
            "GLDM": make_snap(price=95.0, ma20_p=98.0, ma200=88.0, dd_60d_pct=-6.0, rsi14=42.0),
        }
        alerts_up, _ = mp.evaluate_us_and_macro_strategies(cfg, snaps_up, {}, 90.0, "TEST", 1_000_000)
        buy_hits_up, _ = mp.classify_alerts(alerts_up)
        self.assertEqual([a["key_suffix"] for a in buy_hits_up], ["GLDM:V3_UPTREND_DIP"])

    def test_truncate_rows_to_date_replay_integrity(self):
        """Verify --replay-date truncation drops future bars strictly after cutoff_date."""
        rows = [
            {"date": "2026-12-29", "close": 100.0},
            {"date": "2026-12-30", "close": 101.0},
            {"date": "2026-12-31", "close": 102.0},
            {"date": "2027-01-02", "close": 105.0},
        ]
        cut = mp.truncate_rows_to_date(rows, "2026-12-31")
        self.assertEqual([r["date"] for r in cut], ["2026-12-29", "2026-12-30", "2026-12-31"])

    def test_0050_dynamic_weekly_dca_multiplier_1x_2x_3x(self):
        """Option 2 Pillar 1: 0050 dynamic weekly DCA scales 1x / 2x (<MA20) / 3x (<MA60) and emits Monday reminder."""
        self.assertEqual(mp.calc_0050_dynamic_dca(make_snap(price=102.0, ma20_p=100.0, ma60=95.0))[0], 1)
        self.assertEqual(mp.calc_0050_dynamic_dca(make_snap(price=98.0, ma20_p=100.0, ma60=95.0))[0], 2)
        self.assertEqual(mp.calc_0050_dynamic_dca(make_snap(price=92.0, ma20_p=96.0, ma60=98.0))[0], 3)

        cfg = make_synthetic_cfg()
        snaps = {"0050": make_snap(price=92.0, ma20_p=96.0, ma60=98.0)}
        mon_alerts = mp.evaluate_custom_tw_strategies(cfg, snaps, {}, total_twd=1_000_000, is_friday=False, weekday=0)
        tue_alerts = mp.evaluate_custom_tw_strategies(cfg, snaps, {}, total_twd=1_000_000, is_friday=False, weekday=1)
        self.assertTrue(any(a["key_suffix"] == "0050:WEEKLY_DCA_3X" for a in mon_alerts))
        self.assertFalse(any("WEEKLY_DCA_" in a["key_suffix"] for a in tue_alerts))

    def test_0050_aggressive_high_frequency_signals_and_zero_spam_dd52w(self):
        """Option 2 Pillar 2: verify MA200+RSI2<10, right-side MA20+RSI14>=50 flip, and fresh-cross-only DD52W."""
        cfg = make_synthetic_cfg()
        # 2a) Bull sharp pullback: above MA200 + RSI2 < 10
        snaps_rsi2 = {"0050": make_snap(price=101.0, ma200=95.0, rsi2=6.5)}
        alerts_rsi2 = mp.evaluate_custom_tw_strategies(cfg, snaps_rsi2, {}, total_twd=1_000_000, is_friday=False)
        buy_rsi2, _ = mp.classify_alerts(alerts_rsi2)
        self.assertTrue(any(a["key_suffix"] == "0050:AGG_BULL_RSI2" for a in buy_rsi2))

        # 2b) Right-side MA20 + RSI14>=50 flip (fires on transition, does NOT repeat next day)
        snaps_flip = {"0050": make_snap(price=96.0, prev_close=95.5, ma20_p=95.0, ma20_p_prev=95.0, rsi14=51.0, rsi14_prev=48.4)}
        alerts_flip = mp.evaluate_custom_tw_strategies(cfg, snaps_flip, {}, total_twd=1_000_000, is_friday=False)
        self.assertTrue(any(a["key_suffix"] == "0050:AGG_RECLAIM_MA20" for a in alerts_flip))

        snaps_stay = {"0050": make_snap(price=96.5, prev_close=96.0, ma20_p=95.0, ma20_p_prev=95.0, rsi14=52.0, rsi14_prev=51.0)}
        alerts_stay = mp.evaluate_custom_tw_strategies(cfg, snaps_stay, {}, total_twd=1_000_000, is_friday=False)
        self.assertFalse(any(a["key_suffix"] == "0050:AGG_RECLAIM_MA20" for a in alerts_stay))

        # 2c) Dynamic 52W-high drawdown: fires on -7.5% -> -8.3% cross, does NOT spam when staying at -8.5%
        snaps_dd_cross = {"0050": make_snap(price=95.0, dd_52w_pct=-8.3, prev_dd_52w_pct=-7.5)}
        alerts_dd_cross = mp.evaluate_custom_tw_strategies(cfg, snaps_dd_cross, {}, total_twd=1_000_000, is_friday=False)
        self.assertTrue(any(a["key_suffix"] == "0050:DD52W_8" for a in alerts_dd_cross))

        snaps_dd_flat = {"0050": make_snap(price=94.8, dd_52w_pct=-8.5, prev_dd_52w_pct=-8.3)}
        alerts_dd_flat = mp.evaluate_custom_tw_strategies(cfg, snaps_dd_flat, {}, total_twd=1_000_000, is_friday=False)
        self.assertFalse(any("0050:DD52W_" in a["key_suffix"] for a in alerts_dd_flat))

    def test_0050_core_leverage_ma200_switch_on_off_and_gates(self):
        """Option 2 Pillar 3: MA200 ±1.5% 2-day confirmation hysteresis switch cuts whipsaws,
        respects 00685L premium & Macro Gate on ON, and NEVER blocks protective OFF switch.
        """
        cfg = make_synthetic_cfg()

        # Day 1 above +1.5% (101.8 vs MA200=100.0) -> still OFF (streak_on=1), must NOT fire yet
        hist_day1_on = [(95.0, 100.0), (101.8, 100.0)]
        snaps_day1_on = {"0050": make_snap(price=101.8, ma200=100.0, ma200_history=hist_day1_on)}
        alerts_d1 = mp.evaluate_custom_tw_strategies(cfg, snaps_day1_on, {}, total_twd=1_000_000, is_friday=False)
        self.assertFalse(any("CORE_LEV_ON" in a["key_suffix"] for a in alerts_d1))
        st_d1 = mp.calc_0050_core_leverage_status(snaps_day1_on["0050"])
        self.assertFalse(st_d1["on"])
        self.assertEqual(st_d1["streak_on"], 1)

        # Day 2 consecutive above +1.5% (102.0 vs 100.0) -> fires CORE_LEV_ON
        hist_day2_on = [(95.0, 100.0), (101.8, 100.0), (102.0, 100.0)]
        snaps_on = {"0050": make_snap(price=102.0, prev_close=101.8, ma200=100.0, ma200_history=hist_day2_on)}
        alerts_on = mp.evaluate_custom_tw_strategies(cfg, snaps_on, {}, total_twd=1_000_000, is_friday=False)
        buy_on, _ = mp.classify_alerts(alerts_on)
        self.assertTrue(any(a["key_suffix"] == "0050:CORE_LEV_ON" for a in buy_on))

        # Same ON cross when 00685L premium is +1.05% -> blocked
        nav_prem = {"00685L": {"market_price": 82.0, "est_nav": 81.1, "premium_pct": 1.05}}
        alerts_on_prem = mp.evaluate_custom_tw_strategies(cfg, snaps_on, nav_prem, total_twd=1_000_000, is_friday=False)
        self.assertTrue(any(a["key_suffix"] == "0050:CORE_LEV_ON:PREM_BLOCKED" and a.get("blocked") for a in alerts_on_prem))

        # Same ON cross when DAA is red (2/2) -> hard-blocked by Macro Gate
        gated_on = mp.apply_macro_gates(alerts_on, daa_canary={"bad": 2, "lamp": "🔴"})
        buy_gated_on, _ = mp.classify_alerts(gated_on)
        self.assertFalse(any("CORE_LEV_ON" in a["key_suffix"] for a in buy_gated_on))

        # Whipsaw dip inside ±1.5% neutral band (99.0 vs 100.0) -> stays ON, no OFF alert
        hist_whipsaw = [(105.0, 100.0), (99.0, 100.0), (99.2, 100.0)]
        st_whip = mp.calc_0050_core_leverage_status(make_snap(price=99.2, ma200=100.0, ma200_history=hist_whipsaw))
        self.assertTrue(st_whip["on"])
        self.assertFalse(st_whip["crossed_off"])

        # Day 1 below -1.5% (98.0 vs 100.0) -> still ON (streak_off=1), no OFF alert yet
        hist_d1_off = [(105.0, 100.0), (98.0, 100.0)]
        st_d1_off = mp.calc_0050_core_leverage_status(make_snap(price=98.0, ma200=100.0, ma200_history=hist_d1_off))
        self.assertTrue(st_d1_off["on"])
        self.assertEqual(st_d1_off["streak_off"], 1)

        # Day 2 consecutive below -1.5% (97.5 vs 100.0) -> fires protective CORE_LEV_OFF (NEVER blocked!)
        hist_d2_off = [(105.0, 100.0), (98.0, 100.0), (97.5, 100.0)]
        snaps_off = {"0050": make_snap(price=97.5, prev_close=98.0, ma200=100.0, ma200_history=hist_d2_off)}
        alerts_off = mp.evaluate_custom_tw_strategies(cfg, snaps_off, {}, total_twd=1_000_000, is_friday=False)
        gated_off = mp.apply_macro_gates(alerts_off, daa_canary={"bad": 2}, vix_term={"panic_brake": True, "ratio": 1.10})
        self.assertTrue(any(a["key_suffix"] == "0050:CORE_LEV_OFF" and not a.get("blocked") and a["level"] == 5 for a in gated_off))

    def test_0050_reclaim_ma20_allowed_on_daa_red_but_blocked_on_vix_panic(self):
        """Spot 0050 right-side MA20 reclaim stays actionable with split note under DAA red alone,
        but gets downgraded under active VIX/VIX3M panic inversion (>= 1.05).
        """
        raw = [{"level": 5, "key_suffix": "0050:AGG_RECLAIM_MA20", "code": "0050", "headline": "reclaim", "detail": "d"}]
        gated_daa_only = mp.apply_macro_gates(raw, daa_canary={"bad": 2}, vix_term={"panic_brake": False, "ratio": 0.90})
        buy_daa, _ = mp.classify_alerts(gated_daa_only)
        self.assertEqual(len(buy_daa), 1)
        self.assertIn("DAA紅燈", buy_daa[0]["detail"])

        gated_vix = mp.apply_macro_gates(raw, daa_canary={"bad": 2}, vix_term={"panic_brake": True, "ratio": 1.12})
        buy_vix, _ = mp.classify_alerts(gated_vix)
        self.assertEqual(buy_vix, [])

    def test_00713_00878_dynamic_dd52w_and_monday_dca(self):
        """00713/00878 fresh-cross DD52W (-5/-8/-10%) fires without spam and respects Macro Gate."""
        cfg = make_synthetic_cfg()
        snaps = {
            "00713": make_snap(price=52.0, prev_close=53.0, ma20_p=55.0, ma60=57.0, dd_52w_pct=-8.4, prev_dd_52w_pct=-7.2),
            "00878": make_snap(price=21.0, prev_close=21.5, ma20_p=22.0, ma60=23.0, dd_52w_pct=-10.2, prev_dd_52w_pct=-9.5),
        }
        alerts = mp.evaluate_custom_tw_strategies(cfg, snaps, {}, total_twd=1_000_000, is_friday=False, weekday=0)
        keys = {a["key_suffix"] for a in alerts}
        self.assertIn("00713:DD52W_8", keys)
        self.assertIn("00878:DD52W_10", keys)
        self.assertIn("00713:WEEKLY_DCA_3X", keys)
        self.assertIn("00878:WEEKLY_DCA_3X", keys)

        # Staying below -8% / -10% next day must NOT spam DD52W again
        snaps_flat = {
            "00713": make_snap(price=51.8, prev_close=52.0, ma20_p=55.0, ma60=57.0, dd_52w_pct=-8.6, prev_dd_52w_pct=-8.4),
            "00878": make_snap(price=20.9, prev_close=21.0, ma20_p=22.0, ma60=23.0, dd_52w_pct=-10.5, prev_dd_52w_pct=-10.2),
        }
        alerts_flat = mp.evaluate_custom_tw_strategies(cfg, snaps_flat, {}, total_twd=1_000_000, is_friday=False, weekday=1)
        self.assertFalse(any("DD52W_" in a["key_suffix"] for a in alerts_flat))

        # Macro Gate must guard 00713/00878 DD52W buys when DAA red or VIX panic active
        gated = mp.apply_macro_gates(alerts, daa_canary={"bad": 2}, vix_term={"panic_brake": True, "ratio": 1.09})
        buy_gated, _ = mp.classify_alerts(gated)
        self.assertEqual(buy_gated, [])

    def test_00713_00878_nhi_cap_blocks_all_buys_and_deep_discount(self):
        """When 00713/00878 hits NHI 2.11% safe-lot cap, ALL target/DD52W/deep-discount buys MUST be blocked."""
        cfg = make_synthetic_cfg()
        cfg["custom_strategies"]["00713"]["held_lots"] = 10  # == nhi_safe_max_lots (10)
        cfg["custom_strategies"]["00878"]["held_lots"] = 20  # == nhi_safe_max_lots (20)
        snaps = {
            "00713": make_snap(price=44.0, prev_close=46.0, ma20_p=50.0, ma60=52.0, rsi14=28.0, dd_52w_pct=-10.5, prev_dd_52w_pct=-9.0),
            "00878": make_snap(price=17.5, prev_close=18.2, ma20_p=20.0, ma60=21.0, rsi14=29.0, dd_52w_pct=-8.5, prev_dd_52w_pct=-7.0),
        }
        twse_nav = {
            "00713": {"market_price": 44.0, "est_nav": 44.5, "premium_pct": -1.12},
            "00878": {"market_price": 17.5, "est_nav": 17.8, "premium_pct": -1.69},
        }
        alerts = mp.evaluate_custom_tw_strategies(cfg, snaps, twse_nav, total_twd=1_000_000, is_friday=False, weekday=0)
        buy_hits, max_prio = mp.classify_alerts(alerts)
        self.assertEqual(buy_hits, [])
        self.assertLess(max_prio, 5)
        self.assertTrue(any(":NHI_CAPPED" in a["key_suffix"] and a.get("blocked") for a in alerts))
        self.assertFalse(any("DEEP_DISCOUNT" in a["key_suffix"] for a in alerts))
        self.assertFalse(any("WEEKLY_DCA_" in a["key_suffix"] for a in alerts))

    def test_00685l_trailing_stop_lets_winners_run_and_exits_on_12pct_peak_drop(self):
        """00685L upgraded exit: winners are NOT cut prematurely at MA20/BB_UP/25d,
        exit cleanly on -12% pullback from post-entry peak, and complete at 60 trading days.
        """
        cfg = make_synthetic_cfg()
        cfg["custom_strategies"]["00685L"]["entry_cost"] = 80.0
        cfg["custom_strategies"]["00685L"]["entry_date"] = "2026-10-01"
        cfg["custom_strategies"]["00685L"]["trailing_stop_from_peak_pct"] = -12.0
        cfg["custom_strategies"]["00685L"]["dead_money_stop_days"] = 25
        cfg["custom_strategies"]["00685L"]["wave_hold_trading_days"] = 60

        dates_26 = [f"2026-10-{d:02d}" for d in range(2, 28)]
        # Peak reached 110.0, now at 100.0 (+25% gain, -9.1% from peak, above MA20 & 0050 above BB_UP) -> MUST stay in!
        dh_hold = [(d, 110.0 if i == 20 else 95.0) for i, d in enumerate(dates_26)]
        snaps_hold = {
            "0050": make_snap(price=120.0, bb_up_p=115.0),
            "00685L": make_snap(price=100.0, ma20_p=90.0, date=dates_26[-1], dates=dates_26, date_highs=dh_hold),
        }
        alerts_hold = mp.evaluate_custom_tw_strategies(cfg, snaps_hold, {}, total_twd=1_000_000, is_friday=False)
        self.assertFalse(any(k in a["key_suffix"] for a in alerts_hold for k in ("TRAILING_STOP", "TIME_STOP", "TP1_", "TP2_")))

        # Pullback to 96.0 (-12.7% from 110.0 peak, still +20% profit) -> triggers TRAILING_STOP at level=5 (never macro-blocked!)
        snaps_trail = {
            "0050": make_snap(price=110.0, bb_up_p=115.0),
            "00685L": make_snap(price=96.0, ma20_p=90.0, date=dates_26[-1], dates=dates_26, date_highs=dh_hold),
        }
        alerts_trail = mp.evaluate_custom_tw_strategies(cfg, snaps_trail, {}, total_twd=1_000_000, is_friday=False)
        gated_trail = mp.apply_macro_gates(alerts_trail, daa_canary={"bad": 2}, vix_term={"panic_brake": True, "ratio": 1.15})
        self.assertTrue(any(a["key_suffix"] == "00685L:TRAILING_STOP" and a["level"] == 5 and not a.get("blocked") for a in gated_trail))

        # 60 trading days elapsed while still trending -> triggers WAVE_60D_EXIT
        dates_60 = [f"2026-10-{d:02d}" for d in range(2, 32)] + [f"2026-11-{d:02d}" for d in range(1, 31)]
        dh_60 = [(d, 102.0) for d in dates_60]
        snaps_60 = {
            "0050": make_snap(price=110.0, bb_up_p=115.0),
            "00685L": make_snap(price=100.0, ma20_p=95.0, date=dates_60[-1], dates=dates_60, date_highs=dh_60),
        }
        alerts_60 = mp.evaluate_custom_tw_strategies(cfg, snaps_60, {}, total_twd=1_000_000, is_friday=False)
        self.assertTrue(any(a["key_suffix"] == "00685L:WAVE_60D_EXIT" and a["level"] == 5 for a in alerts_60))

    def test_zero_leak_public_repo_hygiene(self):
        """Ensure public repo never tracks portfolio.json or embeds hardcoded ntfy topics or API keys."""
        gitignore_path = os.path.join(REPO_ROOT, ".gitignore")
        with open(gitignore_path, "r", encoding="utf-8") as f:
            gi = f.read()
        self.assertIn("portfolio.json", gi)

        secret_patterns = [
            re.compile(r"sk-ant-[A-Za-z0-9_-]{10,}"),
            re.compile(r"AIza[0-9A-Za-z_-]{20,}"),
            re.compile(r"https://ntfy\.sh/[A-Za-z0-9_-]{8,}"),
        ]
        for rel in ("monitor_portfolio.py", "adversarial_review.py", "tests/test_strategies.py"):
            full = os.path.join(REPO_ROOT, rel)
            with open(full, "r", encoding="utf-8") as f:
                txt = f.read()
            for pat in secret_patterns:
                self.assertIsNone(pat.search(txt), f"Potential secret leaked in {rel}: {pat.pattern}")


if __name__ == "__main__":
    unittest.main()

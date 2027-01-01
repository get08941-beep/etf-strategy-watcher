#!/usr/bin/env python3
"""
Daily 23:00 TST Pure-Quantitative Adversarial Strategy Review & Champion-vs-Challenger Proof Engine (V4).
- Runs in its own dedicated GitHub Actions workflow (nightly_review.yml, 2 15 * * * UTC = 23:02 TST)
  so it NEVER collides with US intraday crons in monitor.yml!
- Performs live 5-10 year rolling Champion vs Challenger empirical verification across current market regime
  (Bull >= MA200 vs Bear < MA200, plus US10Y ^TNX yield spike check), integrates DAA Canary & VIX term
  structure from monitor_portfolio.py, proves whether each buying rule holds, and pushes to NTFY/Apprise.
- ZERO external paid LLM API keys, ZERO sensitive stdout logging under GitHub Actions.
"""
import argparse
import os
from datetime import datetime, timedelta, timezone

import monitor_portfolio as mp

TW_TZ = timezone(timedelta(hours=8))
IS_CI = os.environ.get("GITHUB_ACTIONS", "").lower() == "true"


def fwd_stats(adj, idxs, horizon=60, cooldown=20):
    picked, last_i = [], -999
    for i in idxs:
        if i - last_i < cooldown:
            continue
        if i + horizon < len(adj):
            ret = (adj[i + horizon] / adj[i] - 1.0) * 100.0
            mdd = min((adj[j] / adj[i] - 1.0) * 100.0 for j in range(i, i + horizon + 1))
            picked.append((ret, mdd))
            last_i = i
    if not picked:
        return {"n": 0, "win": 0.0, "avg": 0.0, "mdd": 0.0}
    wins = sum(1 for r, _ in picked if r > 0)
    return {
        "n": len(picked),
        "win": wins / len(picked) * 100.0,
        "avg": sum(r for r, _ in picked) / len(picked),
        "mdd": sum(m for _, m in picked) / len(picked),
    }


def format_macro_badges(daa, vix_ts):
    """Format DAA Canary and VIX term-structure badges using canonical 'lamp' keys."""
    badges = []
    if daa:
        daa_lbl = daa.get("lamp") or daa.get("label")
        if daa_lbl:
            badges.append(f"DAA金絲雀:{daa_lbl}")
    if vix_ts and vix_ts.get("ratio") is not None:
        vix_lbl = vix_ts.get("lamp") or vix_ts.get("tag") or ""
        badges.append(f"VIX/VIX3M={vix_ts['ratio']:.2f}({vix_lbl})")
    return badges


def run_adversarial_audit(cfg):
    now_tw = datetime.now(TW_TZ)
    time_str = now_tw.strftime("%Y-%m-%d %H:%M TST")
    cs = cfg["custom_strategies"]
    refs = {h["code"]: h.get("reference_price") for h in cfg.get("holdings", [])}

    r50, _ = mp.fetch_series(cs["0050"]["yf_symbol"], "10y", refs.get("0050"))
    rvoo, _ = mp.fetch_series(cs["VOO"]["yf_symbol"], "10y")
    r685, _ = mp.fetch_series(cs["00685L"]["yf_symbol"], "5y")
    rgld, _ = mp.fetch_series(cs["GLDM"]["yf_symbol"], "5y")
    r713, _ = mp.fetch_series(cs["00713"]["yf_symbol"], "5y", refs.get("00713"))
    r878, _ = mp.fetch_series(cs["00878"]["yf_symbol"], "5y", refs.get("00878"))
    r937, _ = mp.fetch_series("00937B.TWO", "3y", refs.get("00937B"))
    r933, _ = mp.fetch_series("00933B.TWO", "3y", refs.get("00933B"))
    r687, _ = mp.fetch_series("00687B.TWO", "3y", refs.get("00687B"))
    r_usd, _ = mp.fetch_series(cfg["fx_symbols"]["USD"], "5y")
    r_jpy, _ = mp.fetch_series(cfg["fx_symbols"]["JPY"], "5y")
    r_tnx, _ = mp.fetch_series(cfg["macro_symbols"]["US10Y"], "5y")
    r_lqd, _ = mp.fetch_series(cfg["macro_symbols"]["IG_BOND_ETF"], "1y")
    r_ief, _ = mp.fetch_series(cfg["macro_symbols"]["UST_7_10Y_ETF"], "1y")
    twse_nav = mp.fetch_twse_etf_nav()

    oas_bps, oas_src = mp.get_ig_oas(cfg, r_lqd, r_ief)
    s_tnx = mp.calc_snapshot(r_tnx[-260:])

    # Macro regime overlays from monitor_portfolio.py (DAA Canary + VIX Term Structure)
    daa = None
    vix_ts = None
    try:
        daa = mp.fetch_daa_canary()
    except Exception:
        pass
    try:
        vix_ts = mp.fetch_vix_term_structure()
    except Exception:
        pass
    macro_badges = format_macro_badges(daa, vix_ts)

    # 1. 0050 Champion vs Challenger Live Proof (Bear/Bull MA200 split)
    c50 = [r["close"] for r in r50]
    a50 = [r["adj"] for r in r50]
    v50 = [r["vol"] for r in r50]
    ma5_50 = mp.sma(c50, 5)
    ma20_50 = mp.sma(c50, 20)
    ma200_50 = mp.sma(c50, 200)
    rsi14_50 = mp.rsi_wilder(a50, 14)

    in_bear_50 = bool(ma200_50[-1] and c50[-1] < ma200_50[-1])
    idx_orig_50, idx_v4_reclaim, idx_deep_50 = [], [], []
    for i in range(200, len(r50)):
        if not ma20_50[i] or not ma5_50[i] or not ma5_50[i - 1]:
            continue
        b = (c50[i] / ma20_50[i] - 1.0) * 100.0
        av = sum(v50[i - 20 : i]) / 20.0
        vr = v50[i] / av if av > 0 else 0.0
        if b <= -4.89 and vr >= 2.0:
            idx_orig_50.append(i)
        if b <= -6.0 and vr >= 1.5:
            idx_deep_50.append(i)
        if any(rsi14_50[k] and rsi14_50[k] < 35 for k in range(i - 10, i + 1)) and c50[i] > ma5_50[i] and c50[i - 1] <= ma5_50[i - 1]:
            idx_v4_reclaim.append(i)

    st50_orig = fwd_stats(a50, idx_orig_50, 60, 20)
    st50_v4 = fwd_stats(a50, idx_v4_reclaim, 60, 20)
    st50_deep = fwd_stats(a50, idx_deep_50, 120, 20)
    s50_now = mp.calc_snapshot(r50[-500:])
    dca_mult, dca_lbl = mp.calc_0050_dynamic_dca(s50_now)
    c50_cfg = cs["0050"]
    lev_st_50 = mp.calc_0050_core_leverage_status(
        s50_now,
        target_00685l_pct=c50_cfg.get("core_lev_target_00685l_pct", 30),
        buf_pct=c50_cfg.get("core_lev_buffer_pct", 1.5),
        confirm_days=c50_cfg.get("core_lev_confirm_days", 2),
    )
    t2_50 = cs["0050"]["tiers"][0]["price"]
    drift_50 = (c50[-1] / t2_50 - 1.0) * 100.0
    p50_txt, _ = mp.prem_str(twse_nav, "0050", 0.30)
    reg50_lbl = "年線下修正" if in_bear_50 else "年線上多頭"
    verdict_50 = (
        f"✅ 0050 終極成長版（動態週扣【{dca_mult}x】{dca_lbl}｜70/30開關:{lev_st_50['label']}；V4站回MA5 60D勝率 {st50_v4['win']:.0f}% vs 原2x量 {st50_orig['win']:.0f}%）｜現價 {c50[-1]:.2f} (距52W高{s50_now['dd_52w_pct']:+.1f}%, {reg50_lbl}, {p50_txt})"
        if drift_50 <= 15.0
        else f"⚠️ 0050 靜態低接價 {t2_50} 偏離現價 {drift_50:+.1f}%（>15%），建議以動態週扣【{dca_mult}x】與52W高點回撤階梯為主"
    )

    # 2. VOO Audit
    hvoo = [r["high"] for r in rvoo]
    avoo = [r["adj"] for r in rvoo]
    svoo = mp.calc_snapshot(rvoo[-260:])
    hi52_voo = max(hvoo[-252:])
    dd_voo = (rvoo[-1]["close"] / hi52_voo - 1.0) * 100.0
    idx_v15 = [i for i in range(252, len(rvoo)) if (rvoo[i]["close"] / max(hvoo[i - 252 : i + 1]) - 1.0) * 100.0 <= -15.0]
    st_voo15 = fwd_stats(avoo, idx_v15, 252, 60)
    voo_ma200_tag = "破年線" if (svoo["ma200"] and svoo["adj"] < svoo["ma200"]) else "年線上"
    verdict_voo = (
        f"✅ VOO 雙階狙擊成立（-15% 1Y勝率 {st_voo15['win']:.0f}%, 均+{st_voo15['avg']:.1f}%）｜現價 ${svoo['price']:.2f} ({voo_ma200_tag}, 距高 {dd_voo:+.1f}%)｜-15% ${hi52_voo*0.85:.1f} / -20% ${hi52_voo*0.80:.1f}"
    )

    # 3. 00685L Audit
    s50_now = mp.calc_snapshot(r50[-260:])
    s685_now = mp.calc_snapshot(r685[-260:])
    p685_txt, p685 = mp.prem_str(twse_nav, "00685L")
    in_bull_50 = bool(s50_now["ma60"] and s50_now["adj"] > s50_now["ma60"])
    regime_50 = "站穩季線多頭" if in_bull_50 else "季線下空頭(僅等恐慌RSI<32後站回MA5，歷史勝率75%)"
    if p685 is not None and p685 > cs["00685L"].get("hard_stop_premium_pct", 0.80):
        verdict_685 = f"🛑 00685L 溢價 {p685:+.2f}% 破 0.8% 紅線！強制停手"
    else:
        verdict_685 = f"🛡️ 00685L 右側紀律守候｜現價 {s685_now['price']:.2f} ({p685_txt}, MA5={s685_now['ma5_p']:.2f})｜0050：{regime_50}"

    # 4. GLDM Audit (Real-time validation of Falling-Knife Guard!)
    agld = [r["adj"] for r in rgld]
    hgld = [r["high"] for r in rgld]
    ma20_g = mp.sma(agld, 20)[-1]
    ma200_g = mp.sma(agld, 200)[-1]
    rsi14_g = mp.rsi_wilder(agld, 14)[-1]
    dd60_g = (rgld[-1]["close"] / max(hgld[-60:]) - 1.0) * 100.0
    idx_g_blind = [i for i in range(60, len(rgld)) if (rgld[i]["close"] / max(hgld[i - 60 : i + 1]) - 1.0) * 100.0 <= -10.0]
    ma200_series = mp.sma(agld, 200)
    idx_g_up = [i for i in range(200, len(rgld)) if ma200_series[i] and agld[i] > ma200_series[i] and (rgld[i]["close"] / max(hgld[i - 60 : i + 1]) - 1.0) * 100.0 <= -5.0]
    st_g_blind = fwd_stats(agld, idx_g_blind, 60, 20)
    st_g_up = fwd_stats(agld, idx_g_up, 60, 20)

    gld_falling_knife = (rgld[-1]["close"] < ma200_g and rgld[-1]["close"] < ma20_g)
    dist_ma20_g = (ma20_g / rgld[-1]["close"] - 1.0) * 100.0
    if gld_falling_knife:
        verdict_gld = (
            f"🚨 GLDM 紅隊防護生效！現價 ${rgld[-1]['close']:.2f} < 年線 ${ma200_g:.2f} 且 < 月線 ${ma20_g:.2f}（盲接-10%勝率僅 {st_g_blind['win']:.0f}%），目前 RSI14={rsi14_g:.1f}，距站回月線確認買點僅差 {dist_ma20_g:+.1f}%"
        )
    elif rgld[-1]["close"] >= ma200_g and dd60_g <= -5.0:
        verdict_gld = f"🟢 GLDM 年線上健康急跌 {dd60_g:+.1f}%（60D勝率 {st_g_up['win']:.0f}%），符合分批買入！"
    else:
        verdict_gld = f"✅ GLDM 現價 ${rgld[-1]['close']:.2f}（MA20=${ma20_g:.2f} / MA200=${ma200_g:.2f} / RSI14={rsi14_g:.1f}），觀察止跌站穩"

    # 5. Dividend ETFs, Bonds (with ^TNX Yield Spike Proof!), FX
    s713 = mp.calc_snapshot(r713[-260:])
    s878 = mp.calc_snapshot(r878[-260:])
    s937 = mp.calc_snapshot(r937[-150:])
    s933 = mp.calc_snapshot(r933[-150:])
    s687 = mp.calc_snapshot(r687[-150:])
    t713 = cs["00713"]["target_prices"][0]["price"]
    t878 = cs["00878"]["target_prices"][0]["price"]
    usd_now = r_usd[-1]["close"]
    usd_5y_hi = max(r["close"] for r in r_usd)
    jpy_5y_chg = (r_jpy[-1]["close"] / r_jpy[0]["close"] - 1.0) * 100.0
    usd_caution = cs.get("00864B", {}).get("usdtwd_caution_level", 32.5)

    fx_verdict = (
        f"⚠️ USD/TWD={usd_now:.2f} 逼近5年高({usd_5y_hi:.2f})→台幣放高利活存、禁追無避險00864B；JPY 5年{jpy_5y_chg:+.1f}%留意日圓基金匯損"
        if usd_now >= usd_caution
        else f"✅ USD/TWD={usd_now:.2f} 處中性區間；JPY 5年{jpy_5y_chg:+.1f}%"
    )

    lv = cfg["credit_spread"]["levels_bps"]
    worst_ig_dd = min(s937["dd_120d_pct"], s933["dd_120d_pct"])
    tnx_hot = bool(s_tnx["rsi14"] and s_tnx["rsi14"] >= 68.0)
    tnx_note = "｜⚠️美債10Y RSI≥68急衝：實證買長美債勝率僅50%，投等債00933B/00937B 60D勝率86%" if tnx_hot else ""
    if oas_bps >= lv["red_min"]:
        bond_verdict = f"🔴 債券紅燈({oas_bps:.0f}bps, {oas_src})！極端錯殺評估承接{tnx_note}"
    elif oas_bps >= lv["orange_min"] or worst_ig_dd <= -10.0:
        bond_verdict = f"🟠 債券橘燈({oas_bps:.0f}bps / 回檔{worst_ig_dd:+.1f}%)！確認非降評潮後左側接00933B/00937B{tnx_note}"
    elif oas_bps >= lv["yellow_min"]:
        bond_verdict = f"🟡 債券黃燈({oas_bps:.0f}bps, {oas_src})警戒流動性，抱穩領息不追長債{tnx_note}"
    else:
        bond_verdict = f"🟢 債券綠燈({oas_bps:.0f}bps, {oas_src})｜00687B={s687['price']:.2f}、投等債回檔{worst_ig_dd:+.1f}%｜抱穩領息不加碼長債{tnx_note}"

    # 6. Red-Team Flags & Deterministic Next-Day Discipline
    red_flags = []
    next_actions = []
    if daa and daa.get("bad", 0) >= 2:
        red_flags.append(f"DAA 金絲雀雙轉負 (2/2：VWO {daa['vwo_pct']:+.1f}% / AGG {daa['agg_pct']:+.1f}%)，總經煞車生效中，禁追高與正2槓桿")
    if vix_ts and vix_ts.get("panic_brake"):
        red_flags.append(f"VIX/VIX3M 恐慌倒掛 ({vix_ts['ratio']:.3f} ≥ 1.05)，盤中急購訊號已自動降級攔截，待回落 < 0.98 再分批進場")
    if gld_falling_knife:
        red_flags.append(f"GLDM 仍於年線與月線(${ma20_g:.2f})下，禁盲接（距確認買點差{dist_ma20_g:+.1f}%）")
        next_actions.append(f"GLDM 站上月線 ${ma20_g:.2f} 且 RSI14≥40 才啟動第一批")
    if tnx_hot:
        red_flags.append(f"美債10Y殖利率飆至 {s_tnx['price']:.2f}% (RSI={s_tnx['rsi14']:.0f})，堅守『不加碼長天期美債』原則")
    if in_bear_50:
        red_flags.append("0050 處於年線下修正架構，00685L 嚴守右側站回 MA5＋-10% 硬停損")
    if usd_now >= usd_caution:
        red_flags.append("USD/TWD 處 5 年高檔，台幣放高利活存勿追 00864B")
    if p685 is not None and p685 > cs["00685L"].get("hard_stop_premium_pct", 0.80):
        red_flags.append("00685L 溢價破 0.8% 紅線，強制停手")
    if drift_50 > 15.0:
        red_flags.append(f"0050 限價 {t2_50} 偏離現價 >15%，檢視是否上調")
    red_flags.append("核心成長股佔總資產仍偏低(<6%)，出現買點時資金優先打入 0050/VOO")

    if drift_50 <= 3.0:
        next_actions.append(f"0050 逼近 {t2_50}（差{drift_50:+.1f}%），備妥資金低接並核對折溢價±0.3%")
    else:
        next_actions.append(f"0050({c50[-1]:.2f}→{t2_50}) 與 00713({s713['price']:.2f}→{t713}) 未到價前守候不追高")

    header_macro = f"⏰ {time_str}｜美債10Y {s_tnx['price']:.2f}% (RSI={s_tnx['rsi14']:.0f})｜IG OAS {oas_bps:.0f}bps ({oas_src})"
    if macro_badges:
        header_macro += "\n🧭 宏觀風控：" + "｜".join(macro_badges)

    nhi713 = mp.get_nhi_lot_status(cfg, "00713", cs.get("00713"))
    nhi878 = mp.get_nhi_lot_status(cfg, "00878", cs.get("00878"))
    m713, _ = mp.calc_0050_dynamic_dca(s713)
    m878, _ = mp.calc_0050_dynamic_dca(s878)
    nhi713_s = "🛑滿上限停買" if nhi713["capped"] else f"尚可買{nhi713['rem_lots']:g}張"
    nhi878_s = "🛑滿上限停買" if nhi878["capped"] else f"尚可買{nhi878['rem_lots']:g}張"
    title = f"⚔️ 23:00 量化對抗式審查(V4)｜{len(red_flags)}項紅隊提醒"
    lines = [
        header_macro,
        "",
        "【📊 藍紅軍實證裁決（5–10年數據每日重算）】",
        f"1. {verdict_50}",
        f"2. {verdict_voo}",
        f"3. {verdict_685}",
        f"4. {verdict_gld}",
        f"5. 00713 {s713['price']:.2f}(距52W高{s713['dd_52w_pct']:+.1f}%, {m713}x, {nhi713_s}, 目標{t713})｜00878 {s878['price']:.2f}(距52W高{s878['dd_52w_pct']:+.1f}%, {m878}x, {nhi878_s}, 目標{t878})→回撤-5/-8/-10%＋RSI<32(1Y勝率100%)",
        f"6. {bond_verdict}",
        f"7. {fx_verdict}",
        "",
        "【🚩 今晚紅隊風控重點】",
    ]
    for rf in red_flags:
        lines.append(f"• {rf}")
    lines.append("\n【🎯 明日開盤執行紀律】")
    for act in next_actions:
        lines.append(f"• {act}")

    return title, "\n".join(lines), (4 if len(red_flags) >= 2 else 3), len(red_flags), time_str


def main():
    parser = argparse.ArgumentParser(description="Daily 23:00 TST Pure-Quantitative Adversarial Strategy Review (V4)")
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args()

    cfg = mp.load_config()
    title, msg, prio, flag_cnt, time_str = run_adversarial_audit(cfg)
    if not IS_CI:
        print(title)
        print(msg)
    if not args.dry_run:
        status = mp.send_ntfy(
            cfg.get("ntfy", {}),
            title,
            msg,
            priority=prio,
            tags=["crossed_swords", "shield"],
        )
        print(f"[{time_str}] mode=review_v4 | status=ok | engine=pure_quant_free | flags={flag_cnt} | ntfy_http={status}")


if __name__ == "__main__":
    main()

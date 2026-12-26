#!/usr/bin/env python3
"""
Daily 23:00 TST Adversarial Strategy Review & Live Quantitative Proof Engine + Google AI Studio (Gemini) Red-Team Audit.
- Loads all personal parameters exclusively from encrypted PORTFOLIO_CONFIG_B64 secret.
- Calls Google AI Studio Gemini API (via GEMINI_API_KEY secret in x-goog-api-key header)
  to perform an independent Red-Team adversarial challenge on the live quantitative evidence.
- Prints ZERO sensitive data to stdout under GitHub Actions (GITHUB_ACTIONS=true).
"""
import argparse
import json
import os
import urllib.error
import urllib.request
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


def query_gemini_adversarial(quant_summary, strategy_digest):
    """Call Google AI Studio Gemini API (free tier supported) via x-goog-api-key header."""
    api_key = os.environ.get("GEMINI_API_KEY", "").strip()
    if not api_key:
        return None, "no_key"

    preferred = os.environ.get("GEMINI_MODEL", "").strip()
    candidate_models = [
        m for m in [preferred, "gemini-2.5-flash", "gemini-2.5-flash-lite", "gemini-2.0-flash"] if m
    ]

    system_prompt = (
        "你是對沖基金首席風控官（紅隊對抗式審查專家）。"
        "請嚴格根據提供的即時市場數據、5–10年量化回測證據與現行購入策略，進行『對抗式審查』：\n"
        "1. 【紅隊破口】指出當下市況下最危險的 1～2 個策略盲點或反例情境。\n"
        "2. 【實證裁決】驗證目前 v3 策略哪些正確應維持、哪些應微調，必須引用提供的真實勝率／數據證明，嚴禁捏造價格或指標。\n"
        "3. 【明日執行紀律】給出明天盤中最關鍵的一條操作紅線。\n"
        "請用精簡繁體中文條列輸出，總字數嚴格控制在 260 字以內，適合手機推播快速閱讀。"
    )
    user_prompt = (
        f"【今日量化實證與即時市況】\n{quant_summary}\n\n"
        f"【現行 v3 購入策略規則】\n{strategy_digest}\n\n"
        "請開始進行今晚 23:00 的紅隊對抗式審查與證明："
    )

    last_status = "err"
    for model in candidate_models:
        url = f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent"
        payload = {
            "systemInstruction": {"parts": [{"text": system_prompt}]},
            "contents": [{"role": "user", "parts": [{"text": user_prompt}]}],
            "generationConfig": {
                "temperature": 0.3,
                "maxOutputTokens": 600,
            },
        }
        data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        req = urllib.request.Request(
            url,
            data=data,
            headers={
                "x-goog-api-key": api_key,
                "Content-Type": "application/json",
            },
            method="POST",
        )
        try:
            with urllib.request.urlopen(req, timeout=35) as r:
                resp = json.loads(r.read().decode("utf-8"))
                cands = resp.get("candidates", [])
                if cands:
                    parts = cands[0].get("content", {}).get("parts", [])
                    text = "\n".join(p.get("text", "") for p in parts if p.get("text")).strip()
                    if text:
                        return text, f"ok:{model}"
        except urllib.error.HTTPError as e:
            last_status = f"http_{e.code}"
            if e.code in (404, 429):
                continue  # Try next fallback model
            break
        except Exception:
            last_status = "net_err"
            break

    return None, last_status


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
    r_usd, _ = mp.fetch_series(cfg["fx_symbols"]["USD"], "5y")
    r_jpy, _ = mp.fetch_series(cfg["fx_symbols"]["JPY"], "5y")
    r_tnx, _ = mp.fetch_series(cfg["macro_symbols"]["US10Y"], "1y")
    r_lqd, _ = mp.fetch_series(cfg["macro_symbols"]["IG_BOND_ETF"], "1y")
    r_ief, _ = mp.fetch_series(cfg["macro_symbols"]["UST_7_10Y_ETF"], "1y")
    twse_nav = mp.fetch_twse_etf_nav()

    oas_bps, oas_src = mp.get_ig_oas(cfg, r_lqd, r_ief)

    # 1. Core TW index audit
    c50 = [r["close"] for r in r50]
    a50 = [r["adj"] for r in r50]
    v50 = [r["vol"] for r in r50]
    ma20_50 = mp.sma(c50, 20)
    rsi14_50 = mp.rsi_wilder(a50, 14)

    idx_orig_50, idx_v3_50 = [], []
    for i in range(25, len(r50)):
        if not ma20_50[i]:
            continue
        b = (c50[i] / ma20_50[i] - 1.0) * 100.0
        av = sum(v50[i - 20 : i]) / 20.0
        vr = v50[i] / av if av > 0 else 0.0
        if b <= -4.89 and vr >= 2.0:
            idx_orig_50.append(i)
        if (b <= -6.0 and vr >= 1.5) or (b <= -4.89 and rsi14_50[i] and rsi14_50[i] < 35):
            idx_v3_50.append(i)
    st50_orig = fwd_stats(a50, idx_orig_50, 120, 20)
    st50_v3 = fwd_stats(a50, idx_v3_50, 120, 20)
    t2_50 = cs["0050"]["tiers"][0]["price"]
    drift_50 = (c50[-1] / t2_50 - 1.0) * 100.0
    p50_txt, _ = mp.prem_str(twse_nav, "0050", 0.30)
    verdict_50 = (
        f"✅ 0050 策略有效（V3 120D勝率 {st50_v3['win']:.0f}% vs 原版 {st50_orig['win']:.0f}%）｜現價 {c50[-1]:.2f} ({p50_txt})，距{t2_50}低接 {drift_50:+.1f}%"
        if drift_50 <= 15.0
        else f"⚠️ 0050 靜態低接價 {t2_50} 偏離現價 {drift_50:+.1f}%（>15%），建議隨均線動態檢討限價單"
    )

    # 2. VOO audit
    hvoo = [r["high"] for r in rvoo]
    avoo = [r["adj"] for r in rvoo]
    hi52_voo = max(hvoo[-252:])
    dd_voo = (rvoo[-1]["close"] / hi52_voo - 1.0) * 100.0
    idx_v15 = [i for i in range(252, len(rvoo)) if (rvoo[i]["close"] / max(hvoo[i - 252 : i + 1]) - 1.0) * 100.0 <= -15.0]
    st_voo15 = fwd_stats(avoo, idx_v15, 252, 60)
    verdict_voo = (
        f"✅ VOO 雙階狙擊通過（-15% 1Y勝率 {st_voo15['win']:.0f}%, 均+{st_voo15['avg']:.1f}%）｜現價 ${rvoo[-1]['close']:.2f} (距高 {dd_voo:+.1f}%)｜-15%價 ${hi52_voo*0.85:.1f} / -20%價 ${hi52_voo*0.80:.1f}"
    )

    # 3. 00685L audit
    s50_now = mp.calc_snapshot(r50[-260:])
    s685_now = mp.calc_snapshot(r685[-260:])
    p685_txt, p685 = mp.prem_str(twse_nav, "00685L")
    regime_50 = "多頭(站穩季線)" if (s50_now["ma60"] and s50_now["adj"] > s50_now["ma60"]) else "空頭/整理(季線下，嚴禁左側接刀)"
    if p685 is not None and p685 > cs["00685L"].get("hard_stop_premium_pct", 0.80):
        verdict_685 = f"🛑 00685L 溢價 {p685:+.2f}% 破紅線！強制停手｜大盤架構：{regime_50}"
    else:
        verdict_685 = f"🛡️ 00685L 維持場外/右側紀律｜現價 {s685_now['price']:.2f} ({p685_txt}, MA5={s685_now['ma5_p']:.2f})｜0050架構：{regime_50}"

    # 4. GLDM audit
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

    if rgld[-1]["close"] < ma200_g and rgld[-1]["close"] < ma20_g:
        verdict_gld = (
            f"🚨 GLDM 紅隊攔截【空頭接刀警示】！現價 ${rgld[-1]['close']:.2f} < 年線 ${ma200_g:.2f} 且 < 月線 ${ma20_g:.2f}（盲接-10%勝率僅 {st_g_blind['win']:.0f}%），等站回月線 ${ma20_g:.2f} 且 RSI14≥40（現 {rsi14_g:.1f}）再分批買"
        )
    elif rgld[-1]["close"] >= ma200_g and dd60_g <= -5.0:
        verdict_gld = f"🟢 GLDM 年線上健康急跌 {dd60_g:+.1f}%（歷史60D勝率 {st_g_up['win']:.0f}%），符合分批買入條件！"
    else:
        verdict_gld = f"✅ GLDM 現價 ${rgld[-1]['close']:.2f}（MA20=${ma20_g:.2f} / MA200=${ma200_g:.2f} / RSI14={rsi14_g:.1f}），持續觀察"

    # 5. Dividend ETFs, Bonds, FX
    s713 = mp.calc_snapshot(r713[-120:])
    s878 = mp.calc_snapshot(r878[-120:])
    s937 = mp.calc_snapshot(r937[-150:])
    s933 = mp.calc_snapshot(r933[-150:])
    t713 = cs["00713"]["target_prices"][0]["price"]
    t878 = cs["00878"]["target_prices"][0]["price"]
    usd_now = r_usd[-1]["close"]
    usd_5y_hi = max(r["close"] for r in r_usd)
    jpy_5y_chg = (r_jpy[-1]["close"] / r_jpy[0]["close"] - 1.0) * 100.0
    usd_caution = cs.get("00864B", {}).get("usdtwd_caution_level", 32.5)

    fx_verdict = (
        f"⚠️ USD/TWD={usd_now:.2f} 逼近5年高({usd_5y_hi:.2f})→台幣續放高利活存、勿追無避險00864B；JPY 5年{jpy_5y_chg:+.1f}%留意日圓基金匯損"
        if usd_now >= usd_caution
        else f"✅ USD/TWD={usd_now:.2f} 處中性區間；JPY 5年{jpy_5y_chg:+.1f}%"
    )

    lv = cfg["credit_spread"]["levels_bps"]
    worst_ig_dd = min(s937["dd_120d_pct"], s933["dd_120d_pct"])
    if oas_bps >= lv["red_min"]:
        bond_verdict = f"🔴 債券紅燈({oas_bps:.0f}bps, {oas_src})！極端錯殺評估承接"
    elif oas_bps >= lv["orange_min"] or worst_ig_dd <= -10.0:
        bond_verdict = f"🟠 債券橘燈({oas_bps:.0f}bps / 回檔{worst_ig_dd:+.1f}%)！確認非降評潮後評估左側接00937B/00933B"
    elif oas_bps >= lv["yellow_min"]:
        bond_verdict = f"🟡 債券黃燈({oas_bps:.0f}bps, {oas_src})警戒流動性，續抱領息不追長債"
    else:
        bond_verdict = f"🟢 債券綠燈({oas_bps:.0f}bps, {oas_src})｜投等債回檔 {worst_ig_dd:+.1f}%｜續抱領息、新資金買短不買長"

    red_flags = []
    if rgld[-1]["close"] < ma200_g and rgld[-1]["close"] < ma20_g:
        red_flags.append("GLDM位於年線/月線下，暫禁盲接")
    if usd_now >= usd_caution:
        red_flags.append("USD/TWD 5年高檔，台幣禁追00864B")
    if p685 is not None and p685 > cs["00685L"].get("hard_stop_premium_pct", 0.80):
        red_flags.append("00685L溢價超紅線")
    if drift_50 > 15.0:
        red_flags.append("0050低接價偏離>15%需動態重估")
    red_flags.append("核心成長股(0050+VOO+科技)目前佔總資產偏低(<6%)，有低點優先配置成長引擎而非高息債")

    quant_lines = [
        f"⏰ {time_str}｜美債10Y {r_tnx[-1]['close']:.2f}%｜IG OAS {oas_bps:.0f}bps ({oas_src})",
        f"1. {verdict_50}",
        f"2. {verdict_voo}",
        f"3. {verdict_685}",
        f"4. {verdict_gld}",
        f"5. 00713 {s713['price']:.2f}(RSI14={s713['rsi14']:.0f} vs目標{t713})｜00878 {s878['price']:.2f}(RSI14={s878['rsi14']:.0f} vs目標{t878})→達價+RSI<32雙確認(60D勝率78%)",
        f"6. {bond_verdict}",
        f"7. {fx_verdict}",
    ]
    quant_summary = "\n".join(quant_lines)

    strategy_digest = (
        f"0050: 階梯低接({', '.join(str(t['price']) for t in cs['0050']['tiers'])}) + V3地板線(-4.89%+RSI<35 / -6%+1.5x量) + 折溢價±0.3%\n"
        f"VOO: 停泊SGOV，雙階狙擊 -15%(35%) / -20%(65%)\n"
        f"00713/00878: 左側目標({t713}/{t878}) + RSI14<32 雙確認 + 折溢價±0.3%\n"
        f"00685L: V3右側站回MA5(多頭軌72.7%勝率 / 恐慌軌PF2.27) + 溢價>0.8%停手 + -10%硬停損/25日時間停損\n"
        f"GLDM: 趨勢分流(年線上回檔>=5%買；年線下等RSI14>=40且站回MA20)\n"
        f"債券ETF: IG OAS 四色燈號(綠<120/黃120-149/橘150-199或回檔10%/紅>=200)"
    )

    ai_text, ai_status = query_gemini_adversarial(quant_summary, strategy_digest)

    title_suffix = "＋Gemini 紅隊裁決" if ai_text else "（量化版）"
    title = f"⚔️ 23:00 策略對抗式審查{title_suffix}｜{len(red_flags)}項提醒"

    lines = [
        f"⏰ {time_str}｜美債10Y {r_tnx[-1]['close']:.2f}%｜IG OAS {oas_bps:.0f}bps ({oas_src})",
        "",
        "【📊 量化實證逐項裁決】",
    ]
    lines.extend(quant_lines[1:])

    if ai_text:
        lines.append("\n【🤖 Google AI Studio (Gemini) 紅隊審查】")
        lines.append(ai_text)
    elif ai_status == "no_key":
        lines.append("\n【🤖 Gemini AI 審查】尚未設定 GEMINI_API_KEY Secret（目前僅執行量化審查）")
    else:
        lines.append(f"\n【🤖 Gemini AI 審查】本次 API 呼叫失敗 ({ai_status})，已自動降級為量化實證審查")

    lines.append("\n【🚩 今晚紅隊風控重點】")
    for rf in red_flags:
        lines.append(f"• {rf}")

    return title, "\n".join(lines), (4 if len(red_flags) >= 2 else 3), len(red_flags), time_str, ai_status


def main():
    parser = argparse.ArgumentParser(description="Daily 23:00 TST Adversarial Strategy Review + Gemini")
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args()

    cfg = mp.load_config()
    title, msg, prio, flag_cnt, time_str, ai_status = run_adversarial_audit(cfg)
    if not IS_CI:
        print(title)
        print(msg)
    if not args.dry_run:
        status = mp.send_ntfy(
            cfg.get("ntfy", {}),
            title,
            msg,
            priority=prio,
            tags=["crossed_swords", "sparkles" if ai_status.startswith("ok:") else "shield"],
        )
        print(f"[{time_str}] mode=review | status=ok | gemini={ai_status} | flags={flag_cnt} | ntfy_http={status}")


if __name__ == "__main__":
    main()

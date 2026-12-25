"""완전 자립형 미국 OpEx 일일 공개 스냅샷 수집기 (GitHub Actions 전용).

- 개인 DB·매매장부·Noostella 핵심 소스에 일절 의존하지 않음 (`stdlib` + `yfinance`만 사용).
- 정예 48종목 (지수·섹터 ETF 6 + 메가·대형 21 + 중소형·고베타 유동성 상위 21).
- Yahoo 429 방어 3중 장치:
  1) 종목 간 0.8~1.2초 랜덤 지연
  2) 예외·429 시 8초→18초 백오프 재시도 (최대 2회)
  3) 연속 5종목 실패 시 조기 중단 (성공분 보존, 0건이면 latest.json 덮어쓰기 차단 + exit 1)
- 추가 API 0회로 이미 불러온 근월 주간(Weekly) 만기 스냅샷(`weekly_snapshot`)도 함께 저장.
"""

from __future__ import annotations

import argparse
from datetime import date, datetime, timedelta, timezone
import json
import logging
import math
from pathlib import Path
import random
import statistics
import sys
import time
from typing import Any
from zoneinfo import ZoneInfo

import yfinance as yf

logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s")
logger = logging.getLogger("opex_cloud_snapshot")

INDEX_TICKERS: tuple[str, ...] = ("QQQ", "IWM", "SPY", "SMH", "XBI", "XLF")
MEGA_LARGE_TICKERS: tuple[str, ...] = (
    "NVDA", "AAPL", "MSFT", "AMZN", "META", "GOOGL", "TSLA",
    "AMD", "AVGO", "MU", "TSM", "ORCL", "CRM", "ADBE",
    "NFLX", "JPM", "GS", "LLY", "GEV", "VRT", "CEG",
)
SMALL_MID_TICKERS: tuple[str, ...] = (
    "RKLB", "IONQ", "PLTR", "SOFI", "HOOD", "OKLO", "SMR",
    "ASTS", "AFRM", "HIMS", "UPST", "RDDT", "MSTR", "VKTX",
    "MARA", "RIOT", "JOBY", "ACHR", "SOUN", "COIN", "UUUU",
)
CLOUD_TICKERS: tuple[str, ...] = INDEX_TICKERS + MEGA_LARGE_TICKERS + SMALL_MID_TICKERS

DEFAULT_RISK_FREE_RATE = 0.043
MIN_TOTAL_OI_FULL_GEX = 30_000
MAX_ATM_SPREAD_PCT = 15.0
MIN_VALID_STRIKES = 12
OI_ZERO_POISON_RATIO = 0.50


def _et_today() -> date:
    return datetime.now(ZoneInfo("America/New_York")).date()


def _third_friday(year: int, month: int) -> date:
    first = date(year, month, 1)
    first_fri = first + timedelta(days=(4 - first.weekday()) % 7)
    return first_fri + timedelta(days=14)


def _next_monthly_opex(ref: date) -> dict[str, Any]:
    cand = _third_friday(ref.year, ref.month)
    if cand < ref:
        y, m = (ref.year + 1, 1) if ref.month == 12 else (ref.year, ref.month + 1)
        cand = _third_friday(y, m)
    return {
        "date": cand.isoformat(),
        "dte": max(0, (cand - ref).days),
        "expiry_type": "quad_witch" if cand.month in (3, 6, 9, 12) else "monthly",
        "title": f"{cand.month}월 {'네마녀의 날' if cand.month in (3, 6, 9, 12) else '월간 옵션만기 (OpEx)'}",
    }


def _norm_pdf(x: float) -> float:
    return math.exp(-0.5 * x * x) / math.sqrt(2.0 * math.pi)


def _bsm_d1_d2(s: float, k: float, t: float, r: float, sigma: float) -> tuple[float, float] | None:
    if s <= 0.0 or k <= 0.0 or t <= 0.0 or sigma <= 0.0:
        return None
    sq = math.sqrt(t)
    d1 = (math.log(s / k) + (r + 0.5 * sigma * sigma) * t) / (sigma * sq)
    return d1, d1 - sigma * sq


def _bsm_gamma(s: float, k: float, t: float, r: float, sigma: float) -> float:
    d = _bsm_d1_d2(s, k, t, r, sigma)
    if d is None:
        return 0.0
    return _norm_pdf(d[0]) / (s * sigma * math.sqrt(t))


def _bsm_vanna(s: float, k: float, t: float, r: float, sigma: float) -> float:
    d = _bsm_d1_d2(s, k, t, r, sigma)
    if d is None:
        return 0.0
    return -_norm_pdf(d[0]) * d[1] / sigma


def _bsm_charm(s: float, k: float, t: float, r: float, sigma: float) -> float:
    d = _bsm_d1_d2(s, k, t, r, sigma)
    if d is None:
        return 0.0
    sq = math.sqrt(t)
    return -_norm_pdf(d[0]) * (2.0 * r * t - d[1] * sigma * sq) / (2.0 * t * sigma * sq)


def _clean_num(val: Any, default: float = 0.0) -> float:
    if val is None or isinstance(val, bool):
        return default
    try:
        f = float(val)
        return f if math.isfinite(f) else default
    except (TypeError, ValueError):
        return default


def _impute_ivs(rows: list[dict[str, Any]], spot: float) -> tuple[list[dict[str, Any]], int]:
    atm_ivs = [r["iv"] for r in rows if 0.02 <= r["iv"] <= 3.0 and spot > 0 and 0.9 <= r["strike"] / spot <= 1.1]
    all_ivs = [r["iv"] for r in rows if 0.02 <= r["iv"] <= 3.0]
    fallback = statistics.median(atm_ivs) if atm_ivs else (statistics.median(all_ivs) if all_ivs else 0.35)
    imputed = 0
    out: list[dict[str, Any]] = []
    for r in rows:
        item = dict(r)
        if not (0.02 <= item["iv"] <= 3.0):
            item["iv"] = fallback
            imputed += 1
        out.append(item)
    return out, imputed


def _select_expiries(available: list[str], target_monthly: str, ref: date) -> list[str]:
    valid: list[tuple[date, str]] = []
    for e in sorted(set(available)):
        try:
            ed = date.fromisoformat(e)
        except ValueError:
            continue
        dte = (ed - ref).days
        if 0 <= dte <= 35:
            valid.append((ed, e))
    if not valid:
        return sorted(available)[:2]
    chosen: list[str] = []
    # 근월 1개 + 타깃 월간 OpEx + 차월 1개 (최대 3개 만기로 429 부담 최소화)
    for _, e in valid:
        if e not in chosen:
            chosen.append(e)
            break
    if target_monthly in available and target_monthly not in chosen:
        chosen.append(target_monthly)
    for _, e in valid:
        if e not in chosen:
            chosen.append(e)
        if len(chosen) >= 3:
            break
    return sorted(chosen)


def _compute_expiry_metrics(df_calls: Any, df_puts: Any, spot: float, dte: int, rfr: float) -> dict[str, Any]:
    t = max(dte, 1) / 365.0
    call_rows = [
        {
            "strike": _clean_num(row.get("strike")),
            "oi": max(0.0, _clean_num(row.get("openInterest"))),
            "iv": _clean_num(row.get("impliedVolatility")),
            "bid": max(0.0, _clean_num(row.get("bid"))),
            "ask": max(0.0, _clean_num(row.get("ask"))),
            "last": max(0.0, _clean_num(row.get("lastPrice"))),
        }
        for _, row in df_calls.iterrows()
    ]
    put_rows = [
        {
            "strike": _clean_num(row.get("strike")),
            "oi": max(0.0, _clean_num(row.get("openInterest"))),
            "iv": _clean_num(row.get("impliedVolatility")),
            "bid": max(0.0, _clean_num(row.get("bid"))),
            "ask": max(0.0, _clean_num(row.get("ask"))),
            "last": max(0.0, _clean_num(row.get("lastPrice"))),
        }
        for _, row in df_puts.iterrows()
    ]
    total_rows = len(call_rows) + len(put_rows)
    oi_zero = sum(1 for r in call_rows + put_rows if r["oi"] <= 0.0)
    oi_zero_ratio = round(oi_zero / max(total_rows, 1), 4)

    call_rows, imp_c = _impute_ivs(call_rows, spot)
    put_rows, imp_p = _impute_ivs(put_rows, spot)

    # ATM 스프레드 중앙값
    spreads: list[float] = []
    for r in call_rows + put_rows:
        if spot > 0 and 0.90 <= r["strike"] / spot <= 1.10 and r["ask"] > 0:
            mid = (r["bid"] + r["ask"]) / 2.0
            if mid > 0:
                spreads.append((r["ask"] - r["bid"]) / mid * 100.0)
    atm_spread_pct = round(statistics.median(spreads), 2) if spreads else None

    # ATM Straddle
    strikes_all = sorted({r["strike"] for r in call_rows if r["strike"] > 0})
    atm_straddle = None
    if strikes_all and spot > 0:
        atm_k = min(strikes_all, key=lambda k: abs(k - spot))
        cr = next((r for r in call_rows if r["strike"] == atm_k), None)
        pr = next((r for r in put_rows if r["strike"] == atm_k), None)
        if cr and pr:
            cm = (cr["bid"] + cr["ask"]) / 2.0 if cr["ask"] > 0 else cr["last"]
            pm = (pr["bid"] + pr["ask"]) / 2.0 if pr["ask"] > 0 else pr["last"]
            if cm > 0 and pm > 0:
                atm_straddle = round(cm + pm, 2)

    by_strike: dict[float, dict[str, float]] = {}
    total_call_oi = 0.0
    total_put_oi = 0.0
    net_gex = 0.0
    vanna_net = 0.0
    charm_net = 0.0

    for r in call_rows:
        k, oi, iv = r["strike"], r["oi"], r["iv"]
        if k <= 0:
            continue
        g = _bsm_gamma(spot, k, t, rfr, iv)
        va = _bsm_vanna(spot, k, t, rfr, iv)
        ch = _bsm_charm(spot, k, t, rfr, iv)
        gex = g * oi * 100.0 * spot * spot * 0.01
        total_call_oi += oi
        net_gex += gex
        vanna_net += va * oi * 100.0 * spot * 0.01
        charm_net += ch * oi * 100.0 * spot * 0.01
        cur = by_strike.setdefault(k, {"strike": k, "call_oi": 0.0, "put_oi": 0.0, "call_gamma": 0.0, "put_gamma": 0.0, "call_gex_usd": 0.0, "put_gex_usd": 0.0, "net_gex_usd": 0.0})
        cur["call_oi"] += oi
        cur["call_gamma"] = max(cur["call_gamma"], g)
        cur["call_gex_usd"] += gex
        cur["net_gex_usd"] += gex

    for r in put_rows:
        k, oi, iv = r["strike"], r["oi"], r["iv"]
        if k <= 0:
            continue
        g = _bsm_gamma(spot, k, t, rfr, iv)
        va = _bsm_vanna(spot, k, t, rfr, iv)
        ch = _bsm_charm(spot, k, t, rfr, iv)
        gex = -g * oi * 100.0 * spot * spot * 0.01
        total_put_oi += oi
        net_gex += gex
        vanna_net -= va * oi * 100.0 * spot * 0.01
        charm_net -= ch * oi * 100.0 * spot * 0.01
        cur = by_strike.setdefault(k, {"strike": k, "call_oi": 0.0, "put_oi": 0.0, "call_gamma": 0.0, "put_gamma": 0.0, "call_gex_usd": 0.0, "put_gex_usd": 0.0, "net_gex_usd": 0.0})
        cur["put_oi"] += oi
        cur["put_gamma"] = max(cur["put_gamma"], g)
        cur["put_gex_usd"] += gex
        cur["net_gex_usd"] += gex

    strike_rows = sorted(by_strike.values(), key=lambda x: x["strike"])
    valid_strikes = sum(1 for r in strike_rows if (r["call_oi"] + r["put_oi"]) > 0)
    return {
        "total_oi": int(round(total_call_oi + total_put_oi)),
        "total_call_oi": int(round(total_call_oi)),
        "total_put_oi": int(round(total_put_oi)),
        "atm_spread_pct": atm_spread_pct,
        "valid_strike_count": valid_strikes,
        "oi_zero_ratio": oi_zero_ratio,
        "net_gex_usd": round(net_gex, 2),
        "vanna_net": round(vanna_net, 2),
        "charm_net": round(charm_net, 2),
        "atm_straddle_usd": atm_straddle,
        "iv_imputed_count": imp_c + imp_p,
        "strike_rows": strike_rows,
    }


def _compute_walls(strike_rows: list[dict[str, Any]], spot: float, em_pct: float) -> tuple[float | None, float | None, float | None, float | None]:
    if spot <= 0 or not strike_rows:
        return None, None, None, None
    band_pct = max(0.12, min(0.35, 2.5 * (em_pct / 100.0)))
    lo, hi = spot * (1.0 - band_pct), spot * (1.0 + band_pct)
    c_oi_b = max(strike_rows, key=lambda r: r["call_oi"], default=None)
    p_oi_b = max(strike_rows, key=lambda r: r["put_oi"], default=None)
    c_oi_only = round(c_oi_b["strike"], 2) if c_oi_b and c_oi_b["call_oi"] > 0 else None
    p_oi_only = round(p_oi_b["strike"], 2) if p_oi_b and p_oi_b["put_oi"] > 0 else None

    c_cands = [r for r in strike_rows if spot * 0.99 <= r["strike"] <= hi] or [r for r in strike_rows if spot * 0.95 <= r["strike"] <= hi] or [r for r in strike_rows if lo <= r["strike"] <= hi]
    p_cands = [r for r in strike_rows if lo <= r["strike"] <= spot * 1.01] or [r for r in strike_rows if lo <= r["strike"] <= spot * 1.05] or [r for r in strike_rows if lo <= r["strike"] <= hi]

    cw = max((r for r in c_cands if r["call_oi"] > 0), key=lambda r: r["call_oi"] * r["call_gamma"], default=None)
    pw = max((r for r in p_cands if r["put_oi"] > 0), key=lambda r: r["put_oi"] * r["put_gamma"], default=None)
    return (
        round(cw["strike"], 2) if cw else None,
        round(pw["strike"], 2) if pw else None,
        c_oi_only,
        p_oi_only,
    )


def _compute_gamma_flip(strike_rows: list[dict[str, Any]], spot: float) -> float | None:
    band = [r for r in strike_rows if spot * 0.75 <= r["strike"] <= spot * 1.25]
    if len(band) < 2:
        return None
    cum = 0.0
    pts: list[tuple[float, float]] = []
    for r in band:
        cum += r["net_gex_usd"]
        pts.append((r["strike"], cum))
    crossings: list[float] = []
    seen_nonzero = False
    for i in range(1, len(pts)):
        k0, v0 = pts[i - 1]
        k1, v1 = pts[i]
        if v0 != 0.0:
            seen_nonzero = True
        if v0 == 0.0 and seen_nonzero:
            crossings.append(k0)
        elif (v0 < 0.0 < v1) or (v0 > 0.0 > v1):
            frac = abs(v0) / (abs(v0) + abs(v1))
            crossings.append(k0 + frac * (k1 - k0))
    if not crossings:
        return None
    return round(min(crossings, key=lambda k: abs(k - spot)), 2)


def _classify_regime(spot: float, net_gex: float, gamma_flip: float | None, liq_mode: str, proxy_regime: dict[str, str] | None) -> tuple[str, str, str]:
    if liq_mode != "FULL_GEX":
        if proxy_regime:
            return (
                proxy_regime.get("regime", "PROXY_ONLY"),
                f"{proxy_regime.get('regime_label_ko', '지수 대리')} (프록시)",
                proxy_regime.get("regime_tone", "neutral"),
            )
        return "PROXY_ONLY", "유동성 부족 · 프록시 모드", "neutral"
    if net_gex >= 0.0:
        return "PIN_NEUTRAL", "핀 중립 · 변동성 억제", "info"
    if gamma_flip is not None and spot >= gamma_flip:
        return "SQUEEZE_UP", "상방 스퀴즈 주의", "success"
    return "VOL_EXPAND_DOWN", "하방 변동성 확대", "danger"


def _build_snapshot_obj(
    ticker: str,
    ref: date,
    exp_str: str,
    expiry_type: str,
    spot: float,
    metrics: dict[str, Any],
    *,
    cap_tier: str,
    multi_net_gex: float,
    multi_total_oi: int,
    total_iv_imputed: int,
    multi_summary: list[dict[str, Any]],
    proxy_regime: dict[str, str] | None,
    include_profile: bool,
) -> dict[str, Any]:
    dte = max(0, (date.fromisoformat(exp_str) - ref).days)
    dq = "oi_reset_guarded" if metrics["oi_zero_ratio"] >= OI_ZERO_POISON_RATIO else "ok"
    straddle = metrics["atm_straddle_usd"]
    em_pct = round(min(max(0.85 * straddle / spot * 100.0, 0.5), 80.0), 2) if (straddle and spot > 0) else 5.0
    gate_oi = max(metrics["total_oi"], multi_total_oi) if expiry_type != "weekly" else metrics["total_oi"]
    spread_ok = metrics["atm_spread_pct"] is not None and metrics["atm_spread_pct"] <= MAX_ATM_SPREAD_PCT
    liq_mode = "FULL_GEX" if (dq != "oi_reset_guarded" and gate_oi >= MIN_TOTAL_OI_FULL_GEX and spread_ok and metrics["valid_strike_count"] >= MIN_VALID_STRIKES) else "PROXY_FALLBACK"
    cw, pw, cw_oi, pw_oi = _compute_walls(metrics["strike_rows"], spot, em_pct)
    gflip = _compute_gamma_flip(metrics["strike_rows"], spot)
    reg, lbl, tone = _classify_regime(spot, metrics["net_gex_usd"], gflip, liq_mode, proxy_regime)

    profile: list[dict[str, Any]] = []
    if include_profile:
        top = sorted(metrics["strike_rows"], key=lambda r: abs(r["net_gex_usd"]) + r["call_oi"] + r["put_oi"], reverse=True)[:20]
        top.sort(key=lambda r: r["strike"])
        profile = [
            {
                "strike": round(r["strike"], 2),
                "call_oi": int(round(r["call_oi"])),
                "put_oi": int(round(r["put_oi"])),
                "net_gex_usd": round(r["net_gex_usd"], 2),
                "call_gex_usd": round(r["call_gex_usd"], 2),
                "put_gex_usd": round(r["put_gex_usd"], 2),
            }
            for r in top
        ]

    return {
        "ticker": ticker,
        "snapshot_date": ref.isoformat(),
        "target_expiry": exp_str,
        "expiry_type": expiry_type,
        "dte": dte,
        "spot": round(spot, 4),
        "risk_free_rate": DEFAULT_RISK_FREE_RATE,
        "cap_tier": cap_tier,
        "liquidity_mode": liq_mode,
        "total_oi": metrics["total_oi"],
        "total_call_oi": metrics["total_call_oi"],
        "total_put_oi": metrics["total_put_oi"],
        "atm_spread_pct": metrics["atm_spread_pct"],
        "valid_strike_count": metrics["valid_strike_count"],
        "oi_zero_ratio": metrics["oi_zero_ratio"],
        "data_quality": dq,
        "net_gex_usd": metrics["net_gex_usd"],
        "multi_net_gex_usd": multi_net_gex,
        "gamma_flip": gflip,
        "call_wall": cw,
        "put_wall": pw,
        "call_wall_oi_only": cw_oi,
        "put_wall_oi_only": pw_oi,
        "vanna_net": metrics["vanna_net"],
        "charm_net": metrics["charm_net"],
        "atm_straddle_usd": straddle,
        "expected_move_pct": em_pct,
        "expected_low": round(spot * (1.0 - em_pct / 100.0), 2),
        "expected_high": round(spot * (1.0 + em_pct / 100.0), 2),
        "rollover_ratio": 0.0,
        "rollover_flag": False,
        "regime": reg,
        "regime_label_ko": lbl,
        "regime_tone": tone,
        "iv_imputed_count": total_iv_imputed,
        "source": "github_actions",
        "multi_expiry_summary": multi_summary,
        "strike_profile": profile,
    }


def _fetch_one_ticker(ticker: str, ref: date, target_monthly: str, cap_tier: str, proxy_regime: dict[str, str] | None) -> dict[str, Any]:
    tk = yf.Ticker(ticker)
    hist = tk.history(period="5d")
    if hist is None or len(hist) == 0:
        raise ValueError("현물 시세 없음")
    spot = _clean_num(hist["Close"].iloc[-1])
    if spot <= 0.0:
        raise ValueError("유효하지 않은 현물가")
    avail = list(tk.options or [])
    if not avail:
        raise ValueError("만기 목록 없음")
    exps = _select_expiries(avail, target_monthly, ref)
    per_exp: dict[str, dict[str, Any]] = {}
    multi_summary: list[dict[str, Any]] = []
    for e in exps:
        ch = tk.option_chain(e)
        dte = max(0, (date.fromisoformat(e) - ref).days)
        m = _compute_expiry_metrics(ch.calls, ch.puts, spot, dte, DEFAULT_RISK_FREE_RATE)
        per_exp[e] = m
        multi_summary.append({
            "expiry": e,
            "dte": dte,
            "expiry_type": "monthly" if e == target_monthly else "weekly",
            "total_oi": m["total_oi"],
            "net_gex_usd": m["net_gex_usd"],
            "atm_straddle_usd": m["atm_straddle_usd"],
        })

    primary_exp = target_monthly if target_monthly in per_exp else exps[-1]
    multi_net_gex = round(sum(per_exp[e]["net_gex_usd"] for e in exps), 2)
    multi_total_oi = sum(per_exp[e]["total_oi"] for e in exps)
    total_imputed = sum(per_exp[e]["iv_imputed_count"] for e in exps)
    p_type = "monthly" if primary_exp == target_monthly else "weekly"
    snap = _build_snapshot_obj(
        ticker, ref, primary_exp, p_type, spot, per_exp[primary_exp],
        cap_tier=cap_tier,
        multi_net_gex=multi_net_gex,
        multi_total_oi=multi_total_oi,
        total_iv_imputed=total_imputed,
        multi_summary=multi_summary,
        proxy_regime=proxy_regime,
        include_profile=True,
    )
    # 추가 API 0회 주간 만기 스냅샷 동봉
    weekly_cand = next((e for e in exps if e != primary_exp and 1 <= (date.fromisoformat(e) - ref).days <= 10), None)
    snap["weekly_snapshot"] = (
        _build_snapshot_obj(
            ticker, ref, weekly_cand, "weekly", spot, per_exp[weekly_cand],
            cap_tier=cap_tier,
            multi_net_gex=multi_net_gex,
            multi_total_oi=multi_total_oi,
            total_iv_imputed=per_exp[weekly_cand]["iv_imputed_count"],
            multi_summary=multi_summary,
            proxy_regime=proxy_regime,
            include_profile=False,
        )
        if weekly_cand
        else None
    )
    return snap


def collect_public_snapshot_bundle(out_dir: Path, *, delay_min: float = 0.8, delay_max: float = 1.2) -> dict[str, Any]:
    ref = _et_today()
    as_of_date = ref.isoformat()
    next_opex = _next_monthly_opex(ref)
    tm_date = next_opex["date"]

    snapshots: list[dict[str, Any]] = []
    errors: list[dict[str, str]] = []
    index_regimes: dict[str, dict[str, str]] = {}
    consecutive_failures = 0

    for i, ticker in enumerate(CLOUD_TICKERS):
        if i > 0 and delay_max > 0:
            time.sleep(random.uniform(delay_min, max(delay_min, delay_max)))
        cap_tier = "SMALL_MID" if (ticker == "IWM" or ticker in SMALL_MID_TICKERS) else "MEGA_LARGE"
        proxy_key = "IWM" if cap_tier == "SMALL_MID" else "QQQ"
        proxy_regime = None if ticker in INDEX_TICKERS else index_regimes.get(proxy_key)

        snap = None
        last_err = ""
        for attempt, wait_sec in enumerate((0.0, 8.0, 18.0)):
            if wait_sec > 0:
                logger.info("재시도 대기 (%s, #%d, %.0fs)", ticker, attempt, wait_sec)
                time.sleep(wait_sec)
            try:
                snap = _fetch_one_ticker(ticker, ref, tm_date, cap_tier, proxy_regime)
                break
            except Exception as exc:
                last_err = str(exc)
                if "429" not in last_err and "Too Many" not in last_err and attempt >= 1:
                    break

        if snap is not None:
            consecutive_failures = 0
            snapshots.append(snap)
            if ticker in INDEX_TICKERS:
                index_regimes[ticker] = {
                    "ticker": ticker,
                    "regime": snap["regime"],
                    "regime_label_ko": snap["regime_label_ko"],
                    "regime_tone": snap["regime_tone"],
                }
            w_tag = f"+weekly({snap['weekly_snapshot']['target_expiry']})" if snap.get("weekly_snapshot") else ""
            logger.info("수집 완료 [%d/%d]: %s (%s %s) %s", i + 1, len(CLOUD_TICKERS), ticker, snap["liquidity_mode"], snap["data_quality"], w_tag)
        else:
            consecutive_failures += 1
            logger.warning("수집 실패 (%s): %s (연속 %d회)", ticker, last_err, consecutive_failures)
            errors.append({"ticker": ticker, "error": last_err})
            if consecutive_failures >= 5:
                logger.error("연속 5종목 실패(429/장애 의심)로 조기 중단합니다. 기존 성공분 %d건 보존.", len(snapshots))
                break

    bundle: dict[str, Any] = {
        "schema_version": 2,
        "as_of_date": as_of_date,
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "next_monthly_opex": next_opex,
        "source": "github_actions",
        "tickers": list(CLOUD_TICKERS),
        "snapshots": snapshots,
        "errors": errors,
    }
    if not snapshots:
        logger.error("수집 성공 종목이 0건이므로 latest.json을 덮어쓰지 않고 종료합니다.")
        return bundle

    out_dir.mkdir(parents=True, exist_ok=True)
    dated_path = out_dir / f"{as_of_date}.json"
    latest_path = out_dir / "latest.json"
    payload = json.dumps(bundle, ensure_ascii=False, indent=2, allow_nan=False)
    dated_path.write_text(payload, encoding="utf-8")
    latest_path.write_text(payload, encoding="utf-8")
    logger.info("번들 저장 완료: %s, %s (%d종목, 오류 %d건)", latest_path, dated_path, len(snapshots), len(errors))
    return bundle


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Noostella OpEx 공개 48종목 독립 클라우드 스냅샷 수집기")
    parser.add_argument("--out-dir", default="snapshots", help="스냅샷 JSON 출력 디렉터리")
    parser.add_argument("--delay-min", type=float, default=0.8, help="종목 간 최소 지연(초)")
    parser.add_argument("--delay-max", type=float, default=1.2, help="종목 간 최대 지연(초)")
    args = parser.parse_args(argv)
    bundle = collect_public_snapshot_bundle(Path(args.out_dir), delay_min=args.delay_min, delay_max=args.delay_max)
    return 0 if bundle.get("snapshots") else 1


if __name__ == "__main__":
    sys.exit(main())

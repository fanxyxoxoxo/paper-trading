#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""
纸面交易引擎 v2 — WLD / SOL / XRP USDT 永续
五代理投票评估，不调用任何下单接口。
"""
import os, sys, json, shlex, math, subprocess
from datetime import datetime, timezone
import pandas as pd
import numpy as np

PROFILE = os.environ.get("OKX_PROFILE", "ai")
ENV = {k: v for k, v in os.environ.items()
       if k.lower() not in ("http_proxy", "https_proxy", "all_proxy")}

INSTS = {
    "WLD": ("WLD-USDT-SWAP", "WLD-USDT", 0.8),
    "SOL": ("SOL-USDT-SWAP", "SOL-USDT", 1.0),
    "XRP": ("XRP-USDT-SWAP", "XRP-USDT", 0.9),
}


# ---------------------------------------------------------------- 取数
def _json(args, timeout=60):
    base = ["okx"]
    # 纸面盘只用公共行情，云端（GitHub Actions）无需任何凭证与 profile
    if PROFILE and PROFILE.lower() not in ("", "none", "public"):
        base += ["--profile", PROFILE]
    base += ["--json"]
    cmd = " ".join(shlex.quote(x) for x in base + args)
    p = subprocess.run(["bash", "-lc", cmd], capture_output=True, text=True,
                       env=ENV, timeout=timeout)
    s = p.stdout or ""
    pos = [i for i in (s.find("["), s.find("{")) if i >= 0]
    if not pos:
        raise RuntimeError(f"no json [{args[2] if len(args) > 2 else args}]: {s[:200]} | {p.stderr[:200]}")
    return json.loads(s[min(pos):])


def candles(inst, bar, limit=200):
    d = _json(["market", "candles", inst, "--bar", bar, "--limit", str(limit)])
    rows = [{"ts": int(r[0]), "o": float(r[1]), "h": float(r[2]),
             "l": float(r[3]), "c": float(r[4]), "v": float(r[5])} for r in d]
    df = pd.DataFrame(rows).sort_values("ts").reset_index(drop=True)
    df["dt"] = pd.to_datetime(df.ts, unit="ms", utc=True)
    return df


def funding(inst):
    d = _json(["market", "funding-rate", inst])
    x = d[0] if isinstance(d, list) else d
    return float(x["fundingRate"]), int(x["fundingTime"])


def oi_hist(inst, bar="4H", limit=3):
    d = _json(["market", "oi-history", inst, "--bar", bar, "--limit", str(limit)])
    x = d[0] if isinstance(d, list) else d
    rows = sorted(x["rows"], key=lambda r: r["ts"])
    return [{"ts": int(r["ts"]), "oiUsd": float(r["oiUsd"]),
             "dPct": float(r["oiDeltaPct"])} for r in rows]


def ticker(inst):
    d = _json(["market", "ticker", inst])
    x = d[0] if isinstance(d, list) else d
    return {k: float(x[k]) for k in ("last", "open24h", "high24h", "low24h") if k in x} | \
           {"time": x.get("ts")}


def mark_px(inst):
    d = _json(["market", "mark-price", "--instType", "SWAP", "--instId", inst])
    for x in (d if isinstance(d, list) else [d]):
        if x.get("instId") == inst:
            return float(x["markPx"])
    return None


def index_px(inst):
    d = _json(["market", "index-ticker", "--instId", inst])
    x = d[0] if isinstance(d, list) else d
    return float(x["idxPx"])


# ---------------------------------------------------------------- 指标
def ema(s, n):
    return s.ewm(span=n, adjust=False).mean()


def rma(s, n):
    return s.ewm(alpha=1.0 / n, adjust=False).mean()


def atr(df, n=14):
    pc = df.c.shift(1)
    tr = pd.concat([df.h - df.l, (df.h - pc).abs(), (df.l - pc).abs()], axis=1).max(axis=1)
    return rma(tr, n)


def adx(df, n=14):
    h, l, pc = df.h, df.l, df.c.shift(1)
    up = h - h.shift(1)
    dn = l.shift(1) - l
    pdm = pd.Series(np.where((up > dn) & (up > 0), up, 0.0), index=df.index)
    mdm = pd.Series(np.where((dn > up) & (dn > 0), dn, 0.0), index=df.index)
    tr = pd.concat([h - l, (h - pc).abs(), (l - pc).abs()], axis=1).max(axis=1)
    a = rma(tr, n)
    pdi = 100 * rma(pdm, n) / a
    mdi = 100 * rma(mdm, n) / a
    dx = 100 * (pdi - mdi).abs() / (pdi + mdi).replace(0, np.nan)
    return rma(dx, n), pdi, mdi


def vwap24(df15):
    x = df15.tail(96)
    tp = (x.h + x.l + x.c) / 3
    v = x.v.replace(0, np.nan)
    return float((tp * v).sum() / v.sum())


def swings(df, k=2):
    highs, lows = [], []
    for i in range(k, len(df) - k):
        w = df.iloc[i - k:i + k + 1]
        if df.h.iloc[i] == w.h.max():
            highs.append(float(df.h.iloc[i]))
        if df.l.iloc[i] == w.l.min():
            lows.append(float(df.l.iloc[i]))
    return highs, lows


def closed_last(df, ms):
    """返回最后一根已收盘K线（排除正在生成的）"""
    bar_ms = int((df.ts.iloc[-1] - df.ts.iloc[-2]))
    if df.ts.iloc[-1] + bar_ms > ms:
        return df.iloc[-2]
    return df.iloc[-1]


_CONTRACTS = None


def contracts():
    """全量 SWAP 合约参数，进程内缓存一次（跳过字段为空的停牌/非在交易合约）"""
    global _CONTRACTS
    if _CONTRACTS is None:
        d = _json(["market", "instruments", "--instType", "SWAP"])
        out = {}
        for x in d:
            iid = str(x.get("instId", ""))
            if not iid.endswith("-USDT-SWAP"):
                continue
            try:
                cv = float(x["ctVal"]); ls = float(x["lotSz"])
                ms = float(x["minSz"]); tz = float(x["tickSz"])
            except (KeyError, TypeError, ValueError):
                continue          # 字段为空字符串 → 非在交易合约，跳过
            if cv <= 0 or ls <= 0:
                continue
            out[iid] = {"ctVal": cv, "lotSz": ls, "minSz": ms, "tickSz": tz}
        if not out:
            raise RuntimeError("合约参数全表为空：instruments 接口返回异常")
        _CONTRACTS = out
    return _CONTRACTS


# ---------------------------------------------------------------- 数据包
def build(key):
    inst, idx, coef = INSTS[key]
    pk = {"key": key, "inst": inst, "coef": coef, "err": []}
    for bar, tag in (("1D", "d1"), ("4H", "h4"), ("1H", "h1"), ("15m", "m15")):
        try:
            pk[tag] = candles(inst, bar, 200)
        except Exception as e:
            pk["err"].append(f"{bar}: {e}")
    try:
        pk["funding"], pk["fundingTime"] = funding(inst)
    except Exception as e:
        pk["err"].append(f"funding: {e}")
    try:
        pk["oi"] = oi_hist(inst, "4H", 4)
    except Exception as e:
        pk["err"].append(f"oi: {e}")
    try:
        pk["tick"] = ticker(inst)
    except Exception as e:
        pk["err"].append(f"ticker: {e}")
    try:
        pk["index"] = index_px(idx)
    except Exception as e:
        pk["err"].append(f"index: {e}")
    try:
        pk["mark"] = mark_px(inst)
    except Exception as e:
        pk["err"].append(f"mark: {e}")
    return pk


# ---------------------------------------------------------------- 五代理
def agent1_trend(pk, now_ms):
    d1, h4 = pk["d1"], pk["h4"]
    e21, e55, e144 = ema(h4.c, 21), ema(h4.c, 55), ema(h4.c, 144)
    a, pdi, mdi = adx(h4, 14)
    d21, d55, d144 = ema(d1.c, 21), ema(d1.c, 55), ema(d1.c, 144)
    px = float(h4.c.iloc[-1])
    i = len(h4) - 1
    align_up = e21.iloc[i] > e55.iloc[i] > e144.iloc[i]
    align_dn = e21.iloc[i] < e55.iloc[i] < e144.iloc[i]
    px_above = px > e21.iloc[i]
    upd1 = d21.iloc[-1] > d55.iloc[-1] > d144.iloc[-1]
    dnd1 = d21.iloc[-1] < d55.iloc[-1] < d144.iloc[-1]
    adx_v = float(a.iloc[i])
    long_ok = align_up and px_above and adx_v > 22 and not dnd1
    short_ok = align_dn and (not px_above) and adx_v > 22 and not upd1
    detail = (f"4H EMA21={e21.iloc[i]:.5f} EMA55={e55.iloc[i]:.5f} EMA144={e144.iloc[i]:.5f} "
              f"px={px:.5f} ADX14={adx_v:.1f} (+DI {pdi.iloc[i]:.1f}/-DI {mdi.iloc[i]:.1f}) | "
              f"1D EMA21={d21.iloc[-1]:.5f} EMA55={d55.iloc[-1]:.5f} EMA144={d144.iloc[-1]:.5f}")
    if long_ok:
        return "多", "通过", detail
    if short_ok:
        return "空", "通过", detail
    # 否决原因，按优先级定位
    if not (align_up or align_dn):
        why = "4H 三线未排列（缠绕）"
    elif align_dn and px_above:
        why = "空头排列但价格已站上 EMA21"
    elif align_up and not px_above:
        why = "多头排列但价格在 EMA21 下方"
    elif adx_v <= 22:
        why = f"ADX14={adx_v:.1f} ≤ 22，趋势动能不足"
    elif (align_up and dnd1) or (align_dn and upd1):
        why = "1D 与 4H 方向冲突"
    else:
        why = "条件未齐"
    return None, "否决", why + " | " + detail


def agent2_structure(pk, side, entry_ref, stop, atr_v, now_ms):
    h1, m15 = pk["h1"], pk["m15"]
    vw = vwap24(m15)
    highs, lows = swings(h1, 2)
    res_up = sorted({round(x, 10) for x in highs if x > entry_ref})              # 上方阻力，由近到远
    sup_dn = sorted({round(x, 10) for x in lows if x < entry_ref}, reverse=True)  # 下方支撑，由近到远
    near_res = res_up[0] if res_up else None
    near_sup = sup_dn[0] if sup_dn else None
    d_res = abs(near_res - entry_ref) if near_res else 9e9
    d_sup = abs(entry_ref - near_sup) if near_sup else 9e9
    d_vw = abs(entry_ref - vw)
    # 方向相关的结构位：做空看上方阻力，做多看下方支撑
    d_dir = d_res if side == "空" else d_sup
    near_ok = min(d_dir, d_vw) <= 0.5 * atr_v

    # 扳机K线：最后一根已收盘 15m
    k = closed_last(m15, now_ms)
    prev = m15[m15.ts < k.ts].iloc[-1]
    body = abs(k.c - k.o)
    up_wick = k.h - max(k.o, k.c)
    dn_wick = min(k.o, k.c) - k.l
    vol_ma = float(m15[m15.ts < k.ts].tail(20).v.mean())
    vol_ok = k.v > 1.3 * vol_ma
    engulf_bear = k.c < k.o and k.o >= prev.c and k.c <= prev.o and body > 0
    engulf_bull = k.c > k.o and k.o <= prev.c and k.c >= prev.o and body > 0
    pin_bear = body > 0 and up_wick >= 2 * body
    pin_bull = body > 0 and dn_wick >= 2 * body

    risk = abs(entry_ref - stop)
    target = sup_dn[0] if (side == "空" and sup_dn) else (res_up[0] if (side == "多" and res_up) else None)
    rr = abs(entry_ref - target) / risk if (target and risk > 0) else 0.0
    ok_rr = rr >= 2.0

    if side == "空":
        trig = (engulf_bear or pin_bear) and vol_ok
        trig_txt = f"阴吞没={engulf_bear} 上影Pinbar={pin_bear} 量比={k.v/vol_ma:.2f}"
    else:
        trig = (engulf_bull or pin_bull) and vol_ok
        trig_txt = f"阳吞没={engulf_bull} 下影Pinbar={pin_bull} 量比={k.v/vol_ma:.2f}"

    detail = (f"ATR1H={atr_v:.5f} | 距上方阻力{('%.5f/%.2fATR' % (near_res, d_res/atr_v)) if near_res else 'NA'} "
              f"距下方支撑{('%.5f/%.2fATR' % (near_sup, d_sup/atr_v)) if near_sup else 'NA'} "
              f"距VWAP {vw:.5f}/{d_vw/atr_v:.2f}ATR | 结构位R:R=1:{rr:.2f} | 扳机: {trig_txt}")
    return (near_ok and trig and ok_rr), sup_dn, res_up, vw, detail


def agent3_deriv(pk, side, now_ms):
    fr = pk["funding"]
    oi = pk["oi"]
    h4 = pk["h4"]
    if not oi:
        # OI 历史缺失 → 象限无法确认，按否决处理（不得默认放行）
        return False, f"资金费率={fr*100:+.4f}% | OI 历史缺失，象限无法确认 → 否决"
    last = oi[-1]
    px_chg = (h4.c.iloc[-1] / h4.o.iloc[-1] - 1) * 100
    oi_chg = last["dPct"]
    ok_rate = (fr <= 0.0006) if side == "多" else (fr >= -0.0005)
    if side == "多":
        ok_oi = px_chg > 0 and oi_chg > 1.0
    else:
        ok_oi = px_chg < 0 and oi_chg > 1.0
    detail = (f"资金费率={fr*100:+.4f}% ({'OK' if ok_rate else '越界'}) | "
              f"4H价变={px_chg:+.2f}% OIΔ={oi_chg:+.2f}% ({'OK' if ok_oi else '不满足象限'})")
    return (ok_rate and ok_oi), detail


def agent5_trade(pk, side, entry, stop, atr_v, equity, risk_budget, t1, t2):
    c = contracts().get(pk["inst"], {"ctVal": 1.0, "lotSz": 1.0, "minSz": 1.0, "tickSz": 0.0001})
    risk_pct = abs(entry - stop) / entry * 100
    friction = 0.15
    r_dist = abs(entry - stop)

    # 目标名义 → 张数 → 按 lotSz 向下取整
    notional_target = risk_budget / ((risk_pct + friction) / 100) * pk["coef"]
    sz_raw = notional_target / (c["ctVal"] * entry)
    sz = math.floor(sz_raw / c["lotSz"] + 1e-9) * c["lotSz"]
    sz = round(sz, 8)
    actual_notional = sz * c["ctVal"] * entry
    actual_risk = actual_notional * (risk_pct + friction) / 100
    dev = (risk_budget - actual_risk) / risk_budget if risk_budget else 1.0
    gran_ok = (sz >= c["minSz"]) and (sz > 0) and (dev <= 0.25)
    lev = actual_notional / equity if equity else 99

    # 止盈：1.5R / 2.8R 与结构位取更近者（结构封顶）
    if side == "空":
        tp1_ = entry - 1.5 * r_dist
        tp2_ = entry - 2.8 * r_dist
        tp1 = max(tp1_, t1) if t1 else tp1_
        tp2 = max(tp2_, t2) if t2 else tp2_
        tp2 = min(tp2, tp1)                      # TP2 不得近于 TP1
        capped1 = bool(t1) and abs(tp1 - tp1_) > 1e-12
        capped2 = bool(t2) and abs(tp2 - tp2_) > 1e-12
    else:
        tp1_ = entry + 1.5 * r_dist
        tp2_ = entry + 2.8 * r_dist
        tp1 = min(tp1_, t1) if t1 else tp1_
        tp2 = min(tp2_, t2) if t2 else tp2_
        tp2 = max(tp2, tp1)
        capped1 = bool(t1) and abs(tp1 - tp1_) > 1e-12
        capped2 = bool(t2) and abs(tp2 - tp2_) > 1e-12

    r1 = abs(entry - tp1) / r_dist if r_dist else 0
    r2 = abs(entry - tp2) / r_dist if r_dist else 0
    rr_struct = abs(entry - t1) / r_dist if (t1 and r_dist) else 0.0
    w_rr = 0.40 * r1 + 0.35 * r2 + 0.25 * r2

    # 小本金分档可执行性：各档平仓量低于 minSz 时的合并规则
    def lotf(x):
        return math.floor(x / c["lotSz"] + 1e-9) * c["lotSz"]
    q1, q2 = lotf(sz * 0.40), lotf(sz * 0.35)
    exit_mode = ""
    if sz > 0:
        if q1 < c["minSz"]:
            exit_mode = "单档止盈（小本金）：TP2 价位全平"
        elif q2 < c["minSz"]:
            exit_mode = "分档合并（小本金）：TP1+TP2 合并平仓"

    ok_atr = 0.8 <= (r_dist / atr_v) <= 2.2
    ok_lev = lev <= 5.0
    ok_rr = rr_struct >= 2.0

    cap_txt = []
    if capped1:
        cap_txt.append(f"TP1 结构封顶 {r1:.2f}R")
    if capped2:
        cap_txt.append(f"TP2 结构封顶 {r2:.2f}R")
    detail = (f"止损={risk_pct:.2f}%({r_dist/atr_v:.2f}ATR) | 张数={sz:g}(理论{sz_raw:.4f}) "
              f"名义={actual_notional:.1f}u 杠杆={lev:.2f}x | 实际风险={actual_risk:.3f}u "
              f"偏离={dev*100:+.1f}%{' ✅' if dev <= 0.25 else ' ✗粒度不可执行'} | "
              f"结构R:R=1:{rr_struct:.2f} | TP1={tp1:.5f}({r1:.2f}R) TP2={tp2:.5f}({r2:.2f}R) "
              f"加权={w_rr:.2f} | " + ("; ".join(cap_txt) if cap_txt else "无封顶")
              + (f" | {exit_mode}" if exit_mode else ""))
    ok = ok_atr and ok_lev and ok_rr and gran_ok
    return ok, actual_notional, tp1, tp2, detail, {"sz": sz, "sz_raw": sz_raw,
                                                   "actual_risk": actual_risk, "dev": dev,
                                                   "gran_ok": gran_ok, "r1": r1, "r2": r2,
                                                   "rr_struct": rr_struct, "lev": lev,
                                                   "capped1": capped1, "capped2": capped2,
                                                   "exit_mode": exit_mode}


# ---------------------------------------------------------------- 主流程
def evaluate(key, equity=1000.0, risk_budget=20.0, open_positions=0,
             same_side_locked=False, cooldown=False, crash_cooldown=False,
             day_dd=-0.0, force_side=None, entry_ref=None,
             port_risk_u=0.0, port_cap_u=9e9):
    pk = build(key)
    if pk["err"]:
        return {"key": key, "skip": True, "err": pk["err"]}
    now_ms = int(datetime.now(timezone.utc).timestamp() * 1000)
    side, v1, d1 = agent1_trend(pk, now_ms)
    if entry_ref is None:
        entry_ref = float(pk["h4"].c.iloc[-1])
    forced = False
    if side is None and force_side:
        side, forced = force_side, True
    out = {"key": key, "inst": pk["inst"], "side": side, "a1": (v1, d1), "px": entry_ref,
           "forced": forced,
           "funding": pk.get("funding"), "fundingTime": pk.get("fundingTime"),
           "oi": pk["oi"][-1] if pk.get("oi") else None,
           "mark": pk.get("mark"), "index": pk.get("index"),
           "tick": pk.get("tick"), "err": pk["err"],
           "atr1h": float(atr(pk["h1"], 14).iloc[-1]),
           "vwap": vwap24(pk["m15"]),
           "bars": {b: len(pk[b]) for b in ("d1", "h4", "h1", "m15")}}
    h4 = pk["h4"]
    out["ema4h"] = [float(ema(h4.c, n).iloc[-1]) for n in (21, 55, 144)]
    out["ema1d"] = [float(ema(pk["d1"].c, n).iloc[-1]) for n in (21, 55, 144)]
    out["adx4h"] = float(adx(h4, 14)[0].iloc[-1])

    # 无方向 = 趋势否决，其余代理不投（记录为不适用）
    if side is None:
        out["a2"] = ("未评估", "无方向")
        out["a3"] = ("未评估", "无方向")
        out["a4"] = ("未评估", "无方向")
        out["a5"] = ("未评估", "无方向")
        return out

    atr_v = float(atr(pk["h1"], 14).iloc[-1])
    highs, lows = swings(pk["h1"], 2)
    if side == "空":
        # 止损 = 最近 1H 摆动高点（前高）上方 0.3 ATR
        cands = [x for x in highs if x > entry_ref]
        base = min(cands) if cands else float(pk["h1"].h.tail(24).max())
        stop = base + 0.3 * atr_v
    else:
        cands = [x for x in lows if x < entry_ref]
        base = max(cands) if cands else float(pk["h1"].l.tail(24).min())
        stop = base - 0.3 * atr_v
    near_ok, sup_list, res_list, vw, d2 = agent2_structure(pk, side, entry_ref, stop, atr_v, now_ms)
    v2 = "通过" if near_ok else "否决"
    out["a2"] = (v2, d2)
    out["sup_list"], out["res_list"] = sup_list, res_list
    out["near_sup"] = sup_list[0] if sup_list else None
    out["near_res"] = res_list[0] if res_list else None
    out["atr1h"], out["vwap"] = atr_v, vw

    v3, d3 = agent3_deriv(pk, side, now_ms)
    out["a3"] = ("通过" if v3 else "否决", d3)

    # 代理四 风控
    reasons = []
    if day_dd <= -8.0:
        reasons.append(f"当日回撤{day_dd:.1f}%触发熔断")
    if cooldown:
        reasons.append("连败冷静期内")
    if open_positions >= 3:
        reasons.append(f"持仓{open_positions}≥3")
    if same_side_locked:
        reasons.append("该标的已有同向持仓")
    if crash_cooldown:
        reasons.append("闪崩冷却期")
    v4 = "通过" if not reasons else "否决"
    out["a4"] = (v4, "; ".join(reasons) if reasons else
                 f"回撤{day_dd:.1f}%>−8% 持仓{open_positions}/3 冷静期无 闪崩无 | 宏观日历未核实")

    # 代理五 交易（TP 受结构位封顶）
    t1 = (sup_list[0] if side == "空" else res_list[0]) if (sup_list if side == "空" else res_list) else None
    t2 = None
    pool = sup_list if side == "空" else res_list
    if len(pool) > 1:
        t2 = pool[1]
    v5, notional, tp1, tp2, d5, meta = agent5_trade(pk, side, entry_ref, stop, atr_v,
                                                    equity, risk_budget, t1, t2)
    out["a5"] = ("通过" if v5 else "否决", d5)
    out.update({"stop": stop, "notional": notional, "tp1": tp1, "tp2": tp2,
                "t1": t1, "t2": t2, **meta})
    out["funding"] = pk["funding"]
    out["oi"] = pk["oi"][-1] if pk["oi"] else None
    out["mark"] = pk["mark"]
    out["index"] = pk["index"]

    # 四票：趋势 / 结构 / 衍生品 / 交易（趋势给出方向即算一票通过）
    votes = {"趋势": v1, "结构": v2, "衍生品": "通过" if v3 else "否决",
             "交易": "通过" if v5 else "否决"}
    n_pass = sum(1 for x in votes.values() if x == "通过")

    # 组合总风险敞口硬约束（净值 6.5%）：含本笔后是否越界
    if port_risk_u + meta["actual_risk"] > port_cap_u + 1e-9:
        out["a4"] = ("否决", f"组合风险敞口 {port_risk_u:.2f}+{meta['actual_risk']:.2f}="
                             f"{port_risk_u + meta['actual_risk']:.2f}u > 上限 {port_cap_u:.2f}u")
        v4 = "否决"

    # 粒度不可执行属规范第 3 节独立条款（不是一票，不能被其他票覆盖）
    gran_block = not meta["gran_ok"]

    out["votes"] = votes
    out["pass_n"] = n_pass
    out["gran_block"] = gran_block
    out["open"] = (v4 == "通过") and (n_pass >= 3) and (not gran_block)
    out["a4_ok"] = v4 == "通过"
    return out


if __name__ == "__main__":
    import argparse
    ap = argparse.ArgumentParser()
    ap.add_argument("--insts", default="WLD,SOL,XRP")
    ap.add_argument("--equity", type=float, default=1000.0)
    ap.add_argument("--risk", type=float, default=20.0)
    args = ap.parse_args()
    for k in args.insts.split(","):
        r = evaluate(k.strip(), args.equity, args.risk)
        print(json.dumps(r, ensure_ascii=False, default=str, indent=1))

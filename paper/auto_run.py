#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""
纸面交易自动运行器 v2.3
每根 15M K 线收盘跑一轮：预筛 → 五代理 → 模拟成交 → 持仓管理 → 写账本

用法（唯一写者 = GitHub Actions，本地运行只是只读演练）:
  python auto_run.py            正常运行一轮（幂等，同一根 K 线只处理一次）
  python auto_run.py --status   只打印状态，不跑轮次
  python auto_run.py --report   强制生成毕业报告（仅调试用）

纪律（规范 1.5 节）:
  - 迟于 K 线收盘 LATE_TOL_SEC（云端 3000 秒）以上运行 → 本轮信号作废，不补开仓
  - 漏跑的 K 线只记触发间隔，不补跑、不补开仓
  - 中途不改任何参数
  - 只有 PAPER_ENV=cloud 才写 state.json / paper_ledger.md；本地默认不落盘
"""
import os, sys, json, math
from datetime import datetime, timezone, timedelta

import engine as E

ROOT = os.path.dirname(os.path.abspath(__file__))
STATE = os.path.join(ROOT, "state.json")
LEDGER = os.path.abspath(os.path.join(ROOT, "..", "paper_ledger.md"))
GRAD = os.path.join(ROOT, "GRADUATION.md")

CST = timezone(timedelta(hours=8))
BAR_MS = 15 * 60 * 1000
# 延迟容差：本地默认 150 秒（严格）。云端 Actions 的 cron 不守时，由 workflow 注入
# LATE_TOL_SEC=3000。注：target 恒为"上一根已收盘 15M"，实际延迟上限就是一个周期
# （900 秒），故 3000 秒等同"只要还在同一根周期内就算准时"。
LATE_TOL_SEC = int(os.environ.get("LATE_TOL_SEC", "150"))
RUN_ENV = os.environ.get("PAPER_ENV", "local")   # local | cloud
# 唯一写者：只有云端（GitHub Actions）允许写 state.json 与 paper_ledger.md。
# 本地跑同一脚本 = 只读演练，不落盘、不追账本，避免双写互相覆盖。
CLOUD = (RUN_ENV == "cloud")

PRINCIPAL = 100.0
RISK_PCT = 0.02
FEE = 0.0005          # 每边手续费
SLIP = 0.0005         # 市价类进出场滑点
MAX_POS = 3
PORT_RISK_PCT = 0.065
CONSEC_LIMIT = 3
COOLDOWN_H = 12
DAY_DD_LIMIT = -8.0
TIMESTOP_H = 12
HOLD_DAYS = 14
MAX_TRADES = 30
KEYS = ("WLD", "SOL", "XRP")


# ------------------------------------------------------------------ 基础
def now_ms():
    return int(datetime.now(timezone.utc).timestamp() * 1000)


def fmt_ts(ms, tz=CST):
    return datetime.fromtimestamp(ms / 1000, tz).strftime("%Y-%m-%d %H:%M")


def load_state():
    if os.path.exists(STATE):
        with open(STATE, encoding="utf-8") as f:
            st = json.load(f)
        # 旧 state 字段迁移（v2.3：云端定时，唯一写者）
        st.setdefault("trigger_mode", "cloud")
        st.setdefault("run_log", [])
        st.setdefault("gaps", [])
        st.setdefault("start_ts", None)
        return st
    return None


def save_state(st):
    if not CLOUD:
        return          # 本地只读：唯一写者是 GitHub Actions
    tmp = STATE + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(st, f, ensure_ascii=False, indent=1)
    os.replace(tmp, STATE)


def new_state(ts):
    return {
        "version": "v2.3",
        "start_ts": None,          # 由云端 Actions 第一轮正式运行写入；本地轮次不计时
        "principal": PRINCIPAL,
        "cash": PRINCIPAL,
        "equity": PRINCIPAL,
        "peak_equity": PRINCIPAL,
        "day_key": datetime.fromtimestamp(ts / 1000, timezone.utc).strftime("%Y-%m-%d"),
        "day_base": PRINCIPAL,
        "day_prev_equity": PRINCIPAL,
        "consec_loss": 0,
        "cooldown_until": None,
        "positions": [],
        "trades": [],
        "round_no": 0,
        "pos_seq": 0,
        "funding_rate": {},
        "last_bar_ts": None,
        "trigger_mode": "cloud",     # v2.3 云端定时：*/15，唯一写者
        "run_log": [],              # 每轮：bar_ts / prev / interval_bars / interval_min
        "gaps": [],                 # 已废弃（手动模式不记缺口），保留字段兼容旧 state
        "gran_skip": 0,
        "signals": 0,
        "rejects": 0,
        "prescreen_skip": 0,
        "rounds_log": [],
        "finished": False,
        "finish_reason": None,
        "last_4h_ts": {},
    }


# ------------------------------------------------------------------ 预筛
def prescreen(key):
    """只用 4H 一根周期判断是否沾边：存在均线排列（多或空）即放行。"""
    inst = E.INSTS[key][0]
    h4 = E.candles(inst, "4H", 200)
    px = float(h4.c.iloc[-1])
    e21, e55, e144 = [float(E.ema(h4.c, n).iloc[-1]) for n in (21, 55, 144)]
    a, pdi, mdi = E.adx(h4, 14)
    up = e21 > e55 > e144
    dn = e21 < e55 < e144
    spread = (e144 / e21 - 1) * 100
    return {
        "key": key, "px": px, "e21": e21, "e55": e55, "e144": e144,
        "adx": float(a.iloc[-1]), "pdi": float(pdi.iloc[-1]), "mdi": float(mdi.iloc[-1]),
        "align": "多" if up else ("空" if dn else "缠绕"),
        "spread": spread, "touch": bool(up or dn),
    }


def crash_flag(inst, now):
    """规范口径：5 分钟涨跌 > 5% → 闪崩（冷却 2 小时）。

    取最近 3 根已收盘 5M：
      - 单根涨跌幅 |收/开 − 1|
      - 窗口涨跌幅 |最新收 / 三根前收 − 1|
    任一项 > 5% 即触发。不再使用"2 小时振幅"（那会把正常波动误判成闪崩）。
    """
    try:
        m5 = E.candles(inst, "5m", 12)
    except Exception:
        return False, "5m 数据缺失"
    closed = m5[m5.ts + 5 * 60 * 1000 <= now]
    if len(closed) < 3:
        return False, "5m 样本不足"
    b_new, b_mid, b_old = closed.iloc[-1], closed.iloc[-2], closed.iloc[-3]
    r_new = abs(b_new.c / b_new.o - 1) * 100 if b_new.o else 0.0
    r_mid = abs(b_mid.c / b_mid.o - 1) * 100 if b_mid.o else 0.0
    r_win = abs(b_new.c / b_old.c - 1) * 100 if b_old.c else 0.0
    peak = float(max(r_new, r_mid, r_win))
    txt = (f"5M 单根 {r_new:.2f}% / {r_mid:.2f}%，窗口 {r_win:.2f}%"
           f"（阈值 5%）→ {'触发' if peak > 5.0 else '未触发'}")
    return bool(peak > 5.0), txt


# ------------------------------------------------------------------ 持仓管理
def funding_borders(a, b):
    """返回 (a, b] 区间内的资金费结算时刻（UTC 00/08/16）"""
    out = []
    t = a - a % 3600000
    while t <= b:
        h = datetime.fromtimestamp(t / 1000, timezone.utc).hour
        if h in (0, 8, 16) and a < t <= b:
            out.append(t)
        t += 3600000
    return out


def close_portion(st, pos, qty, price, reason, ts, extra_note="", market=True):
    """平掉 qty 张，记账。

    market=True：市价类出场（止损 / 时间止损 / 尾仓 EMA21），按出场价再加 0.05% 不利滑点。
    market=False：限价止盈出场（TP1 / TP2），只扣手续费、不扣滑点。
    """
    ctv = pos["ctVal"]
    d = 1 if pos["side"] == "多" else -1
    # 滑点一律算在不利方向：多头平仓＝卖出，成交价更低；空头平仓＝买入，成交价更高
    if market:
        ex = price * (1 - SLIP) if pos["side"] == "多" else price * (1 + SLIP)
    else:
        ex = price
    slip_cost = abs(ex - price) * qty * ctv
    gross = (ex - pos["entry"]) * qty * ctv * d
    fee = ex * qty * ctv * FEE
    net = gross - fee
    st["cash"] += net
    pos["qty"] = round(pos["qty"] - qty, 8)
    pos["fees"] += fee
    pos["slip"] = pos.get("slip", 0.0) + slip_cost
    r_u = pos["risk_u"] or 1e-9
    tr = {
        "id": f"T{len(st['trades']) + 1:03d}",
        "pos": pos["id"], "key": pos["key"], "side": pos["side"],
        "open_ts": pos["entry_ts"], "close_ts": ts,
        "entry": pos["entry"], "exit": ex, "qty": qty,
        "notional": round(pos["notional"] * qty / pos["qty0"], 2),
        "pnl": round(net, 4), "r": round(net / r_u, 3),
        "reason": reason + (f" | {extra_note}" if extra_note else ""),
        "fees": round(fee, 5), "slip": round(slip_cost, 5),
        "partial": pos["qty"] > 0,
    }
    st["trades"].append(tr)
    return tr


def manage_positions(st, now):
    events = []
    for pos in list(st["positions"]):
        inst = pos["inst"]
        try:
            m15 = E.candles(inst, "15m", 200)
        except Exception as ex:
            events.append(f"{pos['id']} 数据缺失，本轮跳过管理（{ex}）")
            continue
        closed = m15[(m15.ts > pos["last_bar_ts"]) & (m15.ts + BAR_MS <= now)]
        if closed.empty:
            continue

        r = pos["r_dist"]
        for _, b in closed.iterrows():
            bts = int(b.ts)
            # 资金费结算
            for fts in funding_borders(pos["last_bar_ts"], bts):
                if pos["qty"] > 0:
                    rate = st.get("funding_rate", {}).get(inst, 0.0)
                    d = 1 if pos["side"] == "多" else -1
                    pay = -d * rate * pos["qty"] * pos["ctVal"] * float(b.o)
                    if abs(pay) > 1e-6:
                        st["cash"] += pay
                        pos["funding"] += pay
                        events.append(f"{pos['id']} 资金费 {pay:+.4f}u")

            if pos["qty"] <= 0:
                break

            if pos["side"] == "空":
                if b.h >= pos["stop"]:
                    px = max(pos["stop"], float(b.o))
                    tr = close_portion(st, pos, pos["qty"], px, "SL", bts)
                    events.append(f"{pos['id']} 止损 {px:.5f}（{tr['pnl']:+.4f}u）")
                elif (not pos["tp1_done"]) and b.l <= pos["tp1"]:
                    q = pos["q1"]
                    if q >= pos["minSz"]:
                        px = min(pos["tp1"], float(b.o))
                        tr = close_portion(st, pos, q, px, "TP1", bts, market=False)
                        pos["tp1_done"] = True
                        pos["stop"] = pos["entry"] * (1 - 2 * FEE)
                        events.append(f"{pos['id']} TP1 {px:.5f} ×{q:g}（{tr['pnl']:+.4f}u）")
                elif (not pos["tp2_done"]) and b.l <= pos["tp2"]:
                    q = pos["q2"]
                    if q >= pos["minSz"]:
                        px = min(pos["tp2"], float(b.o))
                        tr = close_portion(st, pos, q, px, "TP2", bts, market=False)
                        pos["tp2_done"] = True
                        pos["stop"] = pos["entry"] - 1.2 * r
                        events.append(f"{pos['id']} TP2 {px:.5f} ×{q:g}（{tr['pnl']:+.4f}u）")
            else:
                if b.l <= pos["stop"]:
                    px = min(pos["stop"], float(b.o))
                    tr = close_portion(st, pos, pos["qty"], px, "SL", bts)
                    events.append(f"{pos['id']} 止损 {px:.5f}（{tr['pnl']:+.4f}u）")
                elif (not pos["tp1_done"]) and b.h >= pos["tp1"]:
                    q = pos["q1"]
                    if q >= pos["minSz"]:
                        px = max(pos["tp1"], float(b.o))
                        tr = close_portion(st, pos, q, px, "TP1", bts, market=False)
                        pos["tp1_done"] = True
                        pos["stop"] = pos["entry"] * (1 + 2 * FEE)
                        events.append(f"{pos['id']} TP1 {px:.5f} ×{q:g}（{tr['pnl']:+.4f}u）")
                elif (not pos["tp2_done"]) and b.h >= pos["tp2"]:
                    q = pos["q2"]
                    if q >= pos["minSz"]:
                        px = max(pos["tp2"], float(b.o))
                        tr = close_portion(st, pos, q, px, "TP2", bts, market=False)
                        pos["tp2_done"] = True
                        pos["stop"] = pos["entry"] + 1.2 * r
                        events.append(f"{pos['id']} TP2 {px:.5f} ×{q:g}（{tr['pnl']:+.4f}u）")

            # 时间止损：12 小时且浮盈 < 0.8R
            if pos["qty"] > 0 and (bts - pos["entry_ts"]) >= TIMESTOP_H * 3600 * 1000:
                fav = (pos["entry"] - float(b.c)) if pos["side"] == "空" else (float(b.c) - pos["entry"])
                if fav < 0.8 * r:
                    tr = close_portion(st, pos, pos["qty"], float(b.c), "TIMESTOP", bts)
                    events.append(f"{pos['id']} 时间止损 {float(b.c):.5f}（{tr['pnl']:+.4f}u）")

            pos["last_bar_ts"] = bts
            pos["mark"] = float(b.c)

        # 尾仓 4H EMA21 收盘跟踪（每根 4H 只查一次）
        if pos["qty"] > 0:
            try:
                h4 = E.candles(inst, "4H", 200)
                last4 = E.closed_last(h4, now)
                l4ts = int(last4.ts)
                if st["last_4h_ts"].get(inst) != l4ts:
                    e21 = float(E.ema(h4.c, 21).iloc[-1])
                    pos["mark"] = float(last4.c)
                    hit = (pos["side"] == "空" and float(last4.c) > e21) or \
                          (pos["side"] == "多" and float(last4.c) < e21)
                    if hit:
                        tr = close_portion(st, pos, pos["qty"], float(last4.c), "TAIL_EMA21", l4ts)
                        events.append(f"{pos['id']} 尾仓 4H EMA21 出场 {float(last4.c):.5f}"
                                      f"（{tr['pnl']:+.4f}u）")
                    st["last_4h_ts"][inst] = l4ts
            except Exception:
                pass

        if pos["qty"] <= 1e-9:
            pos["qty"] = 0
            st["positions"].remove(pos)
            # 连败计数：整笔净额为负 → 计一次止损类失败
            pos_tr = [t for t in st["trades"] if t["pos"] == pos["id"]]
            total = sum(t["pnl"] for t in pos_tr)
            if total < 0:
                st["consec_loss"] += 1
            else:
                st["consec_loss"] = 0
            if st["consec_loss"] >= CONSEC_LIMIT:
                st["cooldown_until"] = now + COOLDOWN_H * 3600 * 1000
                events.append(f"连续 {st['consec_loss']} 笔净亏 → 冷静期至 "
                              f"{fmt_ts(st['cooldown_until'])}")
            events.append(f"{pos['id']} 已全部平仓，整笔净额 {total:+.4f}u"
                          f"（连败计数 {st['consec_loss']}）")
    return events


# ------------------------------------------------------------------ 估值
def mark_equity(st):
    un = 0.0
    for p in st["positions"]:
        d = 1 if p["side"] == "多" else -1
        px = p.get("mark") or p["entry"]
        un += (px - p["entry"]) * p["qty"] * p["ctVal"] * d
    st["equity"] = round(st["cash"] + un, 4)
    st["peak_equity"] = max(st.get("peak_equity", st["equity"]), st["equity"])
    return st["equity"]


def day_rollover(st, now):
    key = datetime.fromtimestamp(now / 1000, timezone.utc).strftime("%Y-%m-%d")
    if st["day_key"] != key:
        st["day_prev_equity"] = st["equity"]
        st["day_key"] = key
        st["day_base"] = st["equity"]
        return True
    return False


# ------------------------------------------------------------------ 开仓
def try_open(st, r, now, late):
    key = r["key"]
    side = r["side"]
    px_open = r.get("fill_px")
    if not px_open:
        return None, "取不到下一根 15M 开盘价"
    if late:
        return None, f"轮次延迟 >{LATE_TOL_SEC} 秒，信号作废（不补开仓）"

    inst = r["inst"]
    c = E.contracts().get(inst, {})
    ctv = float(c.get("ctVal", 1.0))
    minSz = float(c.get("minSz", 1.0))
    # 入场属市价类（信号确认后吃下一根开盘价），按 0.05% 不利滑点成交
    fill = px_open * (1 + SLIP) if side == "多" else px_open * (1 - SLIP)
    slip_entry = abs(fill - px_open) * r["sz"] * ctv
    # 用实际成交价重锚止损与止盈（保持结构止损距离不变）
    shift = fill - r["entry_ref"]
    stop = r["stop"] + shift
    tp1 = r["tp1"] + shift
    tp2 = r["tp2"] + shift
    r_dist = abs(fill - stop)
    if side == "空":
        if not (stop > fill > tp1 >= tp2):
            return None, "重锚后价格结构异常，放弃"
    else:
        if not (stop < fill < tp1 <= tp2):
            return None, "重锚后价格结构异常，放弃"

    sz = r["sz"]
    notional = sz * ctv * fill
    actual_risk = notional * ((r_dist / fill * 100) + 0.15) / 100
    q1 = math.floor(sz * 0.40 / c["lotSz"] + 1e-9) * c["lotSz"] if c.get("lotSz") else 0
    q2 = math.floor(sz * 0.35 / c["lotSz"] + 1e-9) * c["lotSz"] if c.get("lotSz") else 0
    exit_mode = ""
    if q1 < minSz:
        exit_mode = "单档止盈（小本金）：TP2 价位全平"
        tp1, q1, q2 = tp2, 0, sz
    elif q2 < minSz:
        exit_mode = "分档合并（小本金）：TP2 档并入尾仓"
        q2 = 0

    fees_open = notional * FEE
    st["cash"] -= fees_open
    st["pos_seq"] += 1
    pos = {
        "id": f"P{st['pos_seq']:03d}-{key}",
        "key": key, "inst": inst, "side": side, "ctVal": ctv, "minSz": minSz,
        "entry_ts": now, "entry": fill, "qty": sz, "qty0": sz,
        "stop": stop, "stop0": stop, "tp1": tp1, "tp2": tp2,
        "r_dist": r_dist, "risk_u": actual_risk, "notional": notional,
        "tp1_done": False, "tp2_done": False,
        "q1": q1, "q2": q2, "exit_mode": exit_mode,
        "last_bar_ts": now - 1, "fees": fees_open, "funding": 0.0,
        "slip": slip_entry, "mark": fill, "plan_reason": r["summary"],
        "px_open": px_open,
    }
    st["positions"].append(pos)
    st["signals"] += 1
    return pos, exit_mode


# ------------------------------------------------------------------ 报告
def iv_stats(st):
    """触发间隔统计（v2.3 云端定时：正常应为 15 分钟/次）"""
    rl = [x for x in st.get("run_log", []) if x.get("interval_min")]
    if not rl:
        return None, 0
    return sum(x["interval_min"] for x in rl) / len(rl), len(rl)


def grad_report(st):
    tr = st["trades"]
    total = sum(t["pnl"] for t in tr)
    wins = [t for t in tr if t["pnl"] > 0]
    losses = [t for t in tr if t["pnl"] <= 0]
    n = len(tr)
    wr = len(wins) / n * 100 if n else 0
    eq = st["equity"]
    dd = (st["peak_equity"] - eq) / st["peak_equity"] * 100 if st["peak_equity"] else 0
    exp_r = sum(t["r"] for t in tr) / n if n else 0
    avg_w = sum(t["pnl"] for t in wins) / len(wins) if wins else 0
    avg_l = sum(t["pnl"] for t in losses) / len(losses) if losses else 0
    ratio = abs(avg_w / avg_l) if avg_l else 0
    by_sym = {}
    for t in tr:
        d = by_sym.setdefault(t["key"], {"n": 0, "pnl": 0.0})
        d["n"] += 1
        d["pnl"] += t["pnl"]
    rounds = st["round_no"] or 1
    skip_ratio = st["gran_skip"] / rounds * 100
    days = (now_ms() - st["start_ts"]) / 86400000 if st.get("start_ts") else 0.0

    L = []
    L.append("# 纸面交易毕业报告\n")
    L.append(f"- 生成时间：{fmt_ts(now_ms())} CST")
    L.append(f"- 运行周期：{fmt_ts(st['start_ts']) if st.get('start_ts') else '未起算'} → {fmt_ts(now_ms())}"
             f"（{days:.1f} 天，{st['round_no']} 轮）")
    L.append(f"- 结束原因：{st['finish_reason']}\n")
    L.append("## 达标判定\n")
    ok = total > 0 and exp_r > 0.2 and dd <= 12
    L.append(f"**{'达标' if ok else '不达标'}** — 判据：净盈利 > 0 且期望 > +0.2R 且最大回撤 ≤ 12%\n")
    L.append("| 指标 | 数值 |")
    L.append("|---|---|")
    L.append(f"| 初始本金 | {st['principal']:.2f} USDT |")
    L.append(f"| 期末净值 | {eq:.2f} USDT |")
    L.append(f"| 净盈亏 | **{total:+.2f} USDT（{total / st['principal'] * 100:+.2f}%）** |")
    L.append(f"| 平仓笔数 | {n} |")
    L.append(f"| 胜率 | {wr:.1f}%（{len(wins)}胜 / {len(losses)}负） |")
    L.append(f"| 期望值 | **{exp_r:+.3f} R/笔** |")
    L.append(f"| 平均盈利 / 平均亏损 | {avg_w:+.3f} / {avg_l:+.3f} USDT |")
    L.append(f"| 实际盈亏比 | 1 : {ratio:.2f} |")
    L.append(f"| 最大回撤 | {dd:.2f}% |")
    L.append(f"| 粒度不可执行跳过 | {st['gran_skip']} 次（占 {skip_ratio:.2f}% 轮次） |")
    L.append(f"| 信号 → 成交 | {st['signals']} / {n} |")
    avg_iv, iv_n = iv_stats(st)
    L.append(f"| 触发模式 | **云端定时*/15**（GitHub Actions 唯一写者，频率随 cron 实际延迟） |")
    L.append(f"| 平均触发间隔 | {f'{avg_iv:.0f} 分钟' if avg_iv else '—'}（{iv_n} 次可测间隔） |\n")
    L.append("## 按标的拆分\n")
    L.append("| 标的 | 笔数 | 净盈亏 |")
    L.append("|---|---|---|")
    for k, v in by_sym.items():
        L.append(f"| {k} | {v['n']} | {v['pnl']:+.2f} USDT |")
    L.append("\n## 逐笔明细\n")
    L.append("| # | 标的 | 方向 | 入场 | 出场 | 张数 | 盈亏 | R | 原因 |")
    L.append("|---|---|---|---|---|---|---|---|---|")
    for t in tr:
        L.append(f"| {t['id']} | {t['key']} | {t['side']} | {t['entry']:.5f} | {t['exit']:.5f} | "
                 f"{t['qty']:g} | {t['pnl']:+.4f} | {t['r']:+.2f} | {t['reason']} |")
    with open(GRAD, "w", encoding="utf-8") as f:
        f.write("\n".join(L) + "\n")
    return GRAD, ok


# ------------------------------------------------------------------ 账本
def update_status_block(st):
    avg_iv, iv_n = iv_stats(st)
    rows = [
        "<!-- STATUS:START -->",
        "| 项目 | 数值 |",
        "|---|---|",
        f"| 虚拟本金 | {st['principal']:.2f} USDT |",
        f"| 当前净值 | **{st['equity']:.2f} USDT** |",
        f"| 单笔风险预算（2.0%） | {st['equity'] * RISK_PCT:.2f} USDT |",
        f"| 今日已用回撤（UTC 基准 {st['day_base']:.2f}） | "
        f"{(st['equity'] / st['day_base'] - 1) * 100:+.2f}% |",
        f"| 连败计数 | {st['consec_loss']} |",
        f"| 冷静期截止 | {fmt_ts(st['cooldown_until']) if st['cooldown_until'] else '无'} |",
        f"| 组合风险敞口 | {sum(p['risk_u'] for p in st['positions']):.2f} / "
        f"{st['equity'] * PORT_RISK_PCT:.2f} USDT |",
        f"| 当前持仓 | {len(st['positions'])} / {MAX_POS} |",
        f"| 平仓笔数 | {len(st['trades'])} |",
        f"| 运行轮次 | {st['round_no']} |",
        f"| 粒度不可执行计数 | {st['gran_skip']} 次 |",
        "| 执行者 | **GitHub Actions**（唯一写者，`cron: */15`） |",
        "| 触发模式 | 云端定时，计划每 15 分钟一轮 |",
        f"| 平均触发间隔 | {f'{avg_iv:.0f} 分钟' if avg_iv else '—'}"
        + (f"（{iv_n} 次可测）" if iv_n else "") + " |",
        f"| 正式起算 | {fmt_ts(st['start_ts']) if st.get('start_ts') else '待云端首轮'} CST |",
        f"| 到期日 | "
        + (f"{fmt_ts(st['start_ts'] + HOLD_DAYS * 86400000)} CST" if st.get("start_ts")
           else f"起算 + {HOLD_DAYS} 天") + " |",
        "| 本地调试轮次 | 只留痕，不计入正式样本 |",
        "<!-- STATUS:END -->",
    ]
    if not CLOUD:
        return      # 本地只读：唯一写者是 GitHub Actions
    try:
        with open(LEDGER, encoding="utf-8") as f:
            txt = f.read()
    except FileNotFoundError:
        return
    a = txt.find("<!-- STATUS:START -->")
    b = txt.find("<!-- STATUS:END -->")
    if a < 0 or b < 0:
        return
    txt = txt[:a] + "\n".join(rows) + txt[b + len("<!-- STATUS:END -->"):]
    with open(LEDGER, "w", encoding="utf-8") as f:
        f.write(txt)


def append_ledger(lines):
    if not CLOUD:
        return      # 本地只读：不追账本
    with open(LEDGER, "a", encoding="utf-8") as f:
        f.write("\n".join(lines) + "\n")


# ------------------------------------------------------------------ 主流程
def main():
    argv = sys.argv[1:]
    st = load_state()
    now = now_ms()
    if not CLOUD:
        print("READONLY 本地只读演练：不写 state.json / 不追账本（唯一写者是 GitHub Actions）")

    if "--status" in argv:
        if not st:
            print("未初始化")
            return
        print(json.dumps({k: st[k] for k in ("equity", "round_no", "consec_loss",
                                             "signals", "gran_skip", "finished")},
                         ensure_ascii=False, indent=1))
        print("持仓：", st["positions"])
        return

    if st is None:
        st = new_state(now)
        save_state(st)
        print("INIT 状态初始化完成（本金 100U）")
        return

    if st.get("finished"):
        print(f"FINISHED 已结束：{st['finish_reason']}")
        return

    # ---- 正式起算点由云端第一轮写入；云端接管前的本地轮次只留痕、不计时、不计样本
    if st.get("start_ts") is None:
        if CLOUD:
            st["start_ts"] = now
            st["day_key"] = datetime.fromtimestamp(now / 1000, timezone.utc).strftime("%Y-%m-%d")
            st["day_base"] = st["equity"]
            st["day_prev_equity"] = st["equity"]
            st["trigger_mode"] = "cloud"
            print(f"START 正式计时起点 {fmt_ts(now)} CST（云端首轮），"
                  f"到期 {fmt_ts(now + HOLD_DAYS * 86400000)} CST")
        else:
            print("DRYRUN 尚未起算：本机只读演练不写起算时间，"
                  "正式起算点由云端 Actions 第一轮写入")

    # ---- 毕业判定
    elapsed_d = (now - st["start_ts"]) / 86400000 if st.get("start_ts") else 0.0
    n_closed = len({t["pos"] for t in st["trades"]})
    if elapsed_d >= HOLD_DAYS or n_closed >= MAX_TRADES:
        st["finish_reason"] = (f"运行满 {elapsed_d:.1f} 天" if elapsed_d >= HOLD_DAYS
                               else f"平仓满 {n_closed} 笔")
        mark_equity(st)
        path, ok = grad_report(st)
        st["finished"] = True
        update_status_block(st)
        save_state(st)
        print(f"GRADUATION {st['finish_reason']}，报告：{path}，达标={'是' if ok else '否'}")
        return

    target = now // BAR_MS * BAR_MS - BAR_MS
    if st["last_bar_ts"] == target:
        print(f"NOEVENT 该 15M 已处理（{fmt_ts(target)}），跳过")
        return

    # ---- 触发间隔统计（v2.2 手动触发模式：不计缺口，只记轮次密度）
    prev_bar = st.get("last_bar_ts")
    gap_n = 0
    interval_bars = None
    interval_min = None
    if prev_bar and target > prev_bar:
        gap_n = max(0, int((target - prev_bar) / BAR_MS - 1))
        interval_bars = gap_n + 1
        interval_min = int((target - prev_bar) // 60000)
    st.setdefault("run_log", []).append({
        "bar_ts": target, "prev": prev_bar,
        "interval_bars": interval_bars, "interval_min": interval_min, "ts": now})

    late = (now - (target + BAR_MS)) / 1000 > LATE_TOL_SEC
    st["round_no"] += 1
    rn = f"R{st['round_no']:04d}"
    day_rolled = day_rollover(st, now)

    # ---- 管理已有持仓（不受延迟影响）
    for p in st["positions"]:
        try:
            fr, _ = E.funding(p["inst"])
            st["funding_rate"][p["inst"]] = fr
        except Exception:
            pass
    events = manage_positions(st, now)
    mark_equity(st)

    # ---- 预筛
    ps, passed = [], []
    for k in KEYS:
        try:
            p = prescreen(k)
            ps.append(p)
            if p["touch"]:
                passed.append(k)
        except Exception as ex:
            ps.append({"key": k, "err": str(ex)})

    if not passed:
        st["prescreen_skip"] += 1

    # ---- 五代理（仅沾边标的）
    results, skipped_gran = [], []
    day_dd = (st["equity"] / st["day_base"] - 1) * 100
    cooldown = bool(st["cooldown_until"] and st["cooldown_until"] > now)
    port_risk = sum(p["risk_u"] for p in st["positions"])
    held = {p["key"] for p in st["positions"]}

    for k in passed:
        inst = E.INSTS[k][0]
        crash, crash_txt = crash_flag(inst, now)
        try:
            m15 = E.candles(inst, "15m", 50)
            nb = m15[m15.ts == target + BAR_MS]
            fill_px = float(nb.o.iloc[0]) if not nb.empty else float(m15.c.iloc[-1])
        except Exception:
            fill_px = None
        try:
            r = E.evaluate(k, st["equity"], st["equity"] * RISK_PCT,
                           open_positions=len(st["positions"]),
                           same_side_locked=(k in held), cooldown=cooldown,
                           crash_cooldown=crash, day_dd=day_dd,
                           entry_ref=fill_px,
                           port_risk_u=port_risk,
                           port_cap_u=st["equity"] * PORT_RISK_PCT)
            r["fill_px"] = fill_px
            r["crash_txt"] = crash_txt
            r["entry_ref"] = fill_px or r["px"]
            results.append(r)
        except Exception as ex:
            results.append({"key": k, "err": str(ex)})

    # ---- 尝试开仓（一轮最多 1 笔，按通过票数排序）
    opened = []
    cands = [r for r in results if r.get("open") and r.get("side")]
    cands.sort(key=lambda x: -x.get("pass_n", 0))
    for r in cands[:1]:
        if r.get("sz", 0) <= 0:
            continue
        pos, note = try_open(st, r, now, late)
        if pos:
            opened.append((pos, r, note))
        else:
            skipped_gran.append((r["key"], note))

    # 粒度不可执行：代理五因取整被否
    for r in results:
        if r.get("side") and r.get("a5", ("",))[0] == "否决":
            if "粒度不可执行" in r.get("a5", ("", ""))[1]:
                st["gran_skip"] += 1

    mark_equity(st)
    st["last_bar_ts"] = target

    # ---- 写账本
    update_status_block(st)
    L = []
    L.append(f"\n### {rn}　{fmt_ts(now)} CST（{datetime.fromtimestamp(now/1000, timezone.utc):%H:%M} UTC）"
             + ("　⚠️ 延迟轮次" if late else ""))
    if interval_min:
        L.append(f"- **触发间隔**：距上一轮 {interval_bars} 根 15M（{interval_min} 分钟）。"
                 f"云端定时 */15，不补跑、不补开仓；间隔 >15 分钟记为 GitHub cron 延迟")
    if day_rolled:
        L.append(f"- **日切**：UTC 新交易日，净值基准重置为 {st['day_base']:.2f}u，"
                 f"前日收盘 {st['day_prev_equity']:.2f}u")
    rows = []
    for p in ps:
        if p.get("err"):
            rows.append(f"| {p['key']} | — | — | — | — | 数据缺失：{p['err'][:40]} |")
        else:
            rows.append(f"| {p['key']} | {p['px']:.5f} | {p['e21']:.5f} / {p['e55']:.5f} / "
                        f"{p['e144']:.5f} | {p['align']}（{p['spread']:+.2f}%） | "
                        f"{p['adx']:.1f} | {'✅沾边' if p['touch'] else '✗未沾边'} |")
    L.append("\n**预筛（4H）**\n")
    L.append("| 标的 | 价 | EMA21/55/144 | 排列 | ADX | 结果 |")
    L.append("|---|---|---|---|---|---|")
    L += rows

    if not passed:
        L.append(f"\n- 三标的均未沾边 → 未跑五代理。净值 {st['equity']:.2f}u。")
    else:
        L.append(f"\n**五代理**（沾边：{', '.join(passed)}）\n")
        L.append("| 标的 | 趋势 | 结构 | 衍生品 | 风控 | 交易 | 结论 |")
        L.append("|---|---|---|---|---|---|---|")
        for r in results:
            if r.get("err"):
                L.append(f"| {r['key']} | — | — | — | — | — | 数据缺失 |")
                continue
            L.append(f"| {r['key']} | {r['a1'][0]} | {r['a2'][0]} | {r['a3'][0]} | "
                     f"{r['a4'][0]} | {r['a5'][0]} | "
                     f"{'**开仓**' if r.get('open') else '不开仓'}（{r.get('pass_n',0)}/4） |")
        L.append("")
        for r in results:
            if r.get("err"):
                continue
            mark = "**" if r.get("open") else ""
            L.append(f"- {r['key']}｜{r.get('side') or '无方向'}｜"
                     f"趋势：{r['a1'][1][:110]}")
            if r.get("side"):
                L.append(f"  - 结构：{r['a2'][1][:150]}")
                L.append(f"  - 衍生品：{r['a3'][1][:110]}")
                L.append(f"  - 风控：{r['a4'][1][:110]}")
                L.append(f"  - 交易：{r['a5'][1][:190]}")
    if opened:
        for pos, r, note in opened:
            L.append(f"\n**开仓计划单 {pos['id']}**\n")
            L.append(f"| 项目 | 值 |")
            L.append(f"|---|---|")
            L.append(f"| 标的/方向 | {pos['key']} / {pos['side']} |")
            L.append(f"| 入场（下一根开盘） | {pos['entry']:.5f} |")
            L.append(f"| 止损 | {pos['stop']:.5f}（{pos['r_dist']:.5f}，"
                     f"{pos['r_dist']/max(pos['r_dist'],1e-9):.2f}R） |")
            L.append(f"| 张数/名义 | {pos['qty']:g} 张 / {pos['notional']:.2f}u |")
            L.append(f"| 实际风险 | {pos['risk_u']:.3f}u |")
            L.append(f"| TP1 / TP2 | {pos['tp1']:.5f} / {pos['tp2']:.5f} |")
            L.append(f"| 分档 | {note or '标准 40/35/25'} |")
            L.append(f"| 逻辑失效 | 4H 结构反向（尾仓 EMA21 收盘穿越） |")
    if skipped_gran:
        for k, note in skipped_gran:
            L.append(f"- {k} 候选被拦：{note}")
    if events:
        L.append("\n**持仓事件**\n")
        for e in events:
            L.append(f"- {e}")
    L.append(f"\n净值 {st['equity']:.2f}u｜持仓 {len(st['positions'])}/3｜"
             f"连败 {st['consec_loss']}｜今日回撤 {day_dd:+.2f}%")
    append_ledger(L)

    # ---- 终端摘要
    tag = "OPEN" if opened else ("EVAL" if passed else "SKIP")
    print(f"{tag} {rn} {fmt_ts(now)} 净值{st['equity']:.2f} 沾边{len(passed)}"
          f" 持仓{len(st['positions'])}"
          + (f" 开仓{opened[0][0]['id']}" if opened else "")
          + (f" 间隔{interval_min}min" if interval_min else "")
          + (f" 事件{len(events)}" if events else ""))
    for e in events:
        print("  ·", e)
    for k, note in skipped_gran:
        print(f"  · {k} 拦：{note}")
    save_state(st)


if __name__ == "__main__":
    main()

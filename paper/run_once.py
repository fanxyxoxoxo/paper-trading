#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""跑一轮五代理评估，输出 markdown 报告（不写账本、不下单）"""
import sys, json
from datetime import datetime, timezone, timedelta
from engine import evaluate

CST = timezone(timedelta(hours=8))
EQ = 100.0
RISK = 2.0


def fmt(v, n=5):
    return f"{v:.{n}f}" if isinstance(v, float) else str(v)


def main(keys, force_side=None):
    now = datetime.now(timezone.utc)
    print(f"# 纸面交易评估轮次\n")
    print(f"- UTC：{now:%Y-%m-%d %H:%M:%S}")
    print(f"- CST：{now.astimezone(CST):%Y-%m-%d %H:%M:%S}")
    print(f"- 虚拟净值：{EQ:.2f} USDT｜单笔风险预算：{RISK:.2f} USDT")
    if force_side:
        print(f"- **⚠️ 强制方向：{force_side}（仅用于展示后四个代理的输出格式，不是真实信号）**")
    print()

    res = []
    for k in keys:
        r = evaluate(k, EQ, RISK, force_side=force_side)
        res.append(r)

    # 数据快照
    print("## 数据快照\n")
    print("| 标的 | last | mark | index | 4H EMA21 | 4H EMA55 | 4H EMA144 | ADX14 | ATR(1H) | VWAP24 | 资金费率 | OI(USD) | OI Δ4H |")
    print("|---|---|---|---|---|---|---|---|---|---|---|---|---|")
    for r in res:
        e = r.get("ema4h") or [0, 0, 0]
        oi = r.get("oi") or {}
        fr = r.get("funding")
        print(f"| {r['key']} | {r['px']:.5f} | {fmt(r.get('mark'))} | {fmt(r.get('index'))} | "
              f"{e[0]:.5f} | {e[1]:.5f} | {e[2]:.5f} | "
              f"{r.get('adx4h',0):.1f} | {r.get('atr1h',0):.5f} | {r.get('vwap',0):.5f} | "
              f"{(fr*100):+.4f}% | {oi.get('oiUsd',0):,.0f} | {oi.get('dPct',0):+.2f}% |")

    print("\n## 五代理表决\n")
    for r in res:
        print(f"### {r['key']} — {r['inst']}　方向：**{r['side'] or '无'}**\n")
        for kk, name in (("a1", "代理一 趋势"), ("a2", "代理二 结构"), ("a3", "代理三 衍生品"),
                         ("a4", "代理四 风控"), ("a5", "代理五 交易")):
            v, d = r[kk]
            print(f"- **{name}**：{v} — {d}")
        if r.get("side"):
            print(f"- 计划：止损 {r['stop']:.5f}｜名义 {r['notional']:.1f}u｜TP1 {r['tp1']:.5f}｜TP2 {r['tp2']:.5f}")
            print(f"- **结论：{'开仓候选' if r.get('open') else '不开仓'}**（通过 {r.get('pass_n',0)}/4 票，风控{r['a4'][0]}）")
        else:
            print(f"- **结论：不开仓**（趋势代理无方向，其余代理不投票）")
        print()


if __name__ == "__main__":
    keys = (sys.argv[1] if len(sys.argv) > 1 and not sys.argv[1].startswith("-") else "WLD,SOL,XRP").split(",")
    fs = None
    for a in sys.argv[1:]:
        if a.startswith("--force-side="):
            fs = a.split("=", 1)[1]
    main([k.strip() for k in keys], fs)

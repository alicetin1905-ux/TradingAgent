"""Weekrapport voor het dashboard: deze week (lopend) en vorige week (compleet).

Per week: resultaat per dag, kerncijfers, beste en slechtste trade, en elke bijsturing
van de Review Agent met het effect: gemiddelde R van de trades vóór de wijziging tegenover
de trades erna (max 10 aan elke kant).
"""
from __future__ import annotations

from datetime import datetime, timedelta

from .agents.execution_agent import week_start_ms

DAY = 86_400_000
DAYS = ["ma", "di", "wo", "do", "vr", "za", "zo"]
HIDDEN = {"decay_naar_standaard", "tf_accuracy", "futures_accuracy", "nieuws_nauwkeurigheid"}


def _avg(xs):
    return round(sum(xs) / len(xs), 3) if xs else None


def _effect(trades: list[dict], ts: int) -> dict:
    before = [t["pnl_r"] or 0 for t in trades if t["exit_time"] < ts][-10:]
    after = [t["pnl_r"] or 0 for t in trades if t["exit_time"] >= ts][:10]
    b, a = _avg(before), _avg(after)
    if len(after) < 3 or b is None:
        verdict = "te weinig data"
    elif a - b >= 0.1:
        verdict = "beter"
    elif b - a >= 0.1:
        verdict = "slechter"
    else:
        verdict = "gelijk"
    return {"before": b, "after": a, "n_after": len(after), "verdict": verdict}


def weekly_report(trades: list[dict], changes: list[dict], tz, now_ms: int) -> list[dict]:
    trades = sorted([t for t in trades if t.get("exit_time")], key=lambda t: t["exit_time"])
    this_start = week_start_ms(now_ms, tz)
    prev_start = week_start_ms(this_start - 1, tz)
    out = []
    for label, start, end in (("Deze week", this_start, now_ms + 1), ("Vorige week", prev_start, this_start)):
        tw = [t for t in trades if start <= t["exit_time"] < end]
        d0 = datetime.fromtimestamp(start / 1000, tz=tz)
        days = []
        for i in range(7):
            day = (d0 + timedelta(days=i)).date()
            dt = [t for t in tw if datetime.fromtimestamp(t["exit_time"] / 1000, tz=tz).date() == day]
            days.append({"day": DAYS[i], "date": day.strftime("%d-%m"), "pnl": round(sum(t["pnl"] or 0 for t in dt), 2),
                         "n": len(dt), "future": label == "Deze week" and day > datetime.fromtimestamp(now_ms / 1000, tz=tz).date()})
        wins = [t for t in tw if (t["pnl"] or 0) > 0]
        pick = lambda t: t and {"id": t["id"], "side": t["side"], "pnl": round(t["pnl"] or 0, 2),
                                "pnl_r": round(t["pnl_r"] or 0, 2), "exit_reason": t["exit_reason"], "exit_time": t["exit_time"]}
        ch = [c for c in changes if start <= c["ts"] < end and c.get("reason") not in HIDDEN]
        out.append({
            "label": label, "start": start, "end": min(end, start + 7 * DAY),
            "trades": len(tw), "pnl": round(sum(t["pnl"] or 0 for t in tw), 2),
            "fees": round(sum(t.get("fees") or 0 for t in tw), 2),
            "winrate": round(len(wins) / len(tw), 3) if tw else None,
            "avg_r": _avg([t["pnl_r"] or 0 for t in tw]),
            "best": pick(max(tw, key=lambda t: t["pnl"] or 0)) if tw else None,
            "worst": pick(min(tw, key=lambda t: t["pnl"] or 0)) if tw else None,
            "days": days,
            "changes": [{"ts": c["ts"], "param": c["param"], "old": c["old"], "new": c["new"], "reason": c["reason"],
                         "trade_id": c.get("trade_id"), "effect": _effect(trades, c["ts"])} for c in ch],
        })
    return out

"""Lange-termijnvisie van de eigenaar ("in het achterhoofd" van de Review Agent).

De koersdoelen in `outlook.targets` vormen een verwacht pad. Op elk moment volgt daaruit het
verwachte rendement over de komende ~90 dagen (naar het eerstvolgende doel). Dat wordt een
visie-score tussen -1 (sterk bearish) en +1 (sterk bullish).

Gebruik:
  * de Review Agent noteert bij elke trade of hij mee of tegen de visie in ging, en noemt het
    als diagnose bij een verliezende trade tegen de visie in;
  * segmenten "mee-visie" / "tegen-visie" worden bijgehouden; een combinatie (bijv. tegen de
    visie in tijdens een trend) wordt alleen geblokkeerd als die aantoonbaar verliest;
  * de visie dwingt geen trades af: de bot handelt op minuten tot uren, de visie gaat over jaren.

Het zijn de verwachtingen van de eigenaar, geen voorspelling van de bot.
"""
from __future__ import annotations

from datetime import datetime, timezone


def _ts(date: str) -> int:
    return int(datetime.fromisoformat(date).replace(tzinfo=timezone.utc).timestamp() * 1000)


def outlook_view(targets: list[dict], now_ms: int, price: float, horizon_days: float = 90.0) -> dict | None:
    """Visie op tijdstip `now_ms` bij koers `price`."""
    future = sorted(({**t, "ts": _ts(t["date"])} for t in targets or []), key=lambda t: t["ts"])
    future = [t for t in future if t["ts"] > now_ms]
    if not future or not price:
        return None
    nxt = future[0]
    days = max(1.0, (nxt["ts"] - now_ms) / 86_400_000)
    ratio = float(nxt["price"]) / price
    exp_h = ratio ** (min(horizon_days, days) / days) - 1        # verwacht rendement over de horizon
    annual = ratio ** (365 / days) - 1
    score = max(-1.0, min(1.0, exp_h / 0.20))                  # +20% in 90 dagen = maximaal bullish
    label = ("sterk bullish" if score >= 0.6 else "bullish" if score >= 0.2 else
             "sterk bearish" if score <= -0.6 else "bearish" if score <= -0.2 else "neutraal")
    return {"score": round(score, 3), "label": label, "next_target": nxt["price"],
            "next_label": nxt.get("label") or nxt["date"], "days": round(days),
            "expected_pct_horizon": round(exp_h * 100, 1), "annual_pct": round(annual * 100, 1),
            "targets": [{"label": t.get("label") or t["date"], "price": t["price"]} for t in future]}


def alignment(view: dict | None, direction: str) -> str:
    """mee / tegen / neutraal t.o.v. de visie."""
    if not view:
        return "neutraal"
    s = view["score"] * (1 if direction == "long" else -1)
    return "mee" if s >= 0.3 else ("tegen" if s <= -0.3 else "neutraal")

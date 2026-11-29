"""Geschatte liquidatieclusters (gratis variant van een liquidatie-heatmap).

Model, zoals de bekende heatmaps het schatten:
  1. elk uur waarin het open interest (OI) stijgt, zijn er nieuwe posities geopend rond de
     gemiddelde prijs van dat uur; stijgt de koers in dat uur, dan vooral longs, anders shorts;
  2. die posities zijn verdeeld over gangbare leverages (10x, 25x, 50x, 100x); hun
     liquidatieprijs ligt op ca. entry x (1 -/+ 1/leverage + onderhoudsmarge);
  3. daalt het OI, dan zijn posities gesloten: alle niveaus nemen naar verhouding af;
  4. is de koers later door een liquidatieniveau gegaan, dan zijn die posities weg.

Het resultaat zijn prijszones met veel liquidaties: onder de koers die van longs (koers zakt
erdoor -> gedwongen verkopen), boven de koers die van shorts. Zulke zones trekken de prijs
vaak aan en veroorzaken snelle uitschieters ("sweeps").

Dit is een schatting: exchanges publiceren de echte posities niet.
"""
from __future__ import annotations

import pandas as pd

LEVERAGE_TIERS = ((10, 0.30), (25, 0.30), (50, 0.25), (100, 0.15))
MAINT_MARGIN = 0.005


def estimate_liquidation_map(h1: pd.DataFrame, oi: pd.DataFrame, now_ms: int, price: float,
                             lookback_hours: int = 168, bin_pct: float = 0.2,
                             window_pct: float = 8.0, top: int = 6, contract_size: float = 1.0) -> dict | None:
    """h1: 1h-candles (ts, open, high, low, close); oi: (ts, value) open interest per uur, in contracten
    (contract_size = BTC per contract, bij OKX 0,01)."""
    if h1 is None or oi is None or len(h1) < 24 or len(oi) < 24:
        return None
    start = now_ms - lookback_hours * 3_600_000
    c = h1[(h1["ts"] >= start) & (h1["ts"] + 3_600_000 <= now_ms)][["ts", "open", "high", "low", "close"]]
    o = oi[(oi["ts"] >= start - 3_600_000) & (oi["ts"] + 3_600_000 <= now_ms)][["ts", "value"]]
    c, o = c.reset_index(drop=True), o.reset_index(drop=True)
    df = c.merge(o, on="ts", how="inner").sort_values("ts").reset_index(drop=True)
    if len(df) < 24:
        return None
    step = price * bin_pct / 100
    longs: dict[int, float] = {}    # bin -> BTC dat geliquideerd wordt als de koers DAALT tot daar
    shorts: dict[int, float] = {}   # bin -> BTC dat geliquideerd wordt als de koers STIJGT tot daar
    prev_oi = float(df["value"].iloc[0])
    for r in df.iloc[1:].itertuples():
        # 4. eerst: posities waarvan het niveau in dit uur geraakt is, zijn weg
        lo_bin, hi_bin = int(r.low // step), int(r.high // step)
        for b in [b for b in longs if b >= lo_bin]:
            del longs[b]
        for b in [b for b in shorts if b <= hi_bin]:
            del shorts[b]
        d_oi = float(r.value) - prev_oi
        prev_oi = float(r.value)
        total = sum(longs.values()) + sum(shorts.values())
        if d_oi > 0:      # 1+2: nieuwe posities
            p = (r.high + r.low + r.close) / 3
            long_share = 0.6 if r.close >= r.open else 0.4
            for lev, w in LEVERAGE_TIERS:
                lb = int(p * (1 - 1 / lev + MAINT_MARGIN) // step)
                sb = int(p * (1 + 1 / lev - MAINT_MARGIN) // step)
                longs[lb] = longs.get(lb, 0.0) + d_oi * long_share * w
                shorts[sb] = shorts.get(sb, 0.0) + d_oi * (1 - long_share) * w
        elif d_oi < 0 and total > 0:   # 3: posities gesloten
            keep = max(0.0, 1 + d_oi / total)
            longs = {b: v * keep for b, v in longs.items()}
            shorts = {b: v * keep for b, v in shorts.items()}

    lo, hi = price * (1 - window_pct / 100), price * (1 + window_pct / 100)
    zones = [{"price": (b + 0.5) * step, "side": "long", "btc": v} for b, v in longs.items()] + \
            [{"price": (b + 0.5) * step, "side": "short", "btc": v} for b, v in shorts.items()]
    zones = [{**z, "btc": z["btc"] * contract_size} for z in zones if lo <= z["price"] <= hi and z["btc"] > 0]
    if not zones:
        return {"clusters": [], "total_btc": 0.0}
    total = sum(z["btc"] for z in zones)
    clusters = _merge(sorted(zones, key=lambda z: z["price"]), step * 1.5)
    for cl in clusters:
        cl["strength"] = round(cl["btc"] / total, 3)
        cl["usd"] = round(cl["btc"] * cl["price"])
        cl["price"] = round(cl["price"], 1)
        cl["btc"] = round(cl["btc"], 1)
        cl["dist_pct"] = round((cl["price"] / price - 1) * 100, 2)
    clusters = sorted(clusters, key=lambda x: x["btc"], reverse=True)[:top]
    return {"clusters": sorted(clusters, key=lambda x: x["price"], reverse=True), "total_btc": round(total, 1)}


def _merge(zones: list[dict], gap: float) -> list[dict]:
    """Aangrenzende bins van dezelfde kant samenvoegen tot één cluster (gewogen gemiddelde prijs)."""
    out: list[dict] = []
    for z in zones:
        if out and out[-1]["side"] == z["side"] and z["price"] - out[-1]["_last"] <= gap:
            o = out[-1]
            o["price"] = (o["price"] * o["btc"] + z["price"] * z["btc"]) / (o["btc"] + z["btc"])
            o["btc"] += z["btc"]
            o["_last"] = z["price"]
        else:
            out.append({**z, "_last": z["price"]})
    for o in out:
        o.pop("_last", None)
    return out

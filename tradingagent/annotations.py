"""Aantekeningen van de Chart Agent op de BTC-grafiek.

De Chart Agent "leest" de markt elke minuut. Gebeurt er iets dat het vermelden waard is
(regimewissel, momentum dat draait, een belangrijk niveau dat breekt, een RSI-extreem,
een groot liquidatiecluster vlakbij, een macro-event, een entry-signaal), dan schrijft
hij een korte aantekening met tijd en prijs. Alleen de laatste 5 blijven bewaard:
komt er een nieuwe bij, dan valt de oudste weg.
"""
from __future__ import annotations

import pandas as pd

from .storage import Storage

MAX_NOTES = 5
HOUR = 3_600_000
TF_MS = {"15m": 15 * 60_000, "1h": HOUR, "4h": 4 * HOUR}
CHART_BARS = {"15m": 96, "1h": 120, "4h": 90}


def _usd(v: float) -> str:
    return f"${v:,.0f}"


class Annotator:
    def __init__(self, storage: Storage, max_notes: int = MAX_NOTES):
        self.storage = storage
        self.max_notes = max_notes

    # ------------------------------------------------------------ opslag
    def notes(self) -> list[dict]:
        return self.storage.get_kv("chart_notes", []) or []

    def _state(self) -> dict:
        return self.storage.get_kv("annotator_state", {}) or {}

    def add(self, now_ms: int, price: float, kind: str, text: str, direction: str | None = None,
            key: str | None = None, cooldown_ms: int = 0, state: dict | None = None) -> dict | None:
        st = state if state is not None else self._state()
        seen = st.setdefault("seen", {})
        key = key or kind
        if cooldown_ms and now_ms - seen.get(key, -10**15) < cooldown_ms:
            return None
        seen[key] = now_ms
        # oude sleutels opruimen zodat de status klein blijft
        st["seen"] = {k: v for k, v in seen.items() if now_ms - v < 24 * HOUR}
        if state is None:
            self.storage.set_kv("annotator_state", st)
        note = {"ts": now_ms, "price": round(float(price), 1), "kind": kind, "dir": direction, "text": text}
        notes = (self.notes() + [note])[-self.max_notes:]
        self.storage.set_kv("chart_notes", notes)
        return note

    # ---------------------------------------------------- markt lezen
    def observe(self, now_ms: int, price: float, sig) -> list[dict]:
        """Vergelijkt de nieuwe analyse met de vorige en schrijft aantekeningen bij."""
        snap = getattr(sig, "snapshot", None) or {}
        if not snap.get("timeframes"):
            return []
        st = self._state()
        new: list[dict] = []

        def note(*a, **kw):
            n = self.add(now_ms, *a, state=st, **kw)
            if n:
                new.append(n)

        # 1. regimewissel
        reg = (snap.get("regime") or {})
        name, prev_reg = reg.get("name"), st.get("regime")
        if name and prev_reg and name != prev_reg:
            adx = reg.get("adx_1h")
            note(price, "regime", f"Regime {prev_reg} → {name}" + (f" (ADX 1u {adx:.0f})" if adx else ""),
                 key="regime", cooldown_ms=HOUR)
        if name:
            st["regime"] = name

        # 2. momentum draait (confluence voorbij ±0.25, alleen bij echte omslag)
        conf = float(getattr(sig, "confluence", 0) or 0)
        zone = 1 if conf >= 0.25 else -1 if conf <= -0.25 else 0
        last_zone = st.get("conf_zone")
        if zone and last_zone and zone != last_zone:
            agree = getattr(sig, "agreement", None)
            note(price, "momentum",
                 f"Markt draait {'bullish' if zone > 0 else 'bearish'}: confluence {conf:+.2f}"
                 + (f", {agree:.0%} van de timeframes eens" if agree is not None else ""),
                 direction="long" if zone > 0 else "short", key="momentum", cooldown_ms=HOUR)
        if zone:
            st["conf_zone"] = zone

        # 3. belangrijk niveau gebroken
        prev_px = st.get("price")
        if prev_px:
            for L in snap.get("levels") or []:
                lv = L["price"]
                if prev_px < lv <= price or prev_px > lv >= price:
                    up = price >= lv
                    note(lv, "niveau", f"Prijs breekt {'boven' if up else 'onder'} {L['name']} {_usd(lv)}",
                         direction="long" if up else "short", key=f"niveau:{L['name']}:{lv:.0f}",
                         cooldown_ms=3 * HOUR)
        st["price"] = price

        # 4. RSI-extreem op 1 uur
        rsi = (snap["timeframes"].get("1h") or {}).get("rsi")
        if rsi is not None:
            rz = "hoog" if rsi >= 70 else "laag" if rsi <= 30 else None
            if rz and rz != st.get("rsi_zone"):
                note(price, "rsi", f"1u RSI {'overbought' if rz == 'hoog' else 'oversold'} ({rsi:.0f}): "
                     f"kans op {'terugval' if rz == 'hoog' else 'opleving'}",
                     direction="short" if rz == "hoog" else "long", key=f"rsi:{rz}", cooldown_ms=3 * HOUR)
            st["rsi_zone"] = rz

        # 5. groot liquidatiecluster dichtbij: het sterkste, en alleen als het echt nieuw is.
        #    Clusters schuiven een paar dollar op tussen metingen; binnen 0,5% van een eerder
        #    genoemd cluster (laatste 6 uur) telt als hetzelfde. Max 1 cluster-aantekening per 2 uur.
        near = [c for c in (snap.get("liquidity") or {}).get("clusters") or []
                if c.get("strength", 0) >= 0.2 and abs(c.get("dist_pct", 99)) <= 1.0]
        noted = [x for x in st.get("liq_noted", []) if now_ms - x[1] < 6 * HOUR]
        fresh = [c for c in near if all(abs(c["price"] / x[0] - 1) > 0.005 for x in noted)]
        if fresh:
            c = max(fresh, key=lambda x: x["strength"])
            above = c["price"] > price
            n = self.add(now_ms, c["price"], "liquiditeit",
                         f"Groot {c['side']}-liquidatiecluster {_usd(c['price'])} ({c['dist_pct']:+.1f}%, "
                         f"{c['strength']:.0%}): magneet {'boven' if above else 'onder'} de prijs",
                         direction="long" if above else "short", key="liquiditeit", cooldown_ms=2 * HOUR, state=st)
            if n:
                new.append(n)
                noted.append([c["price"], now_ms])
        st["liq_noted"] = noted

        # 6. macro-event
        bo = snap.get("blackout")
        if bo and bo.get("title"):
            note(price, "macro", f"Macro: {bo['title']} ({bo.get('when', '')}): geen nieuwe trades",
                 key=f"macro:{bo['title']}:{bo.get('ts')}", cooldown_ms=12 * HOUR)

        self.storage.set_kv("annotator_state", st)
        return new

    def signal(self, now_ms: int, sig, accepted: bool, reason: str = "") -> dict | None:
        """Entry-signaal van de Chart Agent (en of de Execution Agent het aannam)."""
        side = "Long" if sig.direction == "long" else "Short"
        txt = f"{side}-signaal: entry {_usd(sig.entry)} · SL {_usd(sig.stop_loss)} · TP {_usd(sig.take_profit)}" \
              f" (confluence {sig.confluence:+.2f})"
        if not accepted:
            txt += f", geweigerd: {reason}"
        return self.add(now_ms, sig.entry, "signaal", txt, direction=sig.direction,
                        key=f"signaal:{sig.direction}:{accepted}", cooldown_ms=30 * 60_000)


def candle_series(frames: dict[str, pd.DataFrame], price: float | None, now_ms: int) -> dict[str, list]:
    """Candles voor de grafiek op het dashboard: [ts, open, high, low, close], plus de lopende candle."""
    out: dict[str, list] = {}
    m1 = frames.get("1m")
    for tf, n in CHART_BARS.items():
        df = frames.get(tf)
        if df is None or df.empty:
            continue
        rows = [[int(r.ts), round(float(r.open), 1), round(float(r.high), 1), round(float(r.low), 1),
                 round(float(r.close), 1)] for r in df.tail(n).itertuples()]
        start = rows[-1][0] + TF_MS[tf]
        if price and now_ms >= start:   # lopende (nog niet gesloten) candle opbouwen uit 1m + actuele prijs
            o, hi, lo = rows[-1][4], price, price
            if m1 is not None and not m1.empty:
                part = m1[m1["ts"] >= start]
                if len(part):
                    o = float(part["open"].iloc[0])
                    hi, lo = max(price, float(part["high"].max())), min(price, float(part["low"].min()))
            rows.append([int(start), round(o, 1), round(max(hi, o), 1), round(min(lo, o), 1), round(float(price), 1)])
        out[tf] = rows
    return out

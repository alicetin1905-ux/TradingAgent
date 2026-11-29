"""Trendvolgende strategie: twee setups die naast elkaar lopen (getest 2020-2026 op Binance BTCUSDT-perp,
met fees, slippage en funding: samen PF 1.42 over 901 trades).

Donchian-55 (1H)
  long : slot breekt boven het hoogste punt van de vorige 55 uur-candles, slot boven de EMA 200 (dag),
         Bollinger-breedte (4H, 20/2) <= 0.109 en RSI(14, 4H) >= 52
  short: slot breekt onder het laagste punt van de vorige 55 uur-candles, slot onder de EMA 200 (dag)
  stop 1 x ATR(14, 1H), doel 10 x ATR, maximaal 240 uur

Supertrend + EMA 200 (4H)
  staat long  = Supertrend(10, 3) groen  en slot boven de EMA 200 (4H)
  staat short = Supertrend(10, 3) rood   en slot onder de EMA 200 (4H)
  instap zodra de staat net long/short wordt, uit zodra de staat niet meer klopt (op het 4H-slot);
  stop = Supertrend-lijn -/+ 1 x ATR(10, 4H), schuift elke 4 uur mee.

Alleen gesloten candles tellen (geen blik in de toekomst). Elke setup beslist één keer per nieuwe candle.
"""
from __future__ import annotations

from dataclasses import dataclass

import numpy as np
import pandas as pd

from ..agents.chart_agent import Signal

H1, H4 = 3_600_000, 14_400_000


def _ema(x: pd.Series, n: int) -> pd.Series:
    return x.ewm(span=n, adjust=False).mean()


def _atr(df: pd.DataFrame, n: int) -> pd.Series:
    tr = pd.concat([df.high - df.low, (df.high - df.close.shift()).abs(), (df.low - df.close.shift()).abs()], axis=1).max(axis=1)
    return tr.ewm(alpha=1 / n, adjust=False).mean()


def _rsi(c: pd.Series, n: int = 14) -> pd.Series:
    d = c.diff()
    up = d.clip(lower=0).ewm(alpha=1 / n, adjust=False).mean()
    dn = (-d.clip(upper=0)).ewm(alpha=1 / n, adjust=False).mean()
    return 100 - 100 / (1 + up / dn.replace(0, np.nan))


def supertrend(df: pd.DataFrame, n: int = 10, f: float = 3.0) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
    """(richting +1/-1, lijn, ATR) per candle."""
    a = _atr(df, n).to_numpy()
    hl2 = ((df.high + df.low) / 2).to_numpy()
    c = df.close.to_numpy()
    up, dn = hl2 - f * a, hl2 + f * a
    d = np.ones(len(c))
    fu, fd = up.copy(), dn.copy()
    for i in range(1, len(c)):
        fu[i] = max(up[i], fu[i - 1]) if c[i - 1] > fu[i - 1] else up[i]
        fd[i] = min(dn[i], fd[i - 1]) if c[i - 1] < fd[i - 1] else dn[i]
        d[i] = 1 if c[i] > fd[i - 1] else (-1 if c[i] < fu[i - 1] else d[i - 1])
    return d, np.where(d > 0, fu, fd), a


@dataclass
class TrendSettings:
    donchian: bool = True
    supertrend: bool = True
    dc_length: int = 55
    dc_bbw_max: float = 0.109
    dc_rsi_min: float = 52.0
    dc_sl_atr: float = 1.0
    dc_tp_atr: float = 10.0
    dc_max_hold_hours: float = 240.0
    st_period: int = 10
    st_factor: float = 3.0
    st_stop_atr: float = 1.0


class TrendStrategy:
    SETUPS = ("donchian", "supertrend")

    def __init__(self, settings: TrendSettings | None = None):
        self.s = settings or TrendSettings()
        self._seen: dict[str, int] = {}          # laatst beoordeelde candle per setup
        self._cache: dict[str, tuple] = {}

    # ------------------------------------------------------------ indicatoren
    def _h4(self, frames) -> dict | None:
        df = frames.get("4h")
        if df is None or len(df) < 60:
            return None
        key = ("4h", int(df["ts"].iloc[-1]), len(df))
        if self._cache.get("4h", (None,))[0] == key:
            return self._cache["4h"][1]
        d, line, a = supertrend(df, self.s.st_period, self.s.st_factor)
        c = df.close
        ema200 = _ema(c, 200)
        mid, sd = c.rolling(20).mean(), c.rolling(20).std()
        out = {"ts": int(df["ts"].iloc[-1]), "close": float(c.iloc[-1]), "st_dir": int(d[-1]), "st_line": float(line[-1]),
               "atr": float(a[-1]), "ema200": float(ema200.iloc[-1]), "rsi": float(_rsi(c).iloc[-1]),
               "bbw": float((4 * sd / mid).iloc[-1]),
               "prev_state": self._state(int(d[-2]), float(c.iloc[-2]), float(ema200.iloc[-2])) if len(df) > 1 else 0}
        out["state"] = self._state(out["st_dir"], out["close"], out["ema200"])
        self._cache["4h"] = (key, out)
        return out

    @staticmethod
    def _state(st_dir: int, close: float, ema200: float) -> int:
        return 1 if st_dir > 0 and close > ema200 else (-1 if st_dir < 0 and close < ema200 else 0)

    def _h1(self, frames) -> dict | None:
        df = frames.get("1h")
        n = self.s.dc_length
        if df is None or len(df) < n + 20:
            return None
        key = ("1h", int(df["ts"].iloc[-1]), len(df))
        if self._cache.get("1h", (None,))[0] == key:
            return self._cache["1h"][1]
        prior = df.iloc[-n - 1:-1]
        out = {"ts": int(df["ts"].iloc[-1]), "close": float(df.close.iloc[-1]), "atr": float(_atr(df, 14).iloc[-1]),
               "dc_hi": float(prior.high.max()), "dc_lo": float(prior.low.min())}
        self._cache["1h"] = (key, out)
        return out

    def _d1_ema(self, frames) -> float | None:
        df = frames.get("1d")
        if df is None or len(df) < 50:
            return None
        return float(_ema(df.close, 200).iloc[-1])

    # ------------------------------------------------------------- status
    def status(self, frames, price: float) -> dict:
        """Voor het dashboard: waar staan beide setups nu?"""
        h1, h4, d1 = self._h1(frames), self._h4(frames), self._d1_ema(frames)
        out: dict = {"setups": {}}
        if h1 and d1 is not None:
            long_ok = h1["close"] > d1 and (not h4 or (h4["bbw"] <= self.s.dc_bbw_max and h4["rsi"] >= self.s.dc_rsi_min))
            out["setups"]["donchian"] = {
                "aan": self.s.donchian, "tf": "1H", "kanaal_hoog": round(h1["dc_hi"], 1), "kanaal_laag": round(h1["dc_lo"], 1),
                "atr": round(h1["atr"], 1), "ema200_dag": round(d1, 1), "boven_ema": h1["close"] > d1,
                "long_filters_ok": bool(long_ok), "bbw_4h": round(h4["bbw"], 3) if h4 else None,
                "rsi_4h": round(h4["rsi"], 1) if h4 else None,
                "afstand_hoog_pct": round((h1["dc_hi"] / price - 1) * 100, 2),
                "afstand_laag_pct": round((h1["dc_lo"] / price - 1) * 100, 2)}
        if h4:
            out["setups"]["supertrend"] = {
                "aan": self.s.supertrend, "tf": "4H", "richting": "groen" if h4["st_dir"] > 0 else "rood",
                "lijn": round(h4["st_line"], 1), "ema200_4h": round(h4["ema200"], 1),
                "staat": {1: "long", -1: "short", 0: "neutraal"}[h4["state"]]}
        return out

    # -------------------------------------------------------------- entries
    def entries(self, frames, now_ms: int, price: float, open_trades: list[dict]) -> list[Signal]:
        """Nieuwe signalen (hoogstens één per setup), alleen bij een net gesloten candle."""
        out: list[Signal] = []
        busy = {t.get("setup") for t in open_trades}
        dirs = {t["side"] for t in open_trades}
        h1, h4, d1 = self._h1(frames), self._h4(frames), self._d1_ema(frames)

        if self.s.donchian and h1 and d1 is not None and self._seen.get("donchian") != h1["ts"]:
            self._seen["donchian"] = h1["ts"]
            c, a = h1["close"], h1["atr"]
            d = 0
            if c > h1["dc_hi"] and c > d1 and h4 and h4["bbw"] <= self.s.dc_bbw_max and h4["rsi"] >= self.s.dc_rsi_min:
                d = 1
            elif c < h1["dc_lo"] and c < d1:
                d = -1
            if d and a > 0:
                side = "long" if d > 0 else "short"
                why = (f"Donchian-55: slot {c:,.0f} {'boven' if d > 0 else 'onder'} het {'hoogste' if d > 0 else 'laagste'} "
                       f"punt van 55 uur ({h1['dc_hi' if d > 0 else 'dc_lo']:,.0f}), {'boven' if c > d1 else 'onder'} EMA 200 dag")
                sig = self._signal(now_ms, side, price, c - d * self.s.dc_sl_atr * a, c + d * self.s.dc_tp_atr * a,
                                   "donchian", self.s.dc_max_hold_hours, why, {"h1": h1, "ema200_dag": d1})
                out.append(self._gate(sig, busy, dirs))

        if self.s.supertrend and h4 and self._seen.get("supertrend") != h4["ts"]:
            self._seen["supertrend"] = h4["ts"]
            st, prev = h4["state"], h4["prev_state"]
            if st and st != prev:                  # de staat is op deze 4H-candle net long/short geworden
                d = st
                side = "long" if d > 0 else "short"
                sl = h4["st_line"] - d * self.s.st_stop_atr * h4["atr"]
                risk = abs(price - sl)
                why = (f"Supertrend 4H {'groen' if d > 0 else 'rood'} en slot {'boven' if d > 0 else 'onder'} EMA 200 "
                       f"({h4['ema200']:,.0f}); stop volgt de lijn ({h4['st_line']:,.0f})")
                sig = self._signal(now_ms, side, price, sl, price + d * 20 * risk, "supertrend", None, why, {"h4": h4})
                out.append(self._gate(sig, busy, dirs))
        return [s for s in out if s is not None]

    @staticmethod
    def _gate(sig: Signal, busy: set, dirs: set) -> Signal | None:
        """Max één trade per setup, nooit tegelijk long én short (werkt zo ook op één netto-positie)."""
        setup = sig.snapshot["setup"]
        if setup in busy:
            sig.reasons.append(f"{setup}: er loopt al een trade van deze setup")
            sig.direction = "none"
        elif dirs and sig.direction not in dirs:
            sig.reasons.append(f"{setup}: tegengestelde positie staat open - overgeslagen")
            sig.direction = "none"
        return sig

    @staticmethod
    def _signal(now_ms, side, price, sl, tp, setup, max_hold, why, data) -> Signal:
        sig = Signal(ts=now_ms, direction=side, confluence=1.0 if side == "long" else -1.0, confidence=1.0,
                     agreement=1.0, entry=round(price, 2), stop_loss=round(sl, 2), take_profit=round(tp, 2),
                     breakeven_at_r=0.0, partial_fraction=0.0, trail_r=None, regime="trend", entry_mode=setup,
                     reasons=[why], snapshot={"setup": setup, "strategy": "trend", "data": data, "price": price,
                                              "mode": setup, "regime": {"name": "trend"}})
        sig.setup, sig.max_hold_hours, sig.force_market = setup, max_hold, True
        return sig

    # ---------------------------------------------------------------- beheer
    def manage(self, trade: dict, frames) -> tuple[str, float | str] | None:
        """Voor lopende Supertrend-trades, bij elke nieuwe 4H-candle: ('close', reden) of ('stop', nieuwe stop)."""
        if trade.get("setup") != "supertrend" or trade.get("status") != "open":
            return None
        h4 = self._h4(frames)
        if not h4 or h4["ts"] + H4 <= (trade.get("entry_time") or 0):
            return None
        d = 1 if trade["side"] == "long" else -1
        if h4["state"] != d:
            return ("close", "supertrend_omslag")
        new_sl = h4["st_line"] - d * self.s.st_stop_atr * h4["atr"]
        if d * (new_sl - trade["stop_loss"]) > 0:
            return ("stop", round(new_sl, 2))
        return None

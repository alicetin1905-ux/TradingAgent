"""Agent 1 - Chart Agent.

Bestudeert continu de 1m, 5m, 15m, 30m, 1h, 4h, 1D en 1W grafieken en beslist zelf
of er een trade-kans is. Levert een signaal (richting, entry, SL, TP, zekerheid) aan
de Execution Agent. Voert zelf GEEN orders uit.

Werkwijze per timeframe:
  trend      : positie t.o.v. EMA20/50/200          -> [-1, 1]
  momentum   : MACD-histogram + RSI t.o.v. 50       -> [-1, 1]
  meanrev    : RSI/Bollinger extremen (tegengesteld) -> [-1, 1]
  tf_score   = w_trend*trend + w_momentum*momentum + w_meanrev*meanrev
Confluence = gewogen som van tf_scores over alle timeframes (gewichten zijn
leerbaar en worden door de Review Agent bijgestuurd).
"""
from __future__ import annotations

import logging
import math
from dataclasses import dataclass, field

import numpy as np
import pandas as pd

from ..config import TIMEFRAMES
from ..indicators import add_indicators
from ..strategy_params import StrategyParams

log = logging.getLogger(__name__)


def _clip(x: float, lo: float = -1.0, hi: float = 1.0) -> float:
    if x is None or (isinstance(x, float) and math.isnan(x)):
        return 0.0
    return float(min(hi, max(lo, x)))


def _ok(*vals) -> bool:
    return all(v is not None and not (isinstance(v, float) and math.isnan(v)) for v in vals)


@dataclass
class Signal:
    ts: int
    direction: str                 # long / short / none
    confluence: float = 0.0
    confidence: float = 0.0
    agreement: float = 0.0
    entry: float | None = None
    stop_loss: float | None = None
    take_profit: float | None = None
    breakeven_at_r: float | None = None
    forced: bool = False
    reasons: list[str] = field(default_factory=list)
    snapshot: dict = field(default_factory=dict)

    @property
    def actionable(self) -> bool:
        return self.direction in ("long", "short") and self.entry is not None

    def to_dict(self) -> dict:
        return {k: getattr(self, k) for k in self.__dataclass_fields__}


class ChartAgent:
    def __init__(self, params: StrategyParams):
        self.params = params
        self._ind_cache: dict[str, tuple[int, int, pd.Series]] = {}

    def _last_row(self, tf: str, df: pd.DataFrame) -> pd.Series:
        """Indicatoren van de laatst gesloten candle; herberekent alleen bij een nieuwe candle."""
        key = (int(df["ts"].iloc[-1]), len(df))
        cached = self._ind_cache.get(tf)
        if cached and cached[:2] == key:
            return cached[2]
        row = add_indicators(df.tail(400)).iloc[-1]
        self._ind_cache[tf] = (*key, row)
        return row

    # ------------------------------------------------------------ per TF
    def score_timeframe(self, row: pd.Series) -> dict:
        p = self.params
        c, e20, e50, e200 = row["close"], row["ema20"], row["ema50"], row["ema200"]

        trend_parts = []
        if _ok(e20):
            trend_parts.append(1.0 if c > e20 else -1.0)
        if _ok(e20, e50):
            trend_parts.append(1.0 if e20 > e50 else -1.0)
        if _ok(e50, e200):
            trend_parts.append(1.0 if e50 > e200 else -1.0)
        trend = float(np.mean(trend_parts)) if trend_parts else 0.0

        mom_parts = []
        if _ok(row["macd_hist"], row["atr"]) and row["atr"] > 0:
            mom_parts.append(_clip(row["macd_hist"] / (0.25 * row["atr"])))
        if _ok(row["rsi"]):
            mom_parts.append(_clip((row["rsi"] - 50) / 20))
        momentum = float(np.mean(mom_parts)) if mom_parts else 0.0

        meanrev = 0.0
        if _ok(row["rsi"]):
            if row["rsi"] > 70:
                meanrev -= (row["rsi"] - 70) / 15
            elif row["rsi"] < 30:
                meanrev += (30 - row["rsi"]) / 15
        if _ok(row["bb_pctb"]):
            if row["bb_pctb"] > 1:
                meanrev -= min(1.0, row["bb_pctb"] - 1) + 0.3
            elif row["bb_pctb"] < 0:
                meanrev += min(1.0, -row["bb_pctb"]) + 0.3
        meanrev = _clip(meanrev)

        wsum = p.w_trend + p.w_momentum + p.w_meanrev
        score = (p.w_trend * trend + p.w_momentum * momentum + p.w_meanrev * meanrev) / wsum
        # volume-bevestiging versterkt / verzwakt licht
        if _ok(row["vol_ratio"]):
            score *= 0.85 + 0.15 * min(2.0, row["vol_ratio"])
        return {
            "score": round(_clip(score), 4), "trend": round(trend, 3), "momentum": round(momentum, 3),
            "meanrev": round(meanrev, 3), "close": float(c),
            "rsi": None if not _ok(row["rsi"]) else round(float(row["rsi"]), 2),
            "adx": None if not _ok(row["adx"]) else round(float(row["adx"]), 2),
            "atr": None if not _ok(row["atr"]) else float(row["atr"]),
            "atr_pct": None if not _ok(row["atr_pct"]) else round(float(row["atr_pct"]), 4),
            "swing_high": None if not _ok(row["swing_high"]) else float(row["swing_high"]),
            "swing_low": None if not _ok(row["swing_low"]) else float(row["swing_low"]),
        }

    # ------------------------------------------------------ futures-data
    def futures_score(self, fut: dict, frames: dict[str, pd.DataFrame]) -> dict:
        """Futures-sentiment in [-1, 1]:
          funding    : hoge positieve funding = markt overvol long -> licht bearish (en omgekeerd)
          open int.  : stijgende OI in de richting van de prijsbeweging bevestigt die beweging;
                       dalende OI (posities gesloten) verzwakt hem
          long/short : uitzonderlijk veel longs t.o.v. de laatste ~4 dagen -> contrair bearish
        """
        p = self.params
        parts: dict[str, float] = {}
        fr = fut.get("funding_rate")
        if fr is not None:
            parts["funding"] = round(_clip(-(fr - 0.0001) / p.funding_extreme), 3)
        oi = fut.get("oi_change_pct")
        h1 = frames.get("1h")
        if oi is not None and h1 is not None and len(h1) >= 5:
            price_chg = (h1["close"].iloc[-1] / h1["close"].iloc[-5] - 1) * 100
            parts["oi"] = round(_clip(np.sign(price_chg) * oi / 2.0), 3) if abs(price_chg) > 0.1 else 0.0
        z = fut.get("ls_z")
        if z is not None:
            parts["ls"] = round(_clip(-z / 2.0), 3)
        score = float(np.mean(list(parts.values()))) if parts else 0.0
        return {**fut, "parts": parts, "score": round(score, 4)}

    # ---------------------------------------------------------- analyse
    def analyze(self, frames: dict[str, pd.DataFrame], now_ms: int, price: float | None = None,
                threshold: float | None = None, relaxed: bool = False, last_call: bool = False,
                futures: dict | None = None, news: dict | None = None) -> Signal:
        """Analyseert alle timeframes.

        threshold: overschrijft de entry-drempel (dagminimum-fallback)
        relaxed:   versoepelt agreement en ADX-filter (dagminimum-fallback). De
                   veiligheidsfilters (volatiliteit, overextended, HTF-trend) blijven.
        last_call: laatste kans op de dag: richting van de confluence volstaat, agreement en
                   overextended-filter vervallen. Volatiliteit- en HTF-trendfilter blijven.
        """
        p = self.params
        snap: dict[str, dict] = {}
        for tf in TIMEFRAMES:
            df = frames.get(tf)
            if df is None or len(df) < 30:
                continue
            snap[tf] = self.score_timeframe(self._last_row(tf, df))

        sig = Signal(ts=now_ms, direction="none", snapshot={"timeframes": snap})
        if not {"5m", "15m", "1h", "4h"}.issubset(snap):
            sig.reasons.append("onvoldoende data")
            return sig

        weights = {tf: p.tf_weights.get(tf, 0) for tf in snap}
        wtotal = sum(weights.values()) or 1.0
        confluence = sum(weights[tf] * snap[tf]["score"] for tf in snap) / wtotal
        fut = self.futures_score(futures, frames) if futures else None
        if fut and fut["parts"]:
            sig.snapshot["futures"] = fut
            confluence = (1 - p.w_futures) * confluence + p.w_futures * fut["score"]
        if news and news.get("count"):
            sig.snapshot["news"] = {k: news[k] for k in ("score", "count", "bullish", "bearish", "neutraal")}
            confluence = (1 - p.w_news) * confluence + p.w_news * max(-1.0, min(1.0, news["score"] * 2))
        direction = "long" if confluence > 0 else "short"
        sgn = 1 if direction == "long" else -1
        agreement = sum(weights[tf] for tf in snap if snap[tf]["score"] * sgn > 0.05) / wtotal
        confidence = abs(confluence) * (0.5 + 0.5 * agreement)
        sig.confluence, sig.agreement, sig.confidence = round(confluence, 4), round(agreement, 4), round(confidence, 4)
        sig.snapshot.update(confluence=sig.confluence, agreement=sig.agreement, weights=weights,
                            params=p.to_dict())

        thr = p.entry_threshold if threshold is None else threshold
        relaxed = relaxed or last_call
        if last_call:
            thr = min(thr, 0.05)
        sig.snapshot["threshold"] = round(thr, 4)
        reasons = sig.reasons
        if abs(confluence) < thr:
            reasons.append(f"confluence {confluence:+.3f} onder drempel {thr:.2f}")
        min_agree = 0.0 if last_call else p.min_agreement - (0.10 if relaxed else 0.0)
        if agreement < min_agree:
            reasons.append(f"agreement {agreement:.2f} < {min_agree:.2f}")
        if p.require_htf_alignment or last_call:
            htf = [snap[tf]["trend"] for tf in ("4h", "1d") if tf in snap]
            if htf and np.mean(htf) * sgn < 0:
                reasons.append("tegen de hogere-timeframe trend (4h/1d)")
        adx1h = snap["1h"]["adx"]
        if not relaxed and adx1h is not None and adx1h < p.min_adx_1h:
            reasons.append(f"ADX(1h) {adx1h:.1f} < {p.min_adx_1h:.1f} (geen trend)")
        atr5 = snap["5m"]["atr_pct"]
        if atr5 is not None and atr5 > p.max_entry_atr_pct_5m:
            reasons.append(f"volatiliteit ATR(5m) {atr5:.2f}% te hoog")
        for tf in (() if last_call else ("15m", "1h")):
            r = snap[tf]["rsi"]
            if r is not None and ((sgn > 0 and r > p.overextended_rsi) or (sgn < 0 and r < 100 - p.overextended_rsi)):
                reasons.append(f"overextended: RSI({tf}) {r:.1f}")
        if reasons:
            return sig

        # ---------------- entry / stop / target
        entry = float(price if price is not None else snap["1m"]["close"] if "1m" in snap else snap["5m"]["close"])
        atr15 = snap["15m"]["atr"] or snap["5m"]["atr"]
        sl_dist = p.sl_atr_mult * atr15
        if sgn > 0:
            swing = snap["15m"]["swing_low"]
            sl = entry - sl_dist
            if swing is not None and swing < entry and entry - swing < 2 * sl_dist:
                sl = min(sl, swing - 0.1 * atr15)   # net voorbij de swing low
        else:
            swing = snap["15m"]["swing_high"]
            sl = entry + sl_dist
            if swing is not None and swing > entry and swing - entry < 2 * sl_dist:
                sl = max(sl, swing + 0.1 * atr15)
        risk = abs(entry - sl)
        tp = entry + sgn * p.reward_risk * risk

        sig.direction = direction
        sig.entry, sig.stop_loss, sig.take_profit = round(entry, 2), round(sl, 2), round(tp, 2)
        sig.breakeven_at_r = p.breakeven_at_r
        reasons.append(f"{direction} confluence {confluence:+.3f}, agreement {agreement:.2f}")
        return sig
